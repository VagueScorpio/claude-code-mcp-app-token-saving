"""Lazy-loaded offline ONNX embeddings via fastembed with graceful fallback."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from claude_token_saver_memory.config import DEFAULT_EMBED_MODEL, EMBEDDING_DIM

if TYPE_CHECKING:  # numpy is imported inside the functions so hooks start fast
    import numpy as np

logger = logging.getLogger(__name__)

# After a failed model load (for example offline before the first download), wait this long
# before trying again, so one bad moment doesn't turn semantic search off for the whole session.
MODEL_RETRY_AFTER_SECONDS = 600.0


class EmbeddingProvider(Protocol):
    """Protocol for embedding providers (real ONNX or deterministic test fakes)."""

    @property
    def model_name(self) -> str: ...

    @property
    def dim(self) -> int: ...

    def embed(self, text: str) -> np.ndarray | None: ...


def pack_vector(vec: np.ndarray) -> bytes:
    """Serialize a 1D float32 numpy array into little-endian bytes for SQLite/sqlite-vec."""
    import numpy as np

    return np.asarray(vec, dtype="<f4").reshape(-1).tobytes()


def unpack_vector(blob: bytes) -> np.ndarray:
    """Deserialize little-endian float32 bytes back into a 1D numpy array."""
    import numpy as np

    usable = (len(blob) // 4) * 4
    return np.frombuffer(blob[:usable], dtype="<f4").astype(np.float32, copy=True)


def normalize_vector(vec: np.ndarray) -> np.ndarray:
    """L2-normalize a float32 vector."""
    import numpy as np

    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    return arr / norm if norm > 0.0 else arr


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Compute cosine similarity between two 1D float32 vectors."""
    import numpy as np

    if a.size == 0 or a.size != b.size:
        return 0.0
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom > 0.0 else 0.0


@dataclass
class NullEmbeddingProvider:
    """No-op provider used when embeddings are explicitly disabled."""

    model_name: str = "disabled"
    dim: int = 0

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
        dim: int | None = None,
        enabled: bool = True,
        cache_dir: Path | None = None,
    ) -> None:
        self._model_name = model_name
        self._dim = dim if dim is not None else (EMBEDDING_DIM if model_name == DEFAULT_EMBED_MODEL else 0)
        self._enabled = enabled
        # fastembed's own default is the temp folder, which cleanup tools empty.
        self._cache_dir = None if os.environ.get("FASTEMBED_CACHE_PATH") else cache_dir
        self._model: object | None = None
        self._failed_at: float | None = None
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

    def _in_failure_backoff(self) -> bool:
        return (
            self._failed_at is not None
            and time.monotonic() - self._failed_at < MODEL_RETRY_AFTER_SECONDS
        )

    def _ensure_loaded(self) -> object | None:
        if not self._enabled or self._in_failure_backoff():
            return None
        if self._model is not None:
            return self._model

        with self._lock:
            if self._model is not None or self._in_failure_backoff():
                return self._model
            try:
                from fastembed import TextEmbedding

                options = {"cache_dir": str(self._cache_dir)} if self._cache_dir else {}
                self._model = TextEmbedding(model_name=self._model_name, **options)
                self._failed_at = None
                return self._model
            except Exception as exc:  # offline before first download, broken install, ...
                self._failed_at = time.monotonic()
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
        import numpy as np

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
