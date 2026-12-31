"""End-to-end API tests covering auth, RBAC, ingestion, streaming RAG, and metering."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from backend.citeshelf.app import create_app
from backend.citeshelf.config import Settings


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    data_dir = tmp_path / "data"
    defaults = dict(
        env="test",
        host="127.0.0.1",
        port=8000,
        data_dir=data_dir,
        db_path=data_dir / "citeshelf.db",
        upload_dir=data_dir / "uploads",
        frontend_dir=Path(__file__).resolve().parents[1] / "frontend",
        sample_docs_dir=Path(__file__).resolve().parents[1] / "sample_docs",
        max_upload_mb=5,
        max_pages=50,
        chunk_size=600,
        chunk_overlap=100,
        worker_poll_seconds=0.05,
        worker_max_attempts=2,
        session_ttl_hours=24,
        rate_limit_rpm=200,
        query_rate_limit_rpm=50,
        daily_token_quota=50_000,
        cookie_secure=False,
        seed_demo=False,
        llm_provider="local",
        embedding_provider="local",
        openai_api_key="",
        openai_chat_model="gpt-4o-mini",
        openai_embedding_model="text-embedding-3-small",
        openai_base_url="https://api.openai.com/v1",
        anthropic_api_key="",
        anthropic_model="claude-3-5-haiku-latest",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _parse_sse(raw_text: str) -> list[tuple[str, dict]]:
    events = []
    for block in raw_text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        event_type = "message"
        data_str = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                event_type = line[6:].strip()
            elif line.startswith("data:"):
                data_str += line[5:].strip()
        if data_str:
            events.append((event_type, json.loads(data_str)))
    return events


def test_full_workspace_rbac_ingestion_and_streaming(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/ready").json()["status"] == "ready"
        assert client.get("/api/workspaces").status_code == 401

        # Register owner
        reg_owner = client.post(
            "/api/auth/register",
            json={"name": "Owner One", "email": "owner@example.com", "password": "OwnerPassword123!"},
        )
        assert reg_owner.status_code == 201
        owner_token = reg_owner.json()["token"]
        ws_id = reg_owner.json()["default_workspace_id"]
        owner_headers = {"Authorization": f"Bearer {owner_token}"}

        # Register second user (will be added as viewer)
        reg_viewer = client.post(
            "/api/auth/register",
            json={"name": "Viewer Two", "email": "viewer@example.com", "password": "ViewerPassword123!"},
        )
        assert reg_viewer.status_code == 201
        viewer_token = reg_viewer.json()["token"]
        viewer_headers = {"Authorization": f"Bearer {viewer_token}"}

        # Non-member cannot access owner's workspace
        assert client.get(f"/api/workspaces/{ws_id}/documents", headers=viewer_headers).status_code == 403

        # Owner adds viewer
        add = client.post(
            f"/api/workspaces/{ws_id}/members",
            json={"email": "viewer@example.com", "role": "viewer"},
            headers=owner_headers,
        )
        assert add.status_code == 201

        # Viewer can read, but cannot upload or inspect owner audit logs
        assert client.get(f"/api/workspaces/{ws_id}/documents", headers=viewer_headers).status_code == 200
        assert client.get(f"/api/workspaces/{ws_id}/audit", headers=viewer_headers).status_code == 403
        blocked_upload = client.post(
            f"/api/workspaces/{ws_id}/documents",
            files={"file": ("blocked.txt", b"hello world", "text/plain")},
            headers=viewer_headers,
        )
        assert blocked_upload.status_code == 403

        # Reject fake PDF upload
        fake_pdf = client.post(
            f"/api/workspaces/{ws_id}/documents",
            files={"file": ("fake.pdf", b"not a real pdf", "application/pdf")},
            headers=owner_headers,
        )
        assert fake_pdf.status_code == 400

        # Owner uploads valid markdown document
        doc_bytes = (
            b"# Billing Spec\n\n"
            b"Invoices are finalized automatically on the first business day of every month. "
            b"Enterprise accounts receive a 30-day payment window.\n\n"
            b"---page---\n\n"
            b"## Refund Window\n\n"
            b"Refund requests must be submitted within 14 calendar days with an invoice ID."
        )
        upload = client.post(
            f"/api/workspaces/{ws_id}/documents",
            files={"file": ("billing-spec.md", doc_bytes, "text/markdown")},
            headers=owner_headers,
        )
        assert upload.status_code == 202
        doc_id = upload.json()["document"]["id"]

        # Duplicate SHA-256 upload returns 409
        dup = client.post(
            f"/api/workspaces/{ws_id}/documents",
            files={"file": ("billing-copy.md", doc_bytes, "text/markdown")},
            headers=owner_headers,
        )
        assert dup.status_code == 409

        # Wait briefly for background worker to finish indexing
        status_value = "queued"
        for _ in range(40):
            docs = client.get(f"/api/workspaces/{ws_id}/documents", headers=owner_headers).json()["documents"]
            matched = next(d for d in docs if d["id"] == doc_id)
            status_value = matched["status"]
            if status_value == "ready":
                assert matched["page_count"] == 2
                break
            time.sleep(0.1)
        assert status_value == "ready"

        # Stream cited query as viewer (read access allowed)
        resp = client.post(
            f"/api/workspaces/{ws_id}/query/stream",
            json={"question": "How many days is the refund request window?"},
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        events = _parse_sse(resp.text)
        event_names = [name for name, _ in events]
        assert "meta" in event_names
        assert "token" in event_names
        assert "done" in event_names

        meta = next(payload for name, payload in events if name == "meta")
        assert len(meta["citations"]) >= 1
        assert meta["citations"][0]["page_number"] == 2
        assert "14 calendar days" in meta["citations"][0]["quote"]

        # Usage metering recorded both ingestion and query
        usage = client.get(f"/api/workspaces/{ws_id}/usage", headers=owner_headers).json()["usage"]
        assert usage["queries_run"] == 1
        assert usage["documents"] == 1
        assert usage["total_tokens"] > 0

        # Audit log accessible to owner
        audit = client.get(f"/api/workspaces/{ws_id}/audit", headers=owner_headers).json()["events"]
        assert any(ev["action"] == "document.uploaded" for ev in audit)

        # Last owner cannot demote or remove self
        me_id = client.get("/api/auth/me", headers=owner_headers).json()["user"]["id"]
        assert (
            client.patch(
                f"/api/workspaces/{ws_id}/members/{me_id}",
                json={"role": "viewer"},
                headers=owner_headers,
            ).status_code
            == 400
        )
        assert (
            client.delete(
                f"/api/workspaces/{ws_id}/members/{me_id}",
                headers=owner_headers,
            ).status_code
            == 400
        )

        # Delete document removes chunks_fts entries cleanly
        del_doc = client.delete(f"/api/workspaces/{ws_id}/documents/{doc_id}", headers=owner_headers)
        assert del_doc.status_code == 200
        with app.state.db.session() as conn:
            remaining_fts = conn.execute(
                "SELECT COUNT(*) AS n FROM chunks_fts WHERE document_id = ?",
                (doc_id,),
            ).fetchone()["n"]
            assert remaining_fts == 0

        # Conversation deletion: owner can delete viewer's thread
        conv_id = meta["conversation_id"]
        assert (
            client.delete(
                f"/api/workspaces/{ws_id}/conversations/{conv_id}",
                headers=owner_headers,
            ).status_code
            == 200
        )


def test_corrupted_pdf_fails_and_retry_requeues(tmp_path: Path):
    app = create_app(_make_settings(tmp_path, worker_max_attempts=1))
    with TestClient(app) as client:
        reg = client.post(
            "/api/auth/register",
            json={"name": "Ops User", "email": "ops@example.com", "password": "OpsPassword123!"},
        )
        ws_id = reg.json()["default_workspace_id"]
        headers = {"Authorization": f"Bearer {reg.json()['token']}"}

        # Valid %PDF- magic header but corrupted body
        up = client.post(
            f"/api/workspaces/{ws_id}/documents",
            files={"file": ("broken.pdf", b"%PDF-1.7\nGARBAGE_BYTES_NO_XREF", "application/pdf")},
            headers=headers,
        )
        assert up.status_code == 202
        doc_id = up.json()["document"]["id"]

        final_status = "queued"
        err_msg = None
        for _ in range(40):
            docs = client.get(f"/api/workspaces/{ws_id}/documents", headers=headers).json()["documents"]
            matched = next(d for d in docs if d["id"] == doc_id)
            final_status = matched["status"]
            err_msg = matched["error_message"]
            if final_status == "failed":
                break
            time.sleep(0.1)
        assert final_status == "failed"
        assert err_msg

        retry = client.post(f"/api/workspaces/{ws_id}/documents/{doc_id}/retry", headers=headers)
        assert retry.status_code == 202
        assert retry.json()["status"] == "queued"


def test_rate_limit_and_daily_quota_enforcement(tmp_path: Path):
    # Low daily token quota + low global API rate limit
    app = create_app(_make_settings(tmp_path, rate_limit_rpm=5, daily_token_quota=1_000))
    with TestClient(app) as client:
        reg = client.post(
            "/api/auth/register",
            json={"name": "Quota User", "email": "quota@example.com", "password": "QuotaPassword123!"},
        )
        assert reg.status_code == 201
        assert "x-ratelimit-limit" in reg.headers
        ws_id = reg.json()["default_workspace_id"]
        headers = {"Authorization": f"Bearer {reg.json()['token']}"}

        # Seed usage event exceeding quota
        with app.state.db.transaction() as conn:
            from backend.citeshelf.metering import record_usage

            record_usage(conn, ws_id, None, "query", "local-extractive", 1_500, 0)

        over_quota = client.post(
            f"/api/workspaces/{ws_id}/query/stream",
            json={"question": "Should be blocked by daily quota"},
            headers=headers,
        )
        assert over_quota.status_code == 429
        assert "quota" in over_quota.json()["detail"].lower()

        # Exhaust remaining global API rate limit
        statuses = [client.get("/api/workspaces", headers=headers).status_code for _ in range(5)]
        assert 429 in statuses


def test_auth_login_rate_limiting(tmp_path: Path):
    app = create_app(_make_settings(tmp_path, rate_limit_rpm=100))
    with TestClient(app) as client:
        codes = [
            client.post(
                "/api/auth/login",
                json={"email": "nobody@example.com", "password": "wrong"},
            ).status_code
            for _ in range(16)
        ]
        assert codes[-1] == 429

