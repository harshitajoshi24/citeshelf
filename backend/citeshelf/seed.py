"""Seed an initial demo account, workspace, and sample documents on an empty database."""

from __future__ import annotations

import logging
import mimetypes
import uuid

from .config import Settings
from .db import Database, record_audit, utc_now_iso
from .security import hash_password, sanitize_filename, sha256_bytes
from .worker import IngestionWorker

logger = logging.getLogger("citeshelf.seed")

DEMO_EMAIL = "demo@citeshelf.dev"
DEMO_PASSWORD = "CiteShelf2026!"
DEMO_VIEWER_EMAIL = "viewer@citeshelf.dev"
DEMO_VIEWER_PASSWORD = "Viewer2026!"


def seed_demo_if_empty(db: Database, settings: Settings, worker: IngestionWorker) -> None:
    if not settings.seed_demo:
        return

    with db.session() as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        if count > 0:
            return

    now = utc_now_iso()
    owner_id = str(uuid.uuid4())
    viewer_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())

    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO users (id, email, name, password_hash, created_at) VALUES (?, ?, ?, ?, ?)",
            (owner_id, DEMO_EMAIL, "Harshita Joshi", hash_password(DEMO_PASSWORD), now),
        )
        conn.execute(
            "INSERT INTO users (id, email, name, password_hash, created_at) VALUES (?, ?, ?, ?, ?)",
            (viewer_id, DEMO_VIEWER_EMAIL, "Alex Rivera", hash_password(DEMO_VIEWER_PASSWORD), now),
        )
        conn.execute(
            """
            INSERT INTO workspaces (id, name, slug, description, created_by, daily_token_quota, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                workspace_id,
                "Platform Engineering",
                "platform-engineering",
                "Architecture memos, incident runbooks, and API security policies with cited search.",
                owner_id,
                settings.daily_token_quota,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO workspace_members (workspace_id, user_id, role, added_at) VALUES (?, ?, 'owner', ?)",
            (workspace_id, owner_id, now),
        )
        conn.execute(
            "INSERT INTO workspace_members (workspace_id, user_id, role, added_at) VALUES (?, ?, 'viewer', ?)",
            (workspace_id, viewer_id, now),
        )
        record_audit(conn, workspace_id, owner_id, "workspace.seeded", "workspace", workspace_id)

    sample_dir = settings.sample_docs_dir
    if not sample_dir.is_dir():
        return

    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    for path in sorted(sample_dir.iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".pdf", ".md", ".txt"}:
            continue
        content = path.read_bytes()
        filename = sanitize_filename(path.name)
        storage_name = f"{uuid.uuid4().hex}_{filename}"
        dest = settings.upload_dir / storage_name
        dest.write_bytes(content)

        doc_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())
        mime_type = mimetypes.guess_type(filename)[0] or "text/plain"
        title = path.stem.replace("-", " ").replace("_", " ").title()

        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO documents (
                    id, workspace_id, uploaded_by, filename, title, storage_name,
                    mime_type, extension, byte_size, sha256, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    doc_id,
                    workspace_id,
                    owner_id,
                    filename,
                    title,
                    storage_name,
                    mime_type,
                    path.suffix.lower(),
                    len(content),
                    sha256_bytes(content),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO ingestion_jobs (
                    id, workspace_id, document_id, status, stage, progress_pct,
                    attempts, max_attempts, created_at, updated_at
                )
                VALUES (?, ?, ?, 'queued', 'queued', 0, 0, ?, ?, ?)
                """,
                (job_id, workspace_id, doc_id, settings.worker_max_attempts, now, now),
            )

        # Ingest sample documents synchronously once during seed so first visit is instant.
        worker.process_next_job()

    logger.info("Seeded demo workspace '%s' for %s", workspace_id, DEMO_EMAIL)
