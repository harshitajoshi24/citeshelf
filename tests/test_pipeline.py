"""Unit tests for security helpers, parsing, chunk offsets, embeddings, and hybrid search."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.citeshelf.db import Database
from backend.citeshelf.embeddings import LocalHashingEmbedder, cosine_similarity
from backend.citeshelf.parsers import ExtractedPage, best_quote_span, chunk_pages, extract_pages
from backend.citeshelf.retrieval import hybrid_search
from backend.citeshelf.security import (
    hash_password,
    safe_storage_path,
    sanitize_filename,
    validate_extension,
    validate_upload_magic,
    verify_password,
)


def test_password_hashing_round_trip():
    hashed = hash_password("StrongPass!2026")
    assert hashed.startswith("pbkdf2_sha256$")
    assert verify_password("StrongPass!2026", hashed) is True
    assert verify_password("WrongPassword", hashed) is False
    assert verify_password("StrongPass!2026", "malformed") is False


def test_filename_and_extension_validation(tmp_path: Path):
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("Q4 Report (Final)!.pdf") == "Q4_Report_Final_.pdf"
    assert validate_extension("notes.PDF") == ".pdf"
    assert validate_extension("guide.md") == ".md"
    with pytest.raises(ValueError):
        validate_extension("script.exe")

    with pytest.raises(ValueError):
        safe_storage_path(tmp_path, "../escape.txt")

    with pytest.raises(ValueError):
        validate_upload_magic(".pdf", b"not actually a pdf")
    validate_upload_magic(".pdf", b"%PDF-1.7\n%ok")


def test_chunk_pages_preserves_exact_offsets():
    page_text = (
        "First paragraph explains authentication using PBKDF2 hashing. "
        "It uses random salts and constant-time checks.\n\n"
        "Second paragraph covers background ingestion jobs and retry policies. "
        "Failed jobs retry three times before stopping.\n\n"
        "Third paragraph defines daily workspace token quotas and HTTP 429 limits."
    )
    chunks = chunk_pages([ExtractedPage(page_number=1, text=page_text)], chunk_size=220, chunk_overlap=40)
    assert len(chunks) >= 2
    for chunk in chunks:
        assert page_text[chunk.char_start : chunk.char_end] == chunk.text
        assert chunk.page_number == 1
        assert chunk.token_count > 0

    quote, rel_offset = best_quote_span(chunks[0].text, {"pbkdf2", "salts"})
    assert "PBKDF2" in quote
    assert rel_offset >= 0


def test_embeddings_similarity_prefers_related_text():
    embedder = LocalHashingEmbedder()
    v_a = embedder.embed_query("PBKDF2 password hashing and session security")
    v_b = embedder.embed_query("Password hashing using PBKDF2 with random salts")
    v_c = embedder.embed_query("Quarterly catering budget and lunch menu options")

    assert cosine_similarity(v_a, v_b) > cosine_similarity(v_a, v_c)


def test_extract_sample_pdf_and_markdown():
    sample_dir = Path(__file__).resolve().parents[1] / "sample_docs"
    md_pages = extract_pages(sample_dir / "incident-response-runbook.md", ".md")
    assert len(md_pages) == 3
    assert "SEV-1" in md_pages[0].text

    pdf_path = sample_dir / "q4-architecture-review.pdf"
    if pdf_path.is_file():
        pdf_pages = extract_pages(pdf_path, ".pdf")
        assert len(pdf_pages) == 3
        assert "Reciprocal Rank Fusion" in pdf_pages[0].text


def test_hybrid_search_enforces_workspace_isolation(tmp_path: Path):
    import json

    db = Database(tmp_path / "test.db")
    db.initialize()
    embedder = LocalHashingEmbedder()

    with db.transaction() as conn:
        for uid, email in [("u1", "a@example.com")]:
            conn.execute(
                "INSERT INTO users VALUES (?, ?, 'User', 'hash', '2026-01-01T00:00:00+00:00')",
                (uid, email),
            )
        for ws, name in [("ws1", "One"), ("ws2", "Two")]:
            conn.execute(
                "INSERT INTO workspaces VALUES (?, ?, ?, '', 'u1', 100000, '2026-01-01T00:00:00+00:00')",
                (ws, name, name.lower()),
            )
            conn.execute(
                """
                INSERT INTO documents VALUES (
                    ?, ?, 'u1', 'doc.txt', 'Secret Doc', 's.txt', 'text/plain', '.txt',
                    100, ?, 1, 1, 'ready', NULL, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
                )
                """,
                (f"d-{ws}", ws, f"sha-{ws}"),
            )

        text_1 = "Project Apollo uses PostgreSQL replication with read replicas."
        text_2 = "Project Borealis tracks warehouse barcode scanners."
        for ws, cid, text in [("ws1", "c1", text_1), ("ws2", "c2", text_2)]:
            vec = json.dumps(embedder.embed_query(text))
            conn.execute(
                "INSERT INTO chunks VALUES (?, ?, ?, 1, 0, ?, 0, ?, 10, ?)",
                (cid, ws, f"d-{ws}", text, len(text), vec),
            )
            conn.execute(
                "INSERT INTO chunks_fts VALUES (?, ?, ?, ?)",
                (cid, ws, f"d-{ws}", text),
            )

        results_ws1 = hybrid_search(conn, embedder, "ws1", "warehouse barcode scanners", top_k=5)
        assert all(r.document_id == "d-ws1" for r in results_ws1)

        results_ws2 = hybrid_search(conn, embedder, "ws2", "warehouse barcode scanners", top_k=5)
        assert len(results_ws2) == 1
        assert results_ws2[0].document_id == "d-ws2"
