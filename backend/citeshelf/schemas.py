"""Pydantic v2 request and response schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

RoleLiteral = Literal["owner", "editor", "viewer"]


class RegisterRequest(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    email: str = Field(min_length=5, max_length=160)
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: str = Field(min_length=5, max_length=160)
    password: str = Field(min_length=1, max_length=128)


class CreateWorkspaceRequest(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    description: str = Field(default="", max_length=300)
    daily_token_quota: int | None = Field(default=None, ge=1_000, le=50_000_000)


class AddMemberRequest(BaseModel):
    email: str = Field(min_length=5, max_length=160)
    role: RoleLiteral = "viewer"


class UpdateMemberRoleRequest(BaseModel):
    role: RoleLiteral


class QueryRequest(BaseModel):
    question: str = Field(min_length=2, max_length=2_000)
    conversation_id: str | None = None
    document_ids: list[str] | None = None
    top_k: int = Field(default=5, ge=1, le=12)
