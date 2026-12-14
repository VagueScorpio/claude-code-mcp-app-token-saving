"""Shared pytest fixtures for cross-platform tests."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest

from claude_token_saver_memory.config import Config
from claude_token_saver_memory.embeddings.provider import normalize_vector

_WORD_RE = re.compile(r"[a-z0-9_]+")


@dataclass
class DeterministicEmbedder:
    """Fast deterministic 384-dim feature-hashing embedder for offline unit tests."""

    dim: int = 384
    model_name: str = "test-deterministic-384"

    def embed(self, text: str) -> np.ndarray | None:
        tokens = _WORD_RE.findall(text.lower())
        if not tokens:
            return None
        vec = np.zeros(self.dim, dtype=np.float32)
        for tok in tokens:
            digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(digest[:4], "little") % self.dim
            sign = 1.0 if (digest[4] & 1) else -1.0
            vec[idx] += sign
        return normalize_vector(vec)


@pytest.fixture(autouse=True)
def _isolated_memory_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test away from the real ~/.claude/mcp-memory (the default memory dir)."""
    monkeypatch.setenv("CLAUDE_MEMORY_DIR", str(tmp_path / "default-mcp-memory"))


@pytest.fixture()
def embedder() -> DeterministicEmbedder:
    return DeterministicEmbedder()


@pytest.fixture()
def temp_config(tmp_path: Path) -> Config:
    return Config(
        memory_dir=tmp_path / "mcp-memory",
        embed_model="test-deterministic-384",
        disable_embeddings=False,
    )


@pytest.fixture()
def sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample-repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "auth.py").write_text(
        '"""Authentication service."""\n'
        "\n"
        "from typing import Optional\n"
        "\n"
        "TOKEN_TTL_SECONDS = 3600\n"
        "\n"
        "class AuthService:\n"
        '    """Handles JWT verification and token refresh."""\n'
        "\n"
        "    def verify_token(self, token: str) -> Optional[str]:\n"
        '        """Verify a bearer token and return user_id."""\n'
        "        if not token or not token.startswith('Bearer '):\n"
        "            return None\n"
        "        raw = token.split(' ', 1)[1]\n"
        "        for step in range(3):\n"
        "            raw = raw.strip()\n"
        "        return raw or None\n",
        encoding="utf-8",
    )
    return repo
