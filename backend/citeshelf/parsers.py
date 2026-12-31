"""Page-aware document parsing and offset-preserving chunking."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PdfReadError

_WS_NORMALIZE_RE = re.compile(r"[ \t\r]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True, slots=True)
class ExtractedPage:
    page_number: int
    text: str


@dataclass(frozen=True, slots=True)
class TextChunk:
    page_number: int
    chunk_index: int
    text: str
    char_start: int
    char_end: int
    token_count: int


def estimate_tokens(text: str) -> int:
    """Fast deterministic token approximation (~4 chars/token)."""
    stripped = text.strip()
    if not stripped:
        return 0
    return max(1, (len(stripped) + 3) // 4)


def clean_page_text(raw: str) -> str:
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = _WS_NORMALIZE_RE.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = _MULTI_NEWLINE_RE.sub("\n\n", text)
    return text.strip()


def extract_pages(file_path: Path, extension: str, max_pages: int = 250) -> list[ExtractedPage]:
    ext = extension.lower()
    if ext == ".pdf":
        return _extract_pdf_pages(file_path, max_pages=max_pages)
    if ext in {".md", ".markdown", ".txt"}:
        return _extract_text_pages(file_path, max_pages=max_pages)
    raise ValueError(f"Unsupported extension for extraction: {ext}")


def _extract_pdf_pages(file_path: Path, max_pages: int) -> list[ExtractedPage]:
    try:
        reader = PdfReader(str(file_path))
    except (PdfReadError, OSError, ValueError) as exc:
        raise ValueError(f"Unable to open PDF: {exc}") from exc

    if reader.is_encrypted:
        raise ValueError("Encrypted PDFs are not supported. Remove the password and upload again.")

    total = len(reader.pages)
    if total == 0:
        raise ValueError("PDF contains zero pages.")
    if total > max_pages:
        raise ValueError(f"PDF has {total} pages, exceeding the limit of {max_pages}.")

    pages: list[ExtractedPage] = []
    for idx, page in enumerate(reader.pages, start=1):
        try:
            raw = page.extract_text() or ""
        except Exception:
            raw = ""
        text = clean_page_text(raw)
        if text:
            pages.append(ExtractedPage(page_number=idx, text=text))

    if not pages:
        raise ValueError("No extractable text found in PDF. Scanned image-only PDFs require OCR.")
    return pages


def _extract_text_pages(file_path: Path, max_pages: int, page_char_budget: int = 2200) -> list[ExtractedPage]:
    try:
        raw = file_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raw = file_path.read_text(encoding="latin-1", errors="replace")

    if not raw.strip():
        raise ValueError("Document contains no readable text.")

    # Respect explicit form-feed or markdown page separators when present.
    if "\f" in raw:
        segments = raw.split("\f")
    elif "\n---page---\n" in raw:
        segments = raw.split("\n---page---\n")
    else:
        segments = _paginate_by_paragraphs(raw, page_char_budget)

    pages: list[ExtractedPage] = []
    for segment in segments:
        text = clean_page_text(segment)
        if text:
            pages.append(ExtractedPage(page_number=len(pages) + 1, text=text))
        if len(pages) > max_pages:
            raise ValueError(f"Document exceeds maximum page limit of {max_pages}.")

    if not pages:
        raise ValueError("Document contains no readable text after normalization.")
    return pages


def _paginate_by_paragraphs(raw: str, budget: int) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", raw.replace("\r\n", "\n")) if p.strip()]
    pages: list[str] = []
    current: list[str] = []
    current_len = 0

    for para in paragraphs:
        # Force a page break before top-level markdown sections if we already have solid content.
        if para.startswith("# ") and current_len >= 400:
            pages.append("\n\n".join(current))
            current = [para]
            current_len = len(para)
            continue

        if current and current_len + len(para) + 2 > budget:
            pages.append("\n\n".join(current))
            current = [para]
            current_len = len(para)
        else:
            current.append(para)
            current_len += len(para) + (2 if len(current) > 1 else 0)

    if current:
        pages.append("\n\n".join(current))
    return pages


def chunk_pages(
    pages: list[ExtractedPage],
    chunk_size: int = 900,
    chunk_overlap: int = 160,
) -> list[TextChunk]:
    """Split pages into overlapping chunks while preserving exact char_start/char_end offsets."""
    chunks: list[TextChunk] = []
    next_index = 0

    for page in pages:
        text = page.text
        length = len(text)
        if length == 0:
            continue

        start = 0
        while start < length:
            target_end = min(start + chunk_size, length)
            end = target_end

            if target_end < length:
                window = text[start:target_end]
                # Prefer paragraph, sentence, or word boundaries so chunks stay coherent.
                para_break = window.rfind("\n\n")
                line_break = window.rfind("\n")
                sentence_break = max(window.rfind(". "), window.rfind("? "), window.rfind("! "))
                word_break = window.rfind(" ")

                min_accept = int(chunk_size * 0.45)
                if para_break >= min_accept:
                    end = start + para_break
                elif sentence_break >= min_accept:
                    end = start + sentence_break + 1
                elif line_break >= min_accept:
                    end = start + line_break
                elif word_break >= min_accept:
                    end = start + word_break

            # Trim leading/trailing whitespace while keeping exact offsets.
            trimmed_start = start
            trimmed_end = end
            while trimmed_start < trimmed_end and text[trimmed_start].isspace():
                trimmed_start += 1
            while trimmed_end > trimmed_start and text[trimmed_end - 1].isspace():
                trimmed_end -= 1

            snippet = text[trimmed_start:trimmed_end]
            if snippet:
                chunks.append(
                    TextChunk(
                        page_number=page.page_number,
                        chunk_index=next_index,
                        text=snippet,
                        char_start=trimmed_start,
                        char_end=trimmed_end,
                        token_count=estimate_tokens(snippet),
                    )
                )
                next_index += 1

            if end >= length:
                break

            next_start = max(start + 1, end - chunk_overlap)
            # Snap overlap start forward to a clean word boundary if possible.
            space_after = text.find(" ", next_start, end)
            if space_after != -1 and space_after + 1 < end:
                next_start = space_after + 1
            start = next_start

    return chunks


def best_quote_span(chunk_text: str, query_terms: set[str], max_chars: int = 240) -> tuple[str, int]:
    """Select the highest-overlap sentence inside a chunk and return (quote, relative_offset)."""
    if not chunk_text:
        return "", 0

    candidates: list[tuple[int, int, str, int]] = []
    pos = 0
    for part in _SENTENCE_END_RE.split(chunk_text):
        stripped = part.strip()
        if not stripped:
            continue
        rel = chunk_text.find(stripped, pos)
        if rel == -1:
            rel = pos
        pos = rel + len(stripped)
        words = set(re.findall(r"[a-z0-9]{2,}", stripped.lower()))
        overlap = len(words & query_terms)
        candidates.append((overlap, -abs(len(stripped) - 140), stripped, rel))

    if not candidates:
        return chunk_text[:max_chars].strip(), 0

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, chosen, rel_offset = candidates[0]
    if len(chosen) > max_chars:
        # Trim on a word boundary so quotes don't cut mid-word.
        cut = chosen.rfind(" ", 0, max_chars - 3)
        chosen = (chosen[:cut] if cut > 40 else chosen[: max_chars - 3]).rstrip() + "..."
    return chosen, rel_offset
