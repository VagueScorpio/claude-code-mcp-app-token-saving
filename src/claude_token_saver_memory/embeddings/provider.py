"""Lazy-loaded offline ONNX embeddings via fastembed with graceful fallback."""

from __future__ import annotations

import logging
import struct
import threading
from typing import Protocol

import numpy as np

from claude_token_saver_memory.config import DEFAULT_EMBED_MODEL, EMBEDDING_DIM

logger = logging.getLogger(__name__)


class EmbeddingProvider(Protocol):
    """Protocol for embedding providers (real ONNX or deterministic test fakes)."""

    @property
    def model_name(self) -> str: ...

    @property
    def dim(self) -> int: ...

    @property
    def is_available(self) -> bool: ...

    def embed(self, text: str) -> np.ndarray | None: ...


def pack_vector(vec: np.ndarray) -> bytes:
    """Serialize a 1D float32 numpy array into little-endian bytes for SQLite/sqlite-vec."""
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    return struct.pack(f"<{arr.size}f", *arr.tolist())


def unpack_vector(blob: bytes) -> np.ndarray:
    """Deserialize little-endian float32 bytes back into a 1D numpy array."""
    count = len(blob) // 4
    if count == 0:
        return np.zeros(0, dtype=np.float32)
    return np.asarray(struct.unpack(f"<{count}f", blob), dtype=np.float32)


def normalize_vector(vec: np.ndarray) -> np.ndarray:
    """L2-normalize a float32 vector."""
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if norm > 0.0:
        return arr / norm
    return arr


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Compute cosine similarity between two 1D float32 vectors."""
    if a.size == 0 or b.size == 0 or a.size != b.size:
        return 0.0
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom == 0.0:
        return 0.0
    return float(np.dot(a, b) / denom)


class NullEmbeddingProvider:
    """No-op provider used when embeddings are explicitly disabled."""

    def __init__(self, model_name: str = "disabled", dim: int = EMBEDDING_DIM) -> None:
        self._model_name = model_name
        self._dim = dim

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def is_available(self) -> bool:
        return False

    def embed(self, text: str) -> np.ndarray | None:
        return None


class FastEmbedProvider:
    """Lazy-loading offline ONNX embedding provider using fastembed.

    Keeps MCP server cold start fast by loading the ONNX session only on first
    embedding request, and degrades gracefully to FTS5-only if the model cannot
    be loaded (e.g., offline environment before first model download).
    """

    def __init__(
        self,
        model_name: str = DEFAULT_EMBED_MODEL,
        dim: int = EMBEDDING_DIM,
        enabled: bool = True,
    ) -> None:
        self._model_name = model_name
        self._dim = dim
        self._enabled = enabled
        self._model: object | None = None
        self._failed = False
        self._last_error: str | None = None
        self._lock = threading.Lock()

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def is_available(self) -> bool:
        return self._enabled and not self._failed

    def _ensure_loaded(self) -> object | None:
        if not self._enabled or self._failed:
            return None
        if self._model is not None:
            return self._model

        with self._lock:
            if self._model is not None:
                return self._model
            if self._failed:
                return None
            try:
                from fastembed import TextEmbedding

                self._model = TextEmbedding(model_name=self._model_name)
                return self._model
            except Exception as exc:  # pragma: no cover - depends on offline/env state
                self._failed = True
                self._last_error = str(exc)
                logger.warning(
                    "FastEmbed unavailable (%s); falling back to FTS5-only retrieval.",
                    exc,
                )
                return None

    def warmup(self) -> bool:
        """Explicitly load the model (used by `doctor --warmup`)."""
        return self._ensure_loaded() is not None

    def embed(self, text: str) -> np.ndarray | None:
        if not text or not text.strip():
            return None
        model = self._ensure_loaded()
        if model is None:
            return None
        try:
            vectors = list(model.embed([text]))  # type: ignore[attr-defined]
            if not vectors:
                return None
            arr = normalize_vector(np.asarray(vectors[0], dtype=np.float32))
            self._dim = int(arr.size)
            return arr
        except Exception as exc:  # pragma: no cover
            self._last_error = str(exc)
            logger.warning("Embedding inference failed (%s); skipping vector step.", exc)
            return None
