"""Hybrid retrieval combining SQLite FTS5 BM25 and cosine vector similarity via RRF."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass

from .embeddings import Embedder, cosine_similarity, tokenize_for_embedding
from .parsers import best_quote_span

_FTS_TERM_RE = re.compile(r"[A-Za-z0-9]{2,}")
RRF_K = 60


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    chunk_id: str
    document_id: str
    filename: str
    title: str
    page_number: int
    text: str
    quote: str
    char_start: int
    char_end: int
    quote_offset: int
    score: float
    bm25_rank: int | None
    vector_rank: int | None
    vector_score: float


def _build_fts_query(question: str) -> str:
    terms = []
    seen = set()
    for match in _FTS_TERM_RE.findall(question.lower()):
        if match not in seen:
            seen.add(match)
            terms.append(f'"{match}"*')
    if not terms:
        return ""
    return " OR ".join(terms[:16])


def hybrid_search(
    conn: sqlite3.Connection,
    embedder: Embedder,
    workspace_id: str,
    question: str,
    document_ids: list[str] | None = None,
    top_k: int = 5,
    candidate_limit: int = 40,
) -> list[RetrievedChunk]:
    """Run BM25 lexical + dense cosine search strictly within one workspace, fused with RRF."""
    query_terms = set(tokenize_for_embedding(question))
    if not query_terms:
        query_terms = set(_FTS_TERM_RE.findall(question.lower()))

    doc_filter_sql = ""
    doc_filter_params: list[str] = []
    if document_ids:
        placeholders = ",".join("?" for _ in document_ids)
        doc_filter_sql = f" AND c.document_id IN ({placeholders})"
        doc_filter_params = list(document_ids)

    # 1. Lexical leg (SQLite FTS5 BM25)
    bm25_ranks: dict[str, int] = {}
    fts_query = _build_fts_query(question)
    if fts_query:
        sql = f"""
            SELECT f.chunk_id, bm25(chunks_fts) AS rank_score
            FROM chunks_fts f
            JOIN chunks c ON c.id = f.chunk_id
            JOIN documents d ON d.id = c.document_id
            WHERE chunks_fts MATCH ?
              AND f.workspace_id = ?
              AND d.status = 'ready'
              {doc_filter_sql}
            ORDER BY rank_score ASC
            LIMIT ?
        """
        try:
            rows = conn.execute(
                sql,
                [fts_query, workspace_id, *doc_filter_params, candidate_limit],
            ).fetchall()
            for idx, row in enumerate(rows, start=1):
                bm25_ranks[str(row["chunk_id"])] = idx
        except sqlite3.OperationalError:
            # Graceful fallback if FTS rejects an unusual query token.
            bm25_ranks = {}

    # 2. Vector leg (cosine similarity scoped to workspace)
    query_vec = embedder.embed_query(question)
    vec_sql = f"""
        SELECT c.id, c.document_id, c.page_number, c.text, c.char_start, c.char_end,
               c.embedding_json, d.filename, d.title
        FROM chunks c
        JOIN documents d ON d.id = c.document_id
        WHERE c.workspace_id = ?
          AND d.status = 'ready'
          {doc_filter_sql}
    """
    rows = conn.execute(vec_sql, [workspace_id, *doc_filter_params]).fetchall()
    if not rows:
        return []

    chunk_map: dict[str, sqlite3.Row] = {}
    vector_scores: list[tuple[str, float]] = []

    for row in rows:
        cid = str(row["id"])
        chunk_map[cid] = row
        try:
            emb = json.loads(row["embedding_json"])
        except (TypeError, ValueError):
            emb = []
        sim = cosine_similarity(query_vec, emb)
        vector_scores.append((cid, sim))

    vector_scores.sort(key=lambda item: item[1], reverse=True)
    vec_ranks: dict[str, int] = {}
    vec_sim_map: dict[str, float] = {}
    for idx, (cid, sim) in enumerate(vector_scores[:candidate_limit], start=1):
        vec_sim_map[cid] = sim
        if sim > 0.0:
            vec_ranks[cid] = idx

    # 3. Reciprocal Rank Fusion (RRF)
    candidate_ids = set(bm25_ranks.keys()) | set(vec_ranks.keys())
    if not candidate_ids:
        return []

    fused: list[tuple[float, str]] = []
    for cid in candidate_ids:
        score = 0.0
        if cid in bm25_ranks:
            score += 1.0 / (RRF_K + bm25_ranks[cid])
        if cid in vec_ranks:
            score += 1.0 / (RRF_K + vec_ranks[cid])
        # Small boost for strong exact lexical overlap inside the chunk text.
        row = chunk_map[cid]
        chunk_words = set(tokenize_for_embedding(str(row["text"])))
        if query_terms:
            overlap_ratio = len(query_terms & chunk_words) / len(query_terms)
            score += 0.008 * overlap_ratio
        fused.append((score, cid))

    fused.sort(key=lambda item: item[0], reverse=True)

    # Keep top results meaningful and avoid flooding one page with near-duplicate overlapping chunks.
    results: list[RetrievedChunk] = []
    seen_page_counts: dict[tuple[str, int], int] = {}
    for score, cid in fused:
        row = chunk_map[cid]
        doc_id = str(row["document_id"])
        page_num = int(row["page_number"])
        page_key = (doc_id, page_num)
        if seen_page_counts.get(page_key, 0) >= 2:
            continue
        seen_page_counts[page_key] = seen_page_counts.get(page_key, 0) + 1

        chunk_text = str(row["text"])
        quote, rel_offset = best_quote_span(chunk_text, query_terms)
        char_start = int(row["char_start"])
        results.append(
            RetrievedChunk(
                chunk_id=cid,
                document_id=doc_id,
                filename=str(row["filename"]),
                title=str(row["title"]),
                page_number=page_num,
                text=chunk_text,
                quote=quote,
                char_start=char_start,
                char_end=int(row["char_end"]),
                quote_offset=char_start + rel_offset,
                score=round(score, 5),
                bm25_rank=bm25_ranks.get(cid),
                vector_rank=vec_ranks.get(cid),
                vector_score=round(vec_sim_map.get(cid, 0.0), 4),
            )
        )
        if len(results) >= top_k:
            break
    return results
