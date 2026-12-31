"""Background ingestion worker for page extraction, chunking, embedding, and FTS indexing."""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone

from .config import Settings
from .db import Database, utc_now_iso
from .embeddings import Embedder
from .metering import record_usage
from .parsers import chunk_pages, extract_pages
from .security import safe_storage_path

logger = logging.getLogger("citeshelf.worker")


class IngestionWorker:
    """Single-process durable background worker backed by the SQLite ingestion_jobs table."""

    def __init__(self, db: Database, settings: Settings, embedder: Embedder) -> None:
        self._db = db
        self._settings = settings
        self._embedder = embedder
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._recover_stale_jobs()
        self._thread = threading.Thread(target=self._run_loop, name="citeshelf-ingestion", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def notify(self) -> None:
        self._wake_event.set()

    def _recover_stale_jobs(self) -> None:
        """Re-queue any job left in 'running' state after an abrupt shutdown."""
        now = utc_now_iso()
        with self._db.transaction() as conn:
            stale = conn.execute(
                "SELECT id, document_id FROM ingestion_jobs WHERE status = 'running'"
            ).fetchall()
            for row in stale:
                conn.execute(
                    """
                    UPDATE ingestion_jobs
                    SET status = 'queued', stage = 'requeued', progress_pct = 0, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, row["id"]),
                )
                conn.execute(
                    "UPDATE documents SET status = 'queued', updated_at = ? WHERE id = ?",
                    (now, row["document_id"]),
                )

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                processed = self.process_next_job()
            except Exception:
                logger.exception("Unexpected error in ingestion loop")
                processed = False

            if not processed:
                self._wake_event.wait(timeout=self._settings.worker_poll_seconds)
                self._wake_event.clear()

    def process_next_job(self) -> bool:
        job = self._claim_next_job()
        if job is None:
            return False

        job_id = str(job["id"])
        document_id = str(job["document_id"])
        workspace_id = str(job["workspace_id"])
        attempts = int(job["attempts"])
        max_attempts = int(job["max_attempts"])

        try:
            self._execute_job(job_id, workspace_id, document_id)
        except Exception as exc:
            logger.warning("Ingestion job %s failed (attempt %d/%d): %s", job_id, attempts, max_attempts, exc)
            self._mark_job_failed(job_id, document_id, str(exc), attempts, max_attempts)
        return True

    def _claim_next_job(self):
        now = utc_now_iso()
        with self._db.transaction() as conn:
            row = conn.execute(
                """
                SELECT id, workspace_id, document_id, attempts, max_attempts
                FROM ingestion_jobs
                WHERE status = 'queued'
                  AND (next_run_at IS NULL OR next_run_at <= ?)
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            if row is None:
                return None

            conn.execute(
                """
                UPDATE ingestion_jobs
                SET status = 'running', stage = 'extracting', progress_pct = 15,
                    attempts = attempts + 1, started_at = COALESCE(started_at, ?), updated_at = ?
                WHERE id = ?
                """,
                (now, now, row["id"]),
            )
            conn.execute(
                """
                UPDATE documents
                SET status = 'processing', error_message = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now, row["document_id"]),
            )
            return {
                "id": row["id"],
                "workspace_id": row["workspace_id"],
                "document_id": row["document_id"],
                "attempts": int(row["attempts"]) + 1,
                "max_attempts": int(row["max_attempts"]),
            }

    def _update_stage(self, job_id: str, stage: str, progress_pct: int) -> None:
        with self._db.session() as conn:
            conn.execute(
                """
                UPDATE ingestion_jobs
                SET stage = ?, progress_pct = ?, updated_at = ?
                WHERE id = ?
                """,
                (stage, progress_pct, utc_now_iso(), job_id),
            )

    def _execute_job(self, job_id: str, workspace_id: str, document_id: str) -> None:
        with self._db.session() as conn:
            doc = conn.execute(
                "SELECT id, storage_name, extension, uploaded_by FROM documents WHERE id = ?",
                (document_id,),
            ).fetchone()
            if doc is None:
                raise RuntimeError("Document record was deleted before ingestion completed.")

        file_path = safe_storage_path(self._settings.upload_dir, str(doc["storage_name"]))
        if not file_path.is_file():
            raise RuntimeError("Uploaded source file is missing from storage.")

        # Stage 1: Extract page-by-page text
        pages = extract_pages(file_path, str(doc["extension"]), max_pages=self._settings.max_pages)
        self._update_stage(job_id, "chunking", 40)

        # Stage 2: Split into offset-preserving overlapping chunks
        chunks = chunk_pages(
            pages,
            chunk_size=self._settings.chunk_size,
            chunk_overlap=self._settings.chunk_overlap,
        )
        if not chunks:
            raise ValueError("No searchable chunks could be generated from this document.")
        self._update_stage(job_id, "embedding", 65)

        # Stage 3: Compute vector embeddings in batches
        embeddings = self._embedder.embed_batch([c.text for c in chunks])
        self._update_stage(job_id, "indexing", 85)

        # Stage 4: Atomically persist pages, chunks, FTS5 index, and completion status
        now = utc_now_iso()
        total_tokens = sum(c.token_count for c in chunks)

        with self._db.transaction() as conn:
            # Guard against document deletion during processing.
            exists = conn.execute("SELECT 1 FROM documents WHERE id = ?", (document_id,)).fetchone()
            if exists is None:
                return

            conn.execute("DELETE FROM document_pages WHERE document_id = ?", (document_id,))
            conn.execute("DELETE FROM chunks_fts WHERE document_id = ?", (document_id,))
            conn.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))

            conn.executemany(
                """
                INSERT INTO document_pages (document_id, page_number, text, char_count)
                VALUES (?, ?, ?, ?)
                """,
                [(document_id, p.page_number, p.text, len(p.text)) for p in pages],
            )

            chunk_rows = []
            fts_rows = []
            for chunk, vector in zip(chunks, embeddings):
                cid = str(uuid.uuid4())
                chunk_rows.append(
                    (
                        cid,
                        workspace_id,
                        document_id,
                        chunk.page_number,
                        chunk.chunk_index,
                        chunk.text,
                        chunk.char_start,
                        chunk.char_end,
                        chunk.token_count,
                        json.dumps(vector),
                    )
                )
                fts_rows.append((cid, workspace_id, document_id, chunk.text))

            conn.executemany(
                """
                INSERT INTO chunks (
                    id, workspace_id, document_id, page_number, chunk_index,
                    text, char_start, char_end, token_count, embedding_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                chunk_rows,
            )
            conn.executemany(
                """
                INSERT INTO chunks_fts (chunk_id, workspace_id, document_id, text)
                VALUES (?, ?, ?, ?)
                """,
                fts_rows,
            )
            conn.execute(
                """
                UPDATE documents
                SET status = 'ready', page_count = ?, chunk_count = ?,
                    error_message = NULL, updated_at = ?
                WHERE id = ?
                """,
                (len(pages), len(chunks), now, document_id),
            )
            conn.execute(
                """
                UPDATE ingestion_jobs
                SET status = 'completed', stage = 'completed', progress_pct = 100,
                    last_error = NULL, finished_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, job_id),
            )
            record_usage(
                conn,
                workspace_id=workspace_id,
                user_id=str(doc["uploaded_by"]) if doc["uploaded_by"] else None,
                event_type="ingestion",
                model=self._embedder.name,
                prompt_tokens=total_tokens,
                completion_tokens=0,
            )

    def _mark_job_failed(
        self,
        job_id: str,
        document_id: str,
        error: str,
        attempts: int,
        max_attempts: int,
    ) -> None:
        now = utc_now_iso()
        truncated = error[:500]
        is_permanent = attempts >= max_attempts or "not supported" in error.lower() or "no extractable" in error.lower()
        with self._db.transaction() as conn:
            if is_permanent:
                conn.execute(
                    """
                    UPDATE ingestion_jobs
                    SET status = 'failed', stage = 'failed', last_error = ?,
                        finished_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (truncated, now, now, job_id),
                )
                conn.execute(
                    """
                    UPDATE documents
                    SET status = 'failed', error_message = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (truncated, now, document_id),
                )
            else:
                backoff_seconds = min(30, 2 * (2 ** max(0, attempts - 1)))
                next_run = (datetime.now(timezone.utc) + timedelta(seconds=backoff_seconds)).isoformat(
                    timespec="seconds"
                )
                conn.execute(
                    """
                    UPDATE ingestion_jobs
                    SET status = 'queued', stage = 'retrying', progress_pct = 5,
                        next_run_at = ?, last_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (next_run, truncated, now, job_id),
                )
