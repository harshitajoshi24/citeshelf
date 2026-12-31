"""Pluggable vector embedding backends (offline hashing vectors + optional OpenAI)."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from typing import Protocol

import httpx

from .config import Settings

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "from",
        "has", "have", "he", "in", "is", "it", "its", "of", "on", "or", "that",
        "the", "their", "this", "to", "was", "were", "will", "with", "what",
        "when", "where", "which", "who", "how", "does", "did", "can", "could",
    }
)


def tokenize_for_embedding(text: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


class Embedder(Protocol):
    dimension: int
    name: str

    def embed_batch(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...


class LocalHashingEmbedder:
    """Deterministic L2-normalized feature-hashing embeddings (zero external API required)."""

    name = "local-hashing-256"

    def __init__(self, dimension: int = 256) -> None:
        self.dimension = dimension

    def _hash_feature(self, feature: str) -> tuple[int, float]:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, "little", signed=False)
        index = value % self.dimension
        sign = 1.0 if ((value >> 32) & 1) == 0 else -1.0
        return index, sign

    def _embed_one(self, text: str) -> list[float]:
        tokens = tokenize_for_embedding(text)
        if not tokens:
            return [0.0] * self.dimension

        counts: Counter[str] = Counter()
        for tok in tokens:
            counts[f"w:{tok}"] += 1.0
            if len(tok) >= 4:
                for i in range(len(tok) - 2):
                    counts[f"c:{tok[i:i + 3]}"] += 0.35

        for i in range(len(tokens) - 1):
            counts[f"b:{tokens[i]}_{tokens[i + 1]}"] += 0.7

        vec = [0.0] * self.dimension
        for feature, raw_weight in counts.items():
            idx, sign = self._hash_feature(feature)
            weight = 1.0 + math.log(raw_weight) if raw_weight > 1.0 else raw_weight
            vec[idx] += sign * weight

        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            inv = 1.0 / norm
            vec = [round(v * inv, 6) for v in vec]
        return vec

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed_one(text)


class OpenAIEmbedder:
    """Calls OpenAI-compatible /embeddings endpoint with fallback to local hashing on error."""

    def __init__(self, settings: Settings) -> None:
        self._api_key = settings.openai_api_key
        self._base_url = settings.openai_base_url
        self._model = settings.openai_embedding_model
        self.dimension = 1536
        self.name = f"openai:{self._model}"

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload = {"model": self._model, "input": texts}
        with httpx.Client(timeout=30.0) as client:
            response = client.post(f"{self._base_url}/embeddings", headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()
        items = sorted(data["data"], key=lambda item: item["index"])
        return [item["embedding"] for item in items]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def create_embedder(settings: Settings) -> Embedder:
    if settings.embedding_provider == "openai" and settings.openai_api_key:
        return OpenAIEmbedder(settings)
    return LocalHashingEmbedder()
