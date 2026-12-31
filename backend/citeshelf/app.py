"""FastAPI application factory for CiteShelf."""

from __future__ import annotations

import json
import logging
import mimetypes
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .config import Settings
from .db import Database, record_audit, utc_now_iso
from .embeddings import create_embedder
from .llm import AnswerStreamer
from .metering import check_daily_quota, get_workspace_usage_summary, record_usage
from .rate_limit import SlidingWindowRateLimiter
from .rbac import require_workspace_role
from .retrieval import hybrid_search
from .schemas import (
    AddMemberRequest,
    CreateWorkspaceRequest,
    LoginRequest,
    QueryRequest,
    RegisterRequest,
    UpdateMemberRoleRequest,
)
from .security import (
    SESSION_COOKIE_NAME,
    generate_session_token,
    hash_password,
    hash_token,
    safe_storage_path,
    sanitize_filename,
    sha256_bytes,
    validate_extension,
    validate_upload_magic,
    verify_password,
)
from .seed import DEMO_EMAIL, seed_demo_if_empty
from .worker import IngestionWorker

logger = logging.getLogger("citeshelf.api")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", name.lower()).strip("-")
    return slug[:60] or "workspace"


def _sse_event(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.upload_dir.mkdir(parents=True, exist_ok=True)

    db = Database(cfg.db_path)
    embedder = create_embedder(cfg)
    streamer = AnswerStreamer(cfg)
    worker = IngestionWorker(db=db, settings=cfg, embedder=embedder)
    api_limiter = SlidingWindowRateLimiter(window_seconds=60)
    auth_limiter = SlidingWindowRateLimiter(window_seconds=60)
    query_limiter = SlidingWindowRateLimiter(window_seconds=60)

    def _prune_expired_sessions() -> None:
        with db.transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (utc_now_iso(),))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        db.initialize()
        _prune_expired_sessions()
        seed_demo_if_empty(db, cfg, worker)
        worker.start()
        yield
        worker.stop()

    app = FastAPI(
        title="CiteShelf",
        version=__version__,
        description="Source-cited document and knowledge workspace with hybrid RAG, RBAC, and usage metering.",
        lifespan=lifespan,
    )

    # Expose state for diagnostics and tests.
    app.state.settings = cfg
    app.state.db = db
    app.state.worker = worker

    @app.middleware("http")
    async def security_and_rate_limit(request: Request, call_next):
        if request.url.path.startswith("/api/") and request.url.path not in {"/api/health", "/api/ready"}:
            rl = api_limiter.check(f"ip:{_client_key(request)}", cfg.rate_limit_rpm)
            if not rl.allowed:
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    content={"detail": "Rate limit exceeded. Please retry shortly."},
                    headers={
                        "Retry-After": str(rl.retry_after),
                        "X-RateLimit-Limit": str(rl.limit),
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(rl.reset_at),
                    },
                )
            response = await call_next(request)
            response.headers["X-RateLimit-Limit"] = str(rl.limit)
            response.headers["X-RateLimit-Remaining"] = str(rl.remaining)
            response.headers["X-RateLimit-Reset"] = str(rl.reset_at)
        else:
            response = await call_next(request)

        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "An internal server error occurred."},
        )

    def _set_session_cookie(response: Response, raw_token: str) -> None:
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=raw_token,
            max_age=cfg.session_ttl_hours * 3600,
            httponly=True,
            samesite="lax",
            secure=cfg.cookie_secure,
            path="/",
        )

    def _create_session(conn, user_id: str) -> str:
        raw_token, token_hash = generate_session_token()
        expires = (datetime.now(timezone.utc) + timedelta(hours=cfg.session_ttl_hours)).isoformat(
            timespec="seconds"
        )
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (token_hash, user_id, expires, utc_now_iso()),
        )
        return raw_token

    def _extract_token(request: Request) -> str | None:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            bearer = auth[7:].strip()
            if bearer:
                return bearer
        return request.cookies.get(SESSION_COOKIE_NAME)

    def get_current_user(request: Request) -> dict[str, str]:
        raw_token = _extract_token(request)
        if not raw_token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")

        token_digest = hash_token(raw_token)
        with db.session() as conn:
            row = conn.execute(
                """
                SELECT u.id, u.email, u.name, s.expires_at
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ?
                """,
                (token_digest,),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired or invalid.")
            if str(row["expires_at"]) <= utc_now_iso():
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_digest,))
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired.")
            return {"id": str(row["id"]), "email": str(row["email"]), "name": str(row["name"])}

    # --- Health & Platform Info ---

    @app.get("/api/health")
    def health():
        return {"status": "ok", "version": __version__}

    @app.get("/api/ready")
    def ready():
        db_ok = db.ping()
        if not db_ok:
            return JSONResponse(status_code=503, content={"status": "degraded", "database": False})
        return {
            "status": "ready",
            "database": True,
            "llm_engine": cfg.active_llm_label,
            "embedding_engine": cfg.active_embedding_label,
            "demo_seeded": cfg.seed_demo,
            "demo_email": DEMO_EMAIL if cfg.seed_demo else None,
        }

    # --- Auth ---

    @app.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
    def register(payload: RegisterRequest, request: Request, response: Response):
        rl = auth_limiter.check(f"auth:{_client_key(request)}", 15)
        if not rl.allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many authentication attempts. Please wait a minute.",
                headers={"Retry-After": str(rl.retry_after)},
            )
        email = payload.email.strip().lower()
        name = payload.name.strip()
        if not _EMAIL_RE.match(email):
            raise HTTPException(status_code=400, detail="Please enter a valid email address.")

        user_id = str(uuid.uuid4())
        ws_id = str(uuid.uuid4())
        now = utc_now_iso()

        with db.transaction() as conn:
            existing = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
            if existing is not None:
                raise HTTPException(status_code=409, detail="An account with this email already exists.")

            conn.execute(
                "INSERT INTO users (id, email, name, password_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, email, name, hash_password(payload.password), now),
            )
            ws_name = f"{name.split()[0]}'s Workspace"
            conn.execute(
                """
                INSERT INTO workspaces (id, name, slug, description, created_by, daily_token_quota, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ws_id,
                    ws_name,
                    _slugify(ws_name),
                    "Personal document workspace.",
                    user_id,
                    cfg.daily_token_quota,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO workspace_members (workspace_id, user_id, role, added_at) VALUES (?, ?, 'owner', ?)",
                (ws_id, user_id, now),
            )
            raw_token = _create_session(conn, user_id)

        _set_session_cookie(response, raw_token)
        return {
            "user": {"id": user_id, "email": email, "name": name},
            "token": raw_token,
            "default_workspace_id": ws_id,
        }

    @app.post("/api/auth/login")
    def login(payload: LoginRequest, request: Request, response: Response):
        rl = auth_limiter.check(f"auth:{_client_key(request)}", 15)
        if not rl.allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many login attempts. Please wait a minute.",
                headers={"Retry-After": str(rl.retry_after)},
            )
        email = payload.email.strip().lower()
        with db.transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (utc_now_iso(),))
            user = conn.execute(
                "SELECT id, email, name, password_hash FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            if user is None or not verify_password(payload.password, str(user["password_hash"])):
                raise HTTPException(status_code=401, detail="Invalid email or password.")
            raw_token = _create_session(conn, str(user["id"]))

        _set_session_cookie(response, raw_token)
        return {
            "user": {"id": str(user["id"]), "email": str(user["email"]), "name": str(user["name"])},
            "token": raw_token,
        }

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response):
        raw_token = _extract_token(request)
        if raw_token:
            with db.transaction() as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(raw_token),))
        response.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return {"status": "signed_out"}

    @app.get("/api/auth/me")
    def me(user: dict[str, str] = Depends(get_current_user)):
        return {
            "user": user,
            "engine": {
                "llm": cfg.active_llm_label,
                "embeddings": cfg.active_embedding_label,
                "model_id": streamer.model_name,
            },
            "limits": {
                "max_upload_mb": cfg.max_upload_mb,
                "rate_limit_rpm": cfg.rate_limit_rpm,
                "query_rate_limit_rpm": cfg.query_rate_limit_rpm,
            },
        }

    # --- Workspaces & RBAC ---

    @app.get("/api/workspaces")
    def list_workspaces(user: dict[str, str] = Depends(get_current_user)):
        with db.session() as conn:
            rows = conn.execute(
                """
                SELECT w.id, w.name, w.slug, w.description, w.daily_token_quota, w.created_at,
                       m.role,
                       (SELECT COUNT(*) FROM documents d WHERE d.workspace_id = w.id) AS document_count,
                       (SELECT COUNT(*) FROM workspace_members wm WHERE wm.workspace_id = w.id) AS member_count
                FROM workspace_members m
                JOIN workspaces w ON w.id = m.workspace_id
                WHERE m.user_id = ?
                ORDER BY w.created_at ASC
                """,
                (user["id"],),
            ).fetchall()
        return {"workspaces": [dict(r) for r in rows]}

    @app.post("/api/workspaces", status_code=status.HTTP_201_CREATED)
    def create_workspace(
        payload: CreateWorkspaceRequest,
        user: dict[str, str] = Depends(get_current_user),
    ):
        ws_id = str(uuid.uuid4())
        now = utc_now_iso()
        quota = payload.daily_token_quota or cfg.daily_token_quota
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO workspaces (id, name, slug, description, created_by, daily_token_quota, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ws_id, payload.name.strip(), _slugify(payload.name), payload.description.strip(), user["id"], quota, now),
            )
            conn.execute(
                "INSERT INTO workspace_members (workspace_id, user_id, role, added_at) VALUES (?, ?, 'owner', ?)",
                (ws_id, user["id"], now),
            )
            record_audit(conn, ws_id, user["id"], "workspace.created", "workspace", ws_id)

        return {
            "workspace": {
                "id": ws_id,
                "name": payload.name.strip(),
                "slug": _slugify(payload.name),
                "description": payload.description.strip(),
                "daily_token_quota": quota,
                "role": "owner",
                "document_count": 0,
                "member_count": 1,
                "created_at": now,
            }
        }

    @app.get("/api/workspaces/{workspace_id}/members")
    def list_members(workspace_id: str, user: dict[str, str] = Depends(get_current_user)):
        with db.session() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "viewer")
            rows = conn.execute(
                """
                SELECT u.id, u.name, u.email, m.role, m.added_at
                FROM workspace_members m
                JOIN users u ON u.id = m.user_id
                WHERE m.workspace_id = ?
                ORDER BY CASE m.role WHEN 'owner' THEN 1 WHEN 'editor' THEN 2 ELSE 3 END, u.name ASC
                """,
                (workspace_id,),
            ).fetchall()
        return {"members": [dict(r) for r in rows]}

    @app.post("/api/workspaces/{workspace_id}/members", status_code=status.HTTP_201_CREATED)
    def add_member(
        workspace_id: str,
        payload: AddMemberRequest,
        user: dict[str, str] = Depends(get_current_user),
    ):
        email = payload.email.strip().lower()
        with db.transaction() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "owner")
            target = conn.execute("SELECT id, name, email FROM users WHERE email = ?", (email,)).fetchone()
            if target is None:
                raise HTTPException(
                    status_code=404,
                    detail="No CiteShelf account found for that email. Ask them to register first.",
                )
            existing = conn.execute(
                "SELECT role FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
                (workspace_id, target["id"]),
            ).fetchone()
            if existing is not None:
                raise HTTPException(status_code=409, detail="User is already a member of this workspace.")

            now = utc_now_iso()
            conn.execute(
                "INSERT INTO workspace_members (workspace_id, user_id, role, added_at) VALUES (?, ?, ?, ?)",
                (workspace_id, target["id"], payload.role, now),
            )
            record_audit(
                conn,
                workspace_id,
                user["id"],
                "member.added",
                "user",
                str(target["id"]),
                json.dumps({"role": payload.role}),
            )
        return {
            "member": {
                "id": str(target["id"]),
                "name": str(target["name"]),
                "email": str(target["email"]),
                "role": payload.role,
                "added_at": now,
            }
        }

    @app.patch("/api/workspaces/{workspace_id}/members/{member_user_id}")
    def update_member_role(
        workspace_id: str,
        member_user_id: str,
        payload: UpdateMemberRoleRequest,
        user: dict[str, str] = Depends(get_current_user),
    ):
        with db.transaction() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "owner")
            current = conn.execute(
                "SELECT role FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
                (workspace_id, member_user_id),
            ).fetchone()
            if current is None:
                raise HTTPException(status_code=404, detail="Member not found.")
            if current["role"] == "owner" and payload.role != "owner":
                owners = conn.execute(
                    "SELECT COUNT(*) AS n FROM workspace_members WHERE workspace_id = ? AND role = 'owner'",
                    (workspace_id,),
                ).fetchone()["n"]
                if owners <= 1:
                    raise HTTPException(status_code=400, detail="Cannot demote the last workspace owner.")

            conn.execute(
                "UPDATE workspace_members SET role = ? WHERE workspace_id = ? AND user_id = ?",
                (payload.role, workspace_id, member_user_id),
            )
            record_audit(
                conn,
                workspace_id,
                user["id"],
                "member.role_updated",
                "user",
                member_user_id,
                json.dumps({"role": payload.role}),
            )
        return {"status": "updated", "role": payload.role}

    @app.delete("/api/workspaces/{workspace_id}/members/{member_user_id}")
    def remove_member(
        workspace_id: str,
        member_user_id: str,
        user: dict[str, str] = Depends(get_current_user),
    ):
        with db.transaction() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "owner")
            target = conn.execute(
                "SELECT role FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
                (workspace_id, member_user_id),
            ).fetchone()
            if target is None:
                raise HTTPException(status_code=404, detail="Member not found.")
            if target["role"] == "owner":
                owners = conn.execute(
                    "SELECT COUNT(*) AS n FROM workspace_members WHERE workspace_id = ? AND role = 'owner'",
                    (workspace_id,),
                ).fetchone()["n"]
                if owners <= 1:
                    raise HTTPException(status_code=400, detail="Cannot remove the last workspace owner.")
            conn.execute(
                "DELETE FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
                (workspace_id, member_user_id),
            )
            record_audit(conn, workspace_id, user["id"], "member.removed", "user", member_user_id)
        return {"status": "removed"}

    # --- Documents & Ingestion ---

    @app.get("/api/workspaces/{workspace_id}/documents")
    def list_documents(workspace_id: str, user: dict[str, str] = Depends(get_current_user)):
        with db.session() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "viewer")
            rows = conn.execute(
                """
                SELECT d.id, d.filename, d.title, d.mime_type, d.extension, d.byte_size,
                       d.page_count, d.chunk_count, d.status, d.error_message,
                       d.created_at, d.updated_at,
                       j.id AS job_id, j.stage AS job_stage, j.progress_pct AS job_progress,
                       j.status AS job_status
                FROM documents d
                LEFT JOIN ingestion_jobs j ON j.id = (
                    SELECT j2.id FROM ingestion_jobs j2
                    WHERE j2.document_id = d.id
                    ORDER BY j2.created_at DESC
                    LIMIT 1
                )
                WHERE d.workspace_id = ?
                ORDER BY d.created_at DESC
                """,
                (workspace_id,),
            ).fetchall()
        return {"documents": [dict(r) for r in rows]}

    @app.post("/api/workspaces/{workspace_id}/documents", status_code=status.HTTP_202_ACCEPTED)
    async def upload_document(
        workspace_id: str,
        file: UploadFile = File(...),
        title: str | None = Form(default=None),
        user: dict[str, str] = Depends(get_current_user),
    ):
        with db.session() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "editor")

        original_name = file.filename or "document.txt"
        try:
            ext = validate_extension(original_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        content = await file.read(cfg.max_upload_bytes + 1)
        if len(content) > cfg.max_upload_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"File exceeds the {cfg.max_upload_mb} MB upload limit.",
            )

        try:
            validate_upload_magic(ext, content)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        digest = sha256_bytes(content)
        safe_name = sanitize_filename(original_name)
        storage_name = f"{uuid.uuid4().hex}_{safe_name}"
        dest_path = safe_storage_path(cfg.upload_dir, storage_name)
        mime_type = file.content_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        doc_title = (title or "").strip()[:120] or Path(safe_name).stem.replace("-", " ").replace("_", " ").title()

        wrote_file = False
        try:
            with db.transaction() as conn:
                dup = conn.execute(
                    "SELECT id, filename FROM documents WHERE workspace_id = ? AND sha256 = ?",
                    (workspace_id, digest),
                ).fetchone()
                if dup is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"This exact file is already in the workspace as '{dup['filename']}'.",
                    )

                dest_path.write_bytes(content)
                wrote_file = True
                doc_id = str(uuid.uuid4())
                job_id = str(uuid.uuid4())
                now = utc_now_iso()

                conn.execute(
                    """
                    INSERT INTO documents (
                        id, workspace_id, uploaded_by, filename, title, storage_name,
                        mime_type, extension, byte_size, sha256, status, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                    """,
                    (doc_id, workspace_id, user["id"], safe_name, doc_title, storage_name, mime_type, ext, len(content), digest, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO ingestion_jobs (
                        id, workspace_id, document_id, status, stage, progress_pct,
                        attempts, max_attempts, created_at, updated_at
                    )
                    VALUES (?, ?, ?, 'queued', 'queued', 0, 0, ?, ?, ?)
                    """,
                    (job_id, workspace_id, doc_id, cfg.worker_max_attempts, now, now),
                )
                record_audit(
                    conn,
                    workspace_id,
                    user["id"],
                    "document.uploaded",
                    "document",
                    doc_id,
                    json.dumps({"filename": safe_name, "bytes": len(content)}),
                )
        except Exception:
            if wrote_file:
                try:
                    dest_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Failed to remove orphan upload %s", dest_path.name)
            raise

        worker.notify()
        return {
            "document": {
                "id": doc_id,
                "filename": safe_name,
                "title": doc_title,
                "extension": ext,
                "byte_size": len(content),
                "status": "queued",
                "job_id": job_id,
            }
        }

    @app.get("/api/workspaces/{workspace_id}/documents/{document_id}")
    def get_document(
        workspace_id: str,
        document_id: str,
        user: dict[str, str] = Depends(get_current_user),
    ):
        with db.session() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "viewer")
            doc = conn.execute(
                """
                SELECT id, filename, title, mime_type, extension, byte_size,
                       page_count, chunk_count, status, error_message, created_at, updated_at
                FROM documents
                WHERE id = ? AND workspace_id = ?
                """,
                (document_id, workspace_id),
            ).fetchone()
            if doc is None:
                raise HTTPException(status_code=404, detail="Document not found.")

            pages = conn.execute(
                """
                SELECT page_number, text, char_count
                FROM document_pages
                WHERE document_id = ?
                ORDER BY page_number ASC
                """,
                (document_id,),
            ).fetchall()

        return {"document": dict(doc), "pages": [dict(p) for p in pages]}

    @app.get("/api/workspaces/{workspace_id}/documents/{document_id}/file")
    def get_document_file(
        workspace_id: str,
        document_id: str,
        user: dict[str, str] = Depends(get_current_user),
    ):
        with db.session() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "viewer")
            doc = conn.execute(
                "SELECT filename, storage_name, mime_type, extension FROM documents WHERE id = ? AND workspace_id = ?",
                (document_id, workspace_id),
            ).fetchone()
            if doc is None:
                raise HTTPException(status_code=404, detail="Document not found.")

        file_path = safe_storage_path(cfg.upload_dir, str(doc["storage_name"]))
        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="Document file is missing from storage.")

        media = "application/pdf" if doc["extension"] == ".pdf" else "text/plain; charset=utf-8"
        return FileResponse(
            path=file_path,
            media_type=media,
            headers={"Content-Disposition": f'inline; filename="{doc["filename"]}"'},
        )

    @app.post("/api/workspaces/{workspace_id}/documents/{document_id}/retry", status_code=status.HTTP_202_ACCEPTED)
    def retry_document_ingestion(
        workspace_id: str,
        document_id: str,
        user: dict[str, str] = Depends(get_current_user),
    ):
        with db.transaction() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "editor")
            doc = conn.execute(
                "SELECT id, status FROM documents WHERE id = ? AND workspace_id = ?",
                (document_id, workspace_id),
            ).fetchone()
            if doc is None:
                raise HTTPException(status_code=404, detail="Document not found.")
            if doc["status"] in {"queued", "processing"}:
                raise HTTPException(status_code=409, detail="Document ingestion is already in progress.")

            now = utc_now_iso()
            job_id = str(uuid.uuid4())
            conn.execute(
                "UPDATE documents SET status = 'queued', error_message = NULL, updated_at = ? WHERE id = ?",
                (now, document_id),
            )
            conn.execute(
                """
                INSERT INTO ingestion_jobs (
                    id, workspace_id, document_id, status, stage, progress_pct,
                    attempts, max_attempts, next_run_at, created_at, updated_at
                )
                VALUES (?, ?, ?, 'queued', 'queued', 0, 0, ?, NULL, ?, ?)
                """,
                (job_id, workspace_id, document_id, cfg.worker_max_attempts, now, now),
            )
            record_audit(conn, workspace_id, user["id"], "document.reindexed", "document", document_id)

        worker.notify()
        return {"status": "queued", "job_id": job_id}

    @app.delete("/api/workspaces/{workspace_id}/documents/{document_id}")
    def delete_document(
        workspace_id: str,
        document_id: str,
        user: dict[str, str] = Depends(get_current_user),
    ):
        storage_name: str | None = None
        with db.transaction() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "editor")
            doc = conn.execute(
                "SELECT filename, storage_name FROM documents WHERE id = ? AND workspace_id = ?",
                (document_id, workspace_id),
            ).fetchone()
            if doc is None:
                raise HTTPException(status_code=404, detail="Document not found.")
            storage_name = str(doc["storage_name"])
            conn.execute("DELETE FROM chunks_fts WHERE document_id = ?", (document_id,))
            conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
            record_audit(
                conn,
                workspace_id,
                user["id"],
                "document.deleted",
                "document",
                document_id,
                json.dumps({"filename": str(doc["filename"])}),
            )

        if storage_name:
            try:
                path = safe_storage_path(cfg.upload_dir, storage_name)
                if path.is_file():
                    path.unlink()
            except (OSError, ValueError):
                logger.warning("Could not remove deleted file %s", storage_name)

        return {"status": "deleted"}

    @app.get("/api/workspaces/{workspace_id}/jobs")
    def list_jobs(workspace_id: str, user: dict[str, str] = Depends(get_current_user)):
        with db.session() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "viewer")
            rows = conn.execute(
                """
                SELECT j.id, j.document_id, d.filename, d.title, j.status, j.stage,
                       j.progress_pct, j.attempts, j.max_attempts, j.last_error,
                       j.created_at, j.started_at, j.finished_at, j.updated_at
                FROM ingestion_jobs j
                JOIN documents d ON d.id = j.document_id
                WHERE j.workspace_id = ?
                ORDER BY j.created_at DESC
                LIMIT 25
                """,
                (workspace_id,),
            ).fetchall()
        return {"jobs": [dict(r) for r in rows]}

    # --- Conversations & Streaming RAG Query ---

    @app.get("/api/workspaces/{workspace_id}/conversations")
    def list_conversations(workspace_id: str, user: dict[str, str] = Depends(get_current_user)):
        with db.session() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "viewer")
            rows = conn.execute(
                """
                SELECT c.id, c.title, c.created_at, c.updated_at,
                       (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
                FROM conversations c
                WHERE c.workspace_id = ?
                ORDER BY c.updated_at DESC
                LIMIT 40
                """,
                (workspace_id,),
            ).fetchall()
        return {"conversations": [dict(r) for r in rows]}

    @app.get("/api/workspaces/{workspace_id}/conversations/{conversation_id}")
    def get_conversation(
        workspace_id: str,
        conversation_id: str,
        user: dict[str, str] = Depends(get_current_user),
    ):
        with db.session() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "viewer")
            conv = conn.execute(
                "SELECT id, title, created_at, updated_at FROM conversations WHERE id = ? AND workspace_id = ?",
                (conversation_id, workspace_id),
            ).fetchone()
            if conv is None:
                raise HTTPException(status_code=404, detail="Conversation not found.")
            msgs = conn.execute(
                """
                SELECT id, role, content, citations_json, model,
                       prompt_tokens, completion_tokens, latency_ms, created_at
                FROM messages
                WHERE conversation_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (conversation_id,),
            ).fetchall()

        messages = []
        for m in msgs:
            item = dict(m)
            try:
                item["citations"] = json.loads(item.pop("citations_json"))
            except ValueError:
                item["citations"] = []
            messages.append(item)
        return {"conversation": dict(conv), "messages": messages}

    @app.delete("/api/workspaces/{workspace_id}/conversations/{conversation_id}")
    def delete_conversation(
        workspace_id: str,
        conversation_id: str,
        user: dict[str, str] = Depends(get_current_user),
    ):
        with db.transaction() as conn:
            role = require_workspace_role(conn, workspace_id, user["id"], "viewer")
            conv = conn.execute(
                "SELECT id, user_id FROM conversations WHERE id = ? AND workspace_id = ?",
                (conversation_id, workspace_id),
            ).fetchone()
            if conv is None:
                raise HTTPException(status_code=404, detail="Conversation not found.")
            if str(conv["user_id"]) != user["id"] and role != "owner":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only the thread author or a workspace owner can delete this thread.",
                )
            conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
        return {"status": "deleted"}

    @app.post("/api/workspaces/{workspace_id}/query/stream")
    async def query_stream(
        workspace_id: str,
        payload: QueryRequest,
        user: dict[str, str] = Depends(get_current_user),
    ):
        rl = query_limiter.check(f"query:{user['id']}", cfg.query_rate_limit_rpm)
        if not rl.allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Query rate limit reached. Please wait a moment before asking again.",
                headers={"Retry-After": str(rl.retry_after)},
            )

        question = payload.question.strip()
        if len(question) < 2:
            raise HTTPException(status_code=400, detail="Please enter a question.")

        with db.transaction() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "viewer")
            check_daily_quota(conn, workspace_id)

            conv_id = payload.conversation_id
            now = utc_now_iso()
            if conv_id:
                existing_conv = conn.execute(
                    "SELECT id FROM conversations WHERE id = ? AND workspace_id = ?",
                    (conv_id, workspace_id),
                ).fetchone()
                if existing_conv is None:
                    raise HTTPException(status_code=404, detail="Conversation not found.")
            else:
                conv_id = str(uuid.uuid4())
                title = question[:72] + ("..." if len(question) > 72 else "")
                conn.execute(
                    """
                    INSERT INTO conversations (id, workspace_id, user_id, title, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (conv_id, workspace_id, user["id"], title, now, now),
                )

            user_msg_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO messages (id, conversation_id, role, content, created_at)
                VALUES (?, ?, 'user', ?, ?)
                """,
                (user_msg_id, conv_id, question, now),
            )
            conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conv_id))

            retrieved = hybrid_search(
                conn=conn,
                embedder=embedder,
                workspace_id=workspace_id,
                question=question,
                document_ids=payload.document_ids,
                top_k=payload.top_k,
            )

        citations = [
            {
                "index": idx,
                "document_id": c.document_id,
                "filename": c.filename,
                "title": c.title,
                "page_number": c.page_number,
                "quote": c.quote,
                "score": c.score,
                "vector_score": c.vector_score,
                "bm25_rank": c.bm25_rank,
                "vector_rank": c.vector_rank,
                "char_start": c.char_start,
                "char_end": c.char_end,
            }
            for idx, c in enumerate(retrieved, start=1)
        ]

        async def event_generator():
            started = time.perf_counter()
            yield _sse_event(
                "meta",
                {
                    "conversation_id": conv_id,
                    "model": streamer.model_name,
                    "citations": citations,
                },
            )

            parts: list[str] = []
            prompt_tokens = 0
            completion_tokens = 0

            try:
                async for delta, p_tok, c_tok in streamer.stream(question, retrieved):
                    if delta:
                        parts.append(delta)
                        yield _sse_event("token", {"text": delta})
                    if p_tok is not None:
                        prompt_tokens = p_tok
                    if c_tok is not None:
                        completion_tokens = c_tok
            except Exception as exc:
                logger.exception("Answer streaming failed")
                yield _sse_event("error", {"detail": f"Generation failed: {exc}"})
                return

            answer_text = "".join(parts).strip()
            latency_ms = int((time.perf_counter() - started) * 1000)
            assistant_msg_id = str(uuid.uuid4())
            now_done = utc_now_iso()

            with db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO messages (
                        id, conversation_id, role, content, citations_json,
                        model, prompt_tokens, completion_tokens, latency_ms, created_at
                    )
                    VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        assistant_msg_id,
                        conv_id,
                        answer_text,
                        json.dumps(citations),
                        streamer.model_name,
                        prompt_tokens,
                        completion_tokens,
                        latency_ms,
                        now_done,
                    ),
                )
                conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now_done, conv_id))
                cost_usd = record_usage(
                    conn,
                    workspace_id=workspace_id,
                    user_id=user["id"],
                    event_type="query",
                    model=streamer.model_name,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    latency_ms=latency_ms,
                )

            yield _sse_event(
                "done",
                {
                    "message_id": assistant_msg_id,
                    "conversation_id": conv_id,
                    "model": streamer.model_name,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "estimated_cost_usd": cost_usd,
                    "latency_ms": latency_ms,
                },
            )

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # --- Usage & Audit ---

    @app.get("/api/workspaces/{workspace_id}/usage")
    def workspace_usage(workspace_id: str, user: dict[str, str] = Depends(get_current_user)):
        with db.session() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "viewer")
            summary = get_workspace_usage_summary(conn, workspace_id)
        return {
            "usage": summary,
            "engine": {
                "llm": cfg.active_llm_label,
                "embeddings": cfg.active_embedding_label,
            },
        }

    @app.get("/api/workspaces/{workspace_id}/audit")
    def workspace_audit(workspace_id: str, user: dict[str, str] = Depends(get_current_user)):
        with db.session() as conn:
            require_workspace_role(conn, workspace_id, user["id"], "owner")
            rows = conn.execute(
                """
                SELECT a.id, a.action, a.resource_type, a.resource_id, a.metadata_json,
                       a.created_at, u.name AS user_name, u.email AS user_email
                FROM audit_logs a
                LEFT JOIN users u ON u.id = a.user_id
                WHERE a.workspace_id = ?
                ORDER BY a.created_at DESC
                LIMIT 50
                """,
                (workspace_id,),
            ).fetchall()
        return {"events": [dict(r) for r in rows]}

    # --- Static Frontend ---

    if cfg.frontend_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(cfg.frontend_dir)), name="static")

        @app.get("/", include_in_schema=False)
        def serve_index():
            return FileResponse(cfg.frontend_dir / "index.html")

    return app
