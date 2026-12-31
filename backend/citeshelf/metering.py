"""Token usage tracking, cost estimation, and daily workspace quota enforcement."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from fastapi import HTTPException, status

from .db import utc_now_iso

# Approximate USD per 1M tokens for reporting (local engine is $0).
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "local-extractive": (0.0, 0.0),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "claude-3-5-haiku-latest": (0.80, 4.00),
    "claude-3-5-sonnet-latest": (3.00, 15.00),
}


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_price, out_price = MODEL_PRICING_PER_1M.get(model, (0.0, 0.0))
    cost = (prompt_tokens * in_price + completion_tokens * out_price) / 1_000_000.0
    return round(cost, 6)


def _today_start_iso() -> str:
    now = datetime.now(timezone.utc)
    return datetime(now.year, now.month, now.day, tzinfo=timezone.utc).isoformat(timespec="seconds")


def get_tokens_used_today(conn: sqlite3.Connection, workspace_id: str) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(total_tokens), 0) AS used
        FROM usage_events
        WHERE workspace_id = ? AND created_at >= ?
        """,
        (workspace_id, _today_start_iso()),
    ).fetchone()
    return int(row["used"]) if row else 0


def check_daily_quota(conn: sqlite3.Connection, workspace_id: str) -> tuple[int, int]:
    ws = conn.execute(
        "SELECT daily_token_quota FROM workspaces WHERE id = ?",
        (workspace_id,),
    ).fetchone()
    quota = int(ws["daily_token_quota"]) if ws else 250_000
    used = get_tokens_used_today(conn, workspace_id)
    if used >= quota:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Workspace daily token quota exceeded ({used:,} / {quota:,} tokens).",
        )
    return used, quota


def record_usage(
    conn: sqlite3.Connection,
    workspace_id: str,
    user_id: str | None,
    event_type: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    latency_ms: int = 0,
) -> float:
    total = prompt_tokens + completion_tokens
    cost = estimate_cost_usd(model, prompt_tokens, completion_tokens)
    conn.execute(
        """
        INSERT INTO usage_events (
            workspace_id, user_id, event_type, model,
            prompt_tokens, completion_tokens, total_tokens,
            estimated_cost_usd, latency_ms, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            workspace_id,
            user_id,
            event_type,
            model,
            prompt_tokens,
            completion_tokens,
            total,
            cost,
            latency_ms,
            utc_now_iso(),
        ),
    )
    return cost


def get_workspace_usage_summary(conn: sqlite3.Connection, workspace_id: str) -> dict:
    ws = conn.execute(
        "SELECT daily_token_quota FROM workspaces WHERE id = ?",
        (workspace_id,),
    ).fetchone()
    quota = int(ws["daily_token_quota"]) if ws else 250_000
    today_used = get_tokens_used_today(conn, workspace_id)

    doc_stats = conn.execute(
        """
        SELECT
            COUNT(*) AS total_documents,
            COALESCE(SUM(CASE WHEN status = 'ready' THEN 1 ELSE 0 END), 0) AS ready_documents,
            COALESCE(SUM(page_count), 0) AS total_pages,
            COALESCE(SUM(chunk_count), 0) AS total_chunks,
            COALESCE(SUM(byte_size), 0) AS total_bytes
        FROM documents
        WHERE workspace_id = ?
        """,
        (workspace_id,),
    ).fetchone()

    totals = conn.execute(
        """
        SELECT
            COUNT(*) AS total_events,
            COALESCE(SUM(CASE WHEN event_type = 'query' THEN 1 ELSE 0 END), 0) AS total_queries,
            COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
            COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
            COALESCE(SUM(total_tokens), 0) AS total_tokens,
            COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd,
            COALESCE(AVG(CASE WHEN event_type = 'query' THEN latency_ms END), 0) AS avg_latency_ms
        FROM usage_events
        WHERE workspace_id = ?
        """,
        (workspace_id,),
    ).fetchone()

    daily_rows = conn.execute(
        """
        SELECT substr(created_at, 1, 10) AS day,
               SUM(total_tokens) AS tokens,
               COUNT(*) AS events
        FROM usage_events
        WHERE workspace_id = ?
        GROUP BY day
        ORDER BY day DESC
        LIMIT 7
        """,
        (workspace_id,),
    ).fetchall()

    return {
        "documents": int(doc_stats["total_documents"]),
        "ready_documents": int(doc_stats["ready_documents"]),
        "pages_indexed": int(doc_stats["total_pages"]),
        "chunks_indexed": int(doc_stats["total_chunks"]),
        "storage_bytes": int(doc_stats["total_bytes"]),
        "queries_run": int(totals["total_queries"]),
        "prompt_tokens": int(totals["prompt_tokens"]),
        "completion_tokens": int(totals["completion_tokens"]),
        "total_tokens": int(totals["total_tokens"]),
        "estimated_cost_usd": round(float(totals["estimated_cost_usd"]), 6),
        "avg_query_latency_ms": round(float(totals["avg_latency_ms"]), 1),
        "today_tokens": today_used,
        "daily_token_quota": quota,
        "quota_used_pct": round(min(100.0, (today_used / quota) * 100.0), 1) if quota else 0.0,
        "recent_days": [
            {"day": str(r["day"]), "tokens": int(r["tokens"]), "events": int(r["events"])}
            for r in reversed(daily_rows)
        ],
    }
