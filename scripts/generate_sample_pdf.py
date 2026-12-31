"""Generate a realistic 3-page sample PDF inside sample_docs/ using reportlab."""

from pathlib import Path

from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer

OUT_PATH = Path(__file__).resolve().parents[1] / "sample_docs" / "q4-architecture-review.pdf"

PAGES = [
    (
        "Q4 2026 Architecture Review: CiteShelf Retrieval Platform",
        [
            "Executive Summary: Over Q4 2026, the knowledge platform migrated from single-pass keyword lookup "
            "to a hybrid retrieval pipeline pairing SQLite FTS5 BM25 ranking with L2-normalized vector similarity "
            "merged via Reciprocal Rank Fusion (RRF, k = 60). Median retrieval latency dropped from 142 ms to 38 ms "
            "across workspaces containing up to 2,500 indexed pages.",
            "Design Principles: Every answer generated for users must remain strictly grounded in retrieved document "
            "excerpts with exact page numbers. When confidence or keyword overlap falls below the evidence threshold, "
            "the assistant abstains explicitly rather than inventing citations.",
            "Multi-Tenant Guarantee: Every query, vector scan, and FTS5 lookup enforces workspace_id scoping inside "
            "the SQL WHERE clause. Cross-workspace leakage tests execute automatically on every pull request.",
        ],
    ),
    (
        "Page 2: Background Ingestion Pipeline & Failure Recovery",
        [
            "Asynchronous Processing: File uploads return HTTP 202 Accepted immediately after SHA-256 deduplication "
            "and magic-header validation. A durable ingestion_jobs table tracks five explicit stages: queued, "
            "extracting, chunking, embedding, indexing, and completed.",
            "Chunking Strategy: Pages are split into overlapping 900-character segments with 160-character overlap. "
            "Each chunk records exact char_start and char_end offsets within its parent page so the split-screen "
            "viewer highlights the matching sentence reliably without fuzzy text corruption.",
            "Crash Recovery: On server startup, any job left in the running state after an unclean shutdown is "
            "atomically returned to queued status. Permanent errors such as encrypted PDFs or image-only scans "
            "stop retrying immediately and surface an actionable message in the Documents tab.",
        ],
    ),
    (
        "Page 3: Cost Controls, Observability & 2027 Roadmap",
        [
            "Usage Metering & Quotas: Both ingestion and query operations write structured events into usage_events "
            "recording prompt tokens, completion tokens, estimated USD cost, model identifier, and request latency. "
            "Daily workspace token quotas default to 250,000 tokens and reject over-budget queries with HTTP 429.",
            "Rate Limiting: API routes enforce 60 requests per minute per IP address, while streaming query routes "
            "apply a stricter 20 requests per minute per authenticated user. Standard X-RateLimit-* and Retry-After "
            "headers are returned on every response.",
            "2027 Roadmap: Planned upgrades include optional PostgreSQL + pgvector backend support, OCR workers "
            "for scanned PDFs, SSO/OIDC enterprise login, and automated retrieval evaluation benchmarks (MRR and "
            "citation precision) integrated into continuous integration.",
        ],
    ),
]


def build_pdf() -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "DocTitle",
        parent=styles["Heading1"],
        fontSize=16,
        spaceAfter=14,
    )
    body_style = ParagraphStyle(
        "DocBody",
        parent=styles["Normal"],
        fontSize=11,
        leading=17,
        spaceAfter=12,
    )

    doc = SimpleDocTemplate(
        str(OUT_PATH),
        pagesize=LETTER,
        leftMargin=0.9 * inch,
        rightMargin=0.9 * inch,
        topMargin=0.9 * inch,
        bottomMargin=0.9 * inch,
        title="Q4 2026 Architecture Review",
        author="Platform Engineering",
    )

    story = []
    for idx, (heading, paragraphs) in enumerate(PAGES):
        if idx > 0:
            story.append(PageBreak())
        story.append(Paragraph(heading, title_style))
        story.append(Spacer(1, 8))
        for text in paragraphs:
            story.append(Paragraph(text, body_style))

    doc.build(story)
    print(f"Generated {OUT_PATH} ({OUT_PATH.stat().st_size} bytes)")


if __name__ == "__main__":
    build_pdf()
