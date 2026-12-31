"""Pluggable streaming answer synthesis with strict inline citation grounding."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator

import httpx

from .config import Settings
from .embeddings import tokenize_for_embedding
from .parsers import estimate_tokens
from .retrieval import RetrievedChunk

SYSTEM_PROMPT = (
    "You are CiteShelf, a precise technical research assistant. "
    "Answer the user's question ONLY using the numbered source excerpts provided. "
    "Cite every factual claim inline using square brackets like [1] or [2]. "
    "If the excerpts do not contain enough evidence to answer the question, state that clearly "
    "instead of guessing or inventing details."
)


def format_context(chunks: list[RetrievedChunk]) -> str:
    blocks = []
    for idx, chunk in enumerate(chunks, start=1):
        blocks.append(
            f"[{idx}] Document: {chunk.title} ({chunk.filename}), Page {chunk.page_number}\n"
            f"{chunk.text}"
        )
    return "\n\n".join(blocks)


def _split_sentences(text: str) -> list[str]:
    normalized = re.sub(r"\s+", " ", text.replace("#", "")).strip()
    parts = re.split(r"(?<=[.!?])\s+", normalized)
    return [p.strip() for p in parts if len(p.strip()) >= 20]


def build_local_answer(question: str, chunks: list[RetrievedChunk]) -> str:
    """Compose a grounded, concise, source-cited answer directly from retrieved excerpts."""
    if not chunks:
        return (
            "I couldn't find relevant passages in this workspace to answer that question. "
            "Try uploading related documents or rephrasing with more specific keywords."
        )

    query_terms = set(tokenize_for_embedding(question))
    if not query_terms:
        query_terms = set(re.findall(r"[a-z0-9]{2,}", question.lower()))

    scored_sentences: list[tuple[float, int, str, int, RetrievedChunk]] = []
    seen_normalized: set[str] = set()

    for idx, chunk in enumerate(chunks, start=1):
        for sent in _split_sentences(chunk.text):
            norm_key = re.sub(r"\W+", "", sent.lower())[:90]
            if norm_key in seen_normalized:
                continue
            words = set(tokenize_for_embedding(sent))
            overlap = len(words & query_terms)
            if query_terms and overlap == 0:
                continue
            seen_normalized.add(norm_key)
            coverage = overlap / max(1, len(query_terms))
            score = (coverage * 2.5) + (chunk.score * 14.0) - (0.06 * (idx - 1))
            scored_sentences.append((score, idx, sent, overlap, chunk))

    if not scored_sentences:
        top = chunks[0]
        return (
            f"No exact keyword match was found in the indexed documents. "
            f"The closest excerpt is in **{top.title}** (page {top.page_number}): \"{top.quote}\" [1]"
        )

    scored_sentences.sort(key=lambda item: item[0], reverse=True)
    # Keep only sentences with meaningful relevance relative to the best hit to avoid off-topic padding.
    best_score = scored_sentences[0][0]
    selected = [
        item for item in scored_sentences[:4]
        if item[0] >= best_score * 0.52
    ] or [scored_sentences[0]]

    # Sort selected bullets cleanly by source order for easy reading.
    selected.sort(key=lambda item: item[1])

    lead = "Based on the indexed documents in this workspace, here is what the sources state:"

    lines = [lead, ""]
    for _, idx, sent, _, _ in selected:
        cleaned = sent.rstrip()
        if not cleaned.endswith((".", "!", "?")):
            cleaned += "."
        lines.append(f"- {cleaned} [{idx}]")

    cited_indices = sorted({idx for _, idx, _, _, _ in selected})
    source_list = ", ".join(
        f"[{i}] {chunks[i - 1].title} (p. {chunks[i - 1].page_number})" for i in cited_indices
    )
    lines.append("")
    lines.append(f"Sources referenced: {source_list}")
    return "\n".join(lines)


class AnswerStreamer:
    """Streams grounded answers from local extractive RAG, OpenAI, or Anthropic."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def model_name(self) -> str:
        s = self._settings
        if s.llm_provider == "openai" and s.openai_api_key:
            return s.openai_chat_model
        if s.llm_provider == "anthropic" and s.anthropic_api_key:
            return s.anthropic_model
        return "local-extractive"

    async def stream(
        self,
        question: str,
        chunks: list[RetrievedChunk],
    ) -> AsyncIterator[tuple[str, int | None, int | None]]:
        """Yield (delta_text, prompt_tokens_or_none, completion_tokens_or_none)."""
        s = self._settings
        context = format_context(chunks)
        prompt_tokens = estimate_tokens(SYSTEM_PROMPT + question + context)

        if s.llm_provider == "openai" and s.openai_api_key:
            async for item in self._stream_openai(question, context, prompt_tokens):
                yield item
            return

        if s.llm_provider == "anthropic" and s.anthropic_api_key:
            async for item in self._stream_anthropic(question, context, prompt_tokens):
                yield item
            return

        # Default offline streaming engine.
        answer = build_local_answer(question, chunks)
        tokens = re.findall(r"\S+|\s+", answer)
        for i in range(0, len(tokens), 2):
            piece = "".join(tokens[i : i + 2])
            yield piece, None, None
            await asyncio.sleep(0.014)
        yield "", prompt_tokens, estimate_tokens(answer)

    async def _stream_openai(
        self,
        question: str,
        context: str,
        fallback_prompt_tokens: int,
    ) -> AsyncIterator[tuple[str, int | None, int | None]]:
        s = self._settings
        url = f"{s.openai_base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {s.openai_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": s.openai_chat_model,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": f"Sources:\n{context}\n\nQuestion: {question}",
                },
            ],
        }
        collected: list[str] = []
        prompt_tok = fallback_prompt_tokens
        comp_tok: int | None = None

        async with httpx.AsyncClient(timeout=60.0) as client:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        break
                    data = json.loads(data_str)
                    if data.get("usage"):
                        prompt_tok = int(data["usage"].get("prompt_tokens", prompt_tok))
                        comp_tok = int(data["usage"].get("completion_tokens", 0))
                    choices = data.get("choices") or []
                    if choices:
                        delta = (choices[0].get("delta") or {}).get("content")
                        if delta:
                            collected.append(delta)
                            yield delta, None, None

        yield "", prompt_tok, comp_tok if comp_tok is not None else estimate_tokens("".join(collected))

    async def _stream_anthropic(
        self,
        question: str,
        context: str,
        fallback_prompt_tokens: int,
    ) -> AsyncIterator[tuple[str, int | None, int | None]]:
        s = self._settings
        url = "https://api.anthropic.com/v1/messages"
        headers = {
            "x-api-key": s.anthropic_api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": s.anthropic_model,
            "max_tokens": 1024,
            "temperature": 0.1,
            "system": SYSTEM_PROMPT,
            "stream": True,
            "messages": [
                {
                    "role": "user",
                    "content": f"Sources:\n{context}\n\nQuestion: {question}",
                }
            ],
        }
        collected: list[str] = []
        prompt_tok = fallback_prompt_tokens
        comp_tok = 0

        async with httpx.AsyncClient(timeout=60.0) as client:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = json.loads(line[6:].strip())
                    event_type = data.get("type")
                    if event_type == "message_start":
                        usage = (data.get("message") or {}).get("usage") or {}
                        prompt_tok = int(usage.get("input_tokens", prompt_tok))
                    elif event_type == "content_block_delta":
                        text = (data.get("delta") or {}).get("text")
                        if text:
                            collected.append(text)
                            yield text, None, None
                    elif event_type == "message_delta":
                        usage = data.get("usage") or {}
                        comp_tok = int(usage.get("output_tokens", comp_tok))

        yield "", prompt_tok, comp_tok or estimate_tokens("".join(collected))
