# CiteShelf

A source-cited document and knowledge workspace with hybrid search, streaming answers, background ingestion, role-based access control (RBAC), and usage metering.

Works **100% locally out of the box** (SQLite FTS5 BM25 + L2-normalized hashing vector search + grounded extractive streaming answers — zero API keys required), and supports optional **OpenAI** or **Anthropic** providers via environment variables.

---

## Key Features

- **Async Ingestion Pipeline** — Uploads return `202 Accepted` immediately after SHA-256 deduplication and magic-header validation (`%PDF-`, extension allowlist, path sanitization) with automatic file cleanup if the DB transaction fails. A durable SQLite-backed background worker processes `extracting → chunking → embedding → indexing → ready` with exponential retry backoff (`next_run_at`), crash recovery on restart, and one-click retry for failed docs.
- **Hybrid Retrieval + Exact Page Citations** — Combines **SQLite FTS5 BM25** lexical ranking and **cosine vector similarity**, merged via **Reciprocal Rank Fusion (RRF, k = 60)** strictly scoped to the active workspace (or a single selected document). Chunks store exact `char_start` / `char_end` offsets inside each page so the viewer highlights the exact matched sentence even across PDF line wraps.
- **Split-Screen Source & PDF Viewer** — Click any inline `[1]` citation badge or source card to jump straight to that document and page with highlighted evidence, switch to the embedded native PDF view for `.pdf` files, or download the original file directly.
- **Streaming Token UI** — Server-Sent Events (`text/event-stream`) stream tokens incrementally without full-thread DOM flicker, with abort/stop support, document-scope selector, thread deletion, citation cards, token accounting, and per-query latency.
- **Multi-Tenant Workspaces & RBAC** — `owner`, `editor`, and `viewer` roles enforced server-side on every route (with last-owner protection), plus owner-only audit logs and member management.
- **Rate Limiting & Cost Metering** — Thread-safe sliding-window rate limits (global API 60 RPM/IP, auth 15 RPM/IP, queries 20 RPM/user with `X-RateLimit-*` and `Retry-After` headers), per-workspace daily token quotas (`HTTP 429` when exceeded), cost estimates, and a 7-day volume chart. Note: the in-memory limiter is designed for single-process deployments; swap in Redis when running multiple API replicas.
- **Responsive Dark & Light UI** — Zero-build ES module frontend served cleanly by FastAPI with persistent dark/light theme preference and mobile drawers.

---

## Architecture

```mermaid
flowchart LR
    UI["Web UI (Vanilla ES Modules)"] -->|REST + SSE| API["FastAPI App + Rate Limiter + RBAC"]
    API -->|Enqueue Job| DB[("SQLite (WAL + FTS5)")]
    Worker["Background Ingestion Worker"] -->|Poll & Retry| DB
    Worker -->|Extract & Chunk| Files[("Local Upload Storage")]
    API -->|Hybrid Search: BM25 + Vector RRF| DB
    API -->|Stream Cited Answer| LLM["Local RAG / OpenAI / Anthropic"]
```

---

## Project Structure

```text
citeshelf/
├── backend/citeshelf/
│   ├── app.py          # FastAPI factory, auth, RBAC, REST & SSE routes
│   ├── config.py       # Typed settings loaded from environment / .env
│   ├── db.py           # SQLite WAL schema, FTS5 table, audit helpers
│   ├── embeddings.py   # Local hashing vector embedder + optional OpenAI
│   ├── llm.py          # Grounded streaming synthesizer (local/OpenAI/Anthropic)
│   ├── metering.py     # Token usage logging, pricing, daily quota checks
│   ├── parsers.py      # PDF/Markdown/text extraction & offset-preserving chunker
│   ├── rate_limit.py   # Thread-safe sliding-window rate limiter
│   ├── rbac.py         # Workspace role rank enforcement
│   ├── retrieval.py    # Hybrid FTS5 BM25 + cosine search with RRF
│   ├── schemas.py      # Pydantic v2 request schemas
│   ├── security.py     # PBKDF2-SHA256 hashing, session tokens, upload checks
│   ├── seed.py         # Optional demo accounts and sample workspace
│   └── worker.py       # Durable background ingestion thread
├── frontend/           # Zero-build responsive SPA (CSS tokens + ES modules)
├── sample_docs/        # Sample Markdown runbooks + generated 3-page PDF
├── scripts/            # Sample PDF generator
├── tests/              # Unit and end-to-end API tests
├── ci/                 # Ready-to-enable GitHub Actions CI workflow
├── Dockerfile
├── docker-compose.yml
└── main.py
```

---

## Quick Start (Local)

```bash
python -m venv .venv

# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate

pip install -r requirements-dev.txt
cp .env.example .env
python scripts/generate_sample_pdf.py
python main.py
```

Open `http://127.0.0.1:8000` in your browser.

### Demo Accounts (Seeded when `CITESHELF_SEED_DEMO=true`)

| Role | Email | Password |
| :--- | :--- | :--- |
| Owner | `demo@citeshelf.dev` | `CiteShelf2026!` |
| Viewer | `viewer@citeshelf.dev` | `Viewer2026!` |

> Set `CITESHELF_SEED_DEMO=false` and `CITESHELF_COOKIE_SECURE=true` for production deployments behind HTTPS.

---

## Optional LLM Providers

By default, CiteShelf runs in offline mode (`CITESHELF_LLM_PROVIDER=local`). To enable external providers, update `.env`:

```env
# OpenAI
CITESHELF_LLM_PROVIDER=openai
CITESHELF_EMBEDDING_PROVIDER=openai
OPENAI_API_KEY=sk-...

# Or Anthropic (chat synthesis with local or OpenAI embeddings)
CITESHELF_LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-...
```

---

## Run with Docker

```bash
docker compose up --build
```

The service listens on `http://localhost:8000` with persistent storage in the `citeshelf_data` volume and a built-in `/api/health` healthcheck.

---

## Testing

```bash
pytest -v
```

Tests cover password hashing, path traversal & PDF magic-header checks, exact chunk offsets, workspace tenant isolation, RBAC enforcement, async background ingestion, duplicate SHA-256 rejection, SSE citation streaming, usage metering, and audit logging.

To enable automated CI on GitHub, copy `ci/github-actions-ci.yml` to `.github/workflows/ci.yml` and push with a token that has the `workflow` scope.

---

## Security Notes

- Passwords hashed with `PBKDF2-HMAC-SHA256` (210,000 iterations, random 16-byte salt, constant-time comparison).
- Session cookies are `HttpOnly`, `SameSite=Lax`, and only the SHA-256 hash of each opaque token is persisted in SQLite.
- Upload paths are resolved strictly inside `CITESHELF_UPLOAD_DIR` after filename sanitization.
- Security response headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`, `Referrer-Policy`) are enabled globally.
- Every database query scopes document, chunk, conversation, and usage reads to the verified `workspace_id`.

---

## License

MIT — see [LICENSE](LICENSE).
