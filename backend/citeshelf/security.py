"""Password hashing, session token helpers, and safe file-handling utilities."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from pathlib import Path

PBKDF2_ITERATIONS = 210_000
SALT_BYTES = 16
SESSION_COOKIE_NAME = "citeshelf_session"
ALLOWED_EXTENSIONS = {".pdf", ".md", ".markdown", ".txt"}

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def hash_password(password: str) -> str:
    """Hash a password with per-user random salt using PBKDF2-HMAC-SHA256."""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password in constant time against a stored PBKDF2 hash."""
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def generate_session_token() -> tuple[str, str]:
    """Return (raw_token, sha256_token_hash). Only the hash is persisted."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sanitize_filename(filename: str) -> str:
    """Strip directory components and normalize unsafe characters."""
    base = Path(filename.replace("\\", "/")).name.strip()
    if not base:
        return "document.txt"
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._")
    if not cleaned:
        return "document.txt"
    return cleaned[:160]


def validate_extension(filename: str) -> str:
    """Return lowercase supported extension or raise ValueError."""
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise ValueError(f"Unsupported file type '{ext or 'none'}'. Allowed: {allowed}")
    return ext


def safe_storage_path(base_dir: Path, relative_name: str) -> Path:
    """Resolve a path strictly inside base_dir to prevent path traversal."""
    root = base_dir.resolve()
    candidate = (root / relative_name).resolve()
    if root not in candidate.parents and candidate != root:
        raise ValueError("Invalid storage path.")
    return candidate


def validate_upload_magic(ext: str, content: bytes) -> None:
    """Lightweight content check so non-PDF binaries cannot masquerade as PDFs."""
    if not content:
        raise ValueError("Uploaded file is empty.")
    if ext == ".pdf" and not content[:1024].lstrip().startswith(b"%PDF-"):
        raise ValueError("File does not appear to be a valid PDF document.")
    if ext in {".txt", ".md", ".markdown"} and b"\x00" in content[:4096]:
        raise ValueError("Text document contains unexpected binary bytes.")
