"""Role-based access control (RBAC) helpers for multi-tenant workspaces."""

from __future__ import annotations

import sqlite3

from fastapi import HTTPException, status

ROLE_RANK: dict[str, int] = {
    "viewer": 1,
    "editor": 2,
    "owner": 3,
}

VALID_ROLES = tuple(ROLE_RANK.keys())


def get_workspace_role(conn: sqlite3.Connection, workspace_id: str, user_id: str) -> str | None:
    row = conn.execute(
        "SELECT role FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
        (workspace_id, user_id),
    ).fetchone()
    return str(row["role"]) if row else None


def require_workspace_role(
    conn: sqlite3.Connection,
    workspace_id: str,
    user_id: str,
    min_role: str = "viewer",
) -> str:
    ws = conn.execute("SELECT id FROM workspaces WHERE id = ?", (workspace_id,)).fetchone()
    if ws is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found.")

    role = get_workspace_role(conn, workspace_id, user_id)
    if role is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have access to this workspace.")

    if ROLE_RANK.get(role, 0) < ROLE_RANK[min_role]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"This action requires the '{min_role}' role or higher (your role: '{role}').",
        )
    return role
