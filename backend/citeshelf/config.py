"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv_if_present(path: Path) -> None:
    """Minimal .env loader that never overrides already-set environment variables."""
    if not path.is_file():
        return
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(value, minimum)


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return max(value, minimum)


def _resolve_path(raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else (PROJECT_ROOT / path).resolve()


@dataclass(frozen=True, slots=True)
class Settings:
    env: str
    host: str
    port: int
    data_dir: Path
    db_path: Path
    upload_dir: Path
    frontend_dir: Path
    sample_docs_dir: Path
    max_upload_mb: int
    max_pages: int
    chunk_size: int
    chunk_overlap: int
    worker_poll_seconds: float
    worker_max_attempts: int
    session_ttl_hours: int
    rate_limit_rpm: int
    query_rate_limit_rpm: int
    daily_token_quota: int
    cookie_secure: bool
    seed_demo: bool
    llm_provider: str
    embedding_provider: str
    openai_api_key: str
    openai_chat_model: str
    openai_embedding_model: str
    openai_base_url: str
    anthropic_api_key: str
    anthropic_model: str

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def active_llm_label(self) -> str:
        if self.llm_provider == "openai" and self.openai_api_key:
            return f"OpenAI ({self.openai_chat_model})"
        if self.llm_provider == "anthropic" and self.anthropic_api_key:
            return f"Anthropic ({self.anthropic_model})"
        return "Local Extractive RAG"

    @property
    def active_embedding_label(self) -> str:
        if self.embedding_provider == "openai" and self.openai_api_key:
            return f"OpenAI ({self.openai_embedding_model})"
        return "Local Hashing Vector (256d)"

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv_if_present(PROJECT_ROOT / ".env")
        data_dir = _resolve_path(os.getenv("CITESHELF_DATA_DIR", "data"))
        db_path = _resolve_path(os.getenv("CITESHELF_DB_PATH", str(data_dir / "citeshelf.db")))
        upload_dir = _resolve_path(os.getenv("CITESHELF_UPLOAD_DIR", str(data_dir / "uploads")))
        chunk_size = _env_int("CITESHELF_CHUNK_SIZE", 900, minimum=200)
        chunk_overlap = min(_env_int("CITESHELF_CHUNK_OVERLAP", 160, minimum=0), chunk_size // 2)

        return cls(
            env=os.getenv("CITESHELF_ENV", "development").strip().lower(),
            host=os.getenv("CITESHELF_HOST", "127.0.0.1").strip(),
            port=_env_int("CITESHELF_PORT", 8000, minimum=1),
            data_dir=data_dir,
            db_path=db_path,
            upload_dir=upload_dir,
            frontend_dir=PROJECT_ROOT / "frontend",
            sample_docs_dir=PROJECT_ROOT / "sample_docs",
            max_upload_mb=_env_int("CITESHELF_MAX_UPLOAD_MB", 25, minimum=1),
            max_pages=_env_int("CITESHELF_MAX_PAGES", 250, minimum=1),
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            worker_poll_seconds=_env_float("CITESHELF_WORKER_POLL_SECONDS", 0.5, minimum=0.05),
            worker_max_attempts=_env_int("CITESHELF_WORKER_MAX_ATTEMPTS", 3, minimum=1),
            session_ttl_hours=_env_int("CITESHELF_SESSION_TTL_HOURS", 72, minimum=1),
            rate_limit_rpm=_env_int("CITESHELF_RATE_LIMIT_RPM", 60, minimum=1),
            query_rate_limit_rpm=_env_int("CITESHELF_QUERY_RATE_LIMIT_RPM", 20, minimum=1),
            daily_token_quota=_env_int("CITESHELF_DAILY_TOKEN_QUOTA", 250_000, minimum=1_000),
            cookie_secure=_env_bool("CITESHELF_COOKIE_SECURE", False),
            seed_demo=_env_bool("CITESHELF_SEED_DEMO", True),
            llm_provider=os.getenv("CITESHELF_LLM_PROVIDER", "local").strip().lower(),
            embedding_provider=os.getenv("CITESHELF_EMBEDDING_PROVIDER", "local").strip().lower(),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            openai_chat_model=os.getenv("OPENAI_CHAT_MODEL", "gpt-4o-mini").strip(),
            openai_embedding_model=os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small").strip(),
            openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
            anthropic_model=os.getenv("ANTHROPIC_MODEL", "claude-3-5-haiku-latest").strip(),
        )
