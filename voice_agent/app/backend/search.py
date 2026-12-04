"""Versioned policy knowledge-base search with vector-space safety and deterministic BM25 fallback."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import numpy as np

logger = logging.getLogger(__name__)

LEGACY_EMBEDDING_MODEL = "text-embedding-ada-002"
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def compute_content_sha256(items: list[dict[str, Any]]) -> str:
    hasher = hashlib.sha256()
    for item in items:
        hasher.update(str(item.get("id", "")).encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(str(item.get("policy_name", "")).encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(str(item.get("policy_text", "")).encode("utf-8"))
        hasher.update(b"\n")
    return hasher.hexdigest()


@dataclass(frozen=True)
class IndexGeneration:
    embedding_model: str
    dimensions: int
    content_sha256: str


class PolicySearchClient:
    """Searches policy JSON knowledge bases while strictly guarding embedding-model generation equality."""

    def __init__(
        self,
        policy_path: Path,
        *,
        expected_embedding_model: str = "text-embedding-3-small",
        embed_fn: Optional[Callable[[list[str]], Awaitable[list[list[float]]]]] = None,
        allow_runtime_reembed: bool = False,
        entity_field: str = "airline",
    ) -> None:
        self.policy_path = Path(policy_path)
        self.expected_embedding_model = expected_embedding_model
        self._embed_fn = embed_fn
        self._allow_runtime_reembed = allow_runtime_reembed
        self._entity_field = entity_field
        self._reembed_lock = asyncio.Lock()

        self.items: list[dict[str, Any]] = []
        self.generation: Optional[IndexGeneration] = None
        self._matrix: Optional[np.ndarray] = None
        self._doc_tokens: list[list[str]] = []
        self._doc_freqs: dict[str, int] = {}
        self._avg_doc_len: float = 1.0
        self.last_search_mode: str = "uninitialized"

        self._load_index()

    def _load_index(self) -> None:
        if not self.policy_path.exists():
            return
        with open(self.policy_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)

        if isinstance(raw, dict) and "items" in raw:
            self.items = list(raw.get("items") or [])
            gen_meta = raw.get("generation") or {}
            model = str(gen_meta.get("embedding_model") or LEGACY_EMBEDDING_MODEL)
            dims = int(gen_meta.get("dimensions") or self._infer_dims(self.items))
            sha = str(gen_meta.get("content_sha256") or compute_content_sha256(self.items))
            self.generation = IndexGeneration(embedding_model=model, dimensions=dims, content_sha256=sha)
        elif isinstance(raw, list):
            self.items = raw
            dims = self._infer_dims(self.items)
            self.generation = IndexGeneration(
                embedding_model=LEGACY_EMBEDDING_MODEL,
                dimensions=dims,
                content_sha256=compute_content_sha256(self.items),
            )
        else:
            raise ValueError(f"Unsupported policy JSON format in {self.policy_path}")

        self._build_bm25_index()
        self._build_vector_matrix()

    @staticmethod
    def _infer_dims(items: list[dict[str, Any]]) -> int:
        for item in items:
            vec = item.get("policy_text_embedding")
            if isinstance(vec, list) and vec:
                return len(vec)
        return 0

    def _build_vector_matrix(self) -> None:
        vectors: list[list[float]] = []
        expected_dim = self.generation.dimensions if self.generation else 0
        for item in self.items:
            vec = item.get("policy_text_embedding")
            if not isinstance(vec, list) or len(vec) != expected_dim or expected_dim == 0:
                self._matrix = None
                return
            vectors.append(vec)
        if not vectors:
            self._matrix = None
            return
        arr = np.asarray(vectors, dtype=np.float32)
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        self._matrix = arr / norms

    def _build_bm25_index(self) -> None:
        self._doc_tokens = []
        self._doc_freqs = {}
        total_len = 0
        for item in self.items:
            text = f"{item.get(self._entity_field, '')} {item.get('policy_name', '')} {item.get('policy_text', '')}"
            tokens = _tokenize(text)
            self._doc_tokens.append(tokens)
            total_len += len(tokens)
            for unique_tok in set(tokens):
                self._doc_freqs[unique_tok] = self._doc_freqs.get(unique_tok, 0) + 1
        self._avg_doc_len = (total_len / len(self.items)) if self.items else 1.0

    def _generation_matches(self) -> bool:
        if self.generation is None or self._matrix is None:
            return False
        current_sha = compute_content_sha256(self.items)
        return (
            self.generation.embedding_model == self.expected_embedding_model
            and self.generation.content_sha256 == current_sha
            and self.generation.dimensions == int(self._matrix.shape[1])
        )

    async def _ensure_reembedded_single_flight(self) -> bool:
        if self._generation_matches():
            return True
        if not self._allow_runtime_reembed or self._embed_fn is None or not self.items:
            return False

        async with self._reembed_lock:
            if self._generation_matches():
                return True
            texts = [str(item.get("policy_text", "")).replace("\n", " ") for item in self.items]
            logger.info(
                "Re-embedding %d policy chunks for generation model=%s (single-flight)",
                len(texts),
                self.expected_embedding_model,
            )
            vectors: list[list[float]] = []
            batch_size = 32
            for start in range(0, len(texts), batch_size):
                batch_vecs = await self._embed_fn(texts[start : start + batch_size])
                vectors.extend(batch_vecs)

            if len(vectors) != len(self.items) or not vectors or not vectors[0]:
                return False

            dims = len(vectors[0])
            for item, vec in zip(self.items, vectors):
                item["policy_text_embedding"] = vec
            self.generation = IndexGeneration(
                embedding_model=self.expected_embedding_model,
                dimensions=dims,
                content_sha256=compute_content_sha256(self.items),
            )
            self._build_vector_matrix()
            return self._generation_matches()

    def _format_citation(self, item: dict[str, Any]) -> dict[str, str]:
        entity = item.get(self._entity_field) or item.get("airline") or item.get("hotel") or "Policy"
        policy_name = item.get("policy_name") or "General Policy"
        return {
            "chunk_id": str(item.get("id", "")),
            "title": f"{entity} - {policy_name}",
            "chunk": str(item.get("policy_text", "")),
        }

    def _bm25_search(self, query: str, topk: int = 3) -> list[dict[str, str]]:
        self.last_search_mode = "bm25"
        if not self.items:
            return []
        q_tokens = _tokenize(query)
        n_docs = len(self.items)
        k1 = 1.5
        b = 0.75

        scored: list[tuple[float, int]] = []
        for idx, doc_tokens in enumerate(self._doc_tokens):
            if not doc_tokens:
                scored.append((0.0, idx))
                continue
            tf_counts: dict[str, int] = {}
            for tok in doc_tokens:
                tf_counts[tok] = tf_counts.get(tok, 0) + 1
            dl = len(doc_tokens)
            score = 0.0
            for q_tok in q_tokens:
                tf = tf_counts.get(q_tok, 0)
                if tf == 0:
                    continue
                df = self._doc_freqs.get(q_tok, 0)
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                denom = tf + k1 * (1.0 - b + b * (dl / max(1.0, self._avg_doc_len)))
                score += idf * ((tf * (k1 + 1.0)) / denom)
            scored.append((score, idx))

        scored.sort(key=lambda pair: (pair[0], -pair[1]), reverse=True)
        return [self._format_citation(self.items[idx]) for _, idx in scored[:topk]]

    async def search(self, query: str, topk: int = 3) -> list[dict[str, str]]:
        """Run vector similarity ONLY when index generation matches expected model; else BM25."""
        if not self.items:
            self.last_search_mode = "empty"
            return []

        if self._embed_fn is not None:
            can_vector = await self._ensure_reembedded_single_flight()
            if can_vector and self._matrix is not None:
                try:
                    q_vecs = await self._embed_fn([query.replace("\n", " ")])
                    if q_vecs and len(q_vecs[0]) == int(self._matrix.shape[1]):
                        q_arr = np.asarray(q_vecs[0], dtype=np.float32)
                        q_norm = float(np.linalg.norm(q_arr))
                        if q_norm > 0:
                            q_arr = q_arr / q_norm
                            sims = self._matrix @ q_arr
                            top_indices = np.argsort(-sims)[:topk]
                            self.last_search_mode = "vector"
                            return [self._format_citation(self.items[int(i)]) for i in top_indices]
                    else:
                        logger.warning(
                            "Query embedding dimension mismatch; refusing cross-space cosine and using BM25."
                        )
                except Exception as exc:
                    logger.warning("Embedding lookup failed (%s); falling back to BM25.", type(exc).__name__)
        return self._bm25_search(query, topk=topk)
