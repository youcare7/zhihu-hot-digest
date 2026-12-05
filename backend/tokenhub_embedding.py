"""TokenHub OpenAI-compatible embeddings with strict offline-validatable parsing.

Construction never performs network I/O.  The API key is read only from the
server environment or an explicit constructor argument and is never logged.
"""
from __future__ import annotations

import json
import math
import os
import urllib.request
from typing import Callable, Iterable

DEFAULT_BASE_URL = "https://tokenhub.tencentmaas.com/v1"
DEFAULT_MODEL = "kinfra-text-embedding-0.6b"
EMBEDDING_DIMENSIONS = 1024
MAX_BATCH_SIZE = 128
MAX_INPUT_CHARACTERS = 2000


class EmbeddingError(RuntimeError):
    """A configuration, transport, or response-contract failure."""


class TokenHubEmbeddingClient:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 30.0,
        opener: Callable | None = None,
        quota=None,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("TOKENHUB_API_KEY", "")
        self.base_url = (base_url or os.environ.get("TOKENHUB_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
        self.model = model or os.environ.get("TOKENHUB_EMBEDDING_MODEL", DEFAULT_MODEL)
        self.timeout = float(timeout)
        self.quota = quota
        self._opener = opener or urllib.request.urlopen

    @staticmethod
    def _validate_texts(texts: list[str]) -> None:
        if not texts or len(texts) > MAX_BATCH_SIZE:
            raise EmbeddingError(f"embedding batch must contain 1..{MAX_BATCH_SIZE} texts")
        for text in texts:
            if not isinstance(text, str) or not text.strip():
                raise EmbeddingError("embedding input must be a non-empty string")
            if len(text) > MAX_INPUT_CHARACTERS:
                raise EmbeddingError(
                    f"embedding input exceeds {MAX_INPUT_CHARACTERS} characters"
                )

    @staticmethod
    def _parse_response(payload: dict, expected: int) -> list[list[float]]:
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list) or len(data) != expected:
            raise EmbeddingError("embedding response count does not match the input")
        ordered: list[tuple[int, list[float]]] = []
        seen: set[int] = set()
        for position, item in enumerate(data):
            if not isinstance(item, dict):
                raise EmbeddingError("embedding response item is not an object")
            index = item.get("index", position)
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < expected:
                raise EmbeddingError("embedding response index is invalid")
            if index in seen:
                raise EmbeddingError("embedding response contains duplicate indices")
            seen.add(index)
            vector = item.get("embedding")
            if not isinstance(vector, list) or len(vector) != EMBEDDING_DIMENSIONS:
                raise EmbeddingError(
                    f"embedding must contain exactly {EMBEDDING_DIMENSIONS} values"
                )
            clean: list[float] = []
            for value in vector:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise EmbeddingError("embedding contains a non-numeric value")
                number = float(value)
                if not math.isfinite(number):
                    raise EmbeddingError("embedding contains a non-finite value")
                clean.append(number)
            ordered.append((index, clean))
        if seen != set(range(expected)):
            raise EmbeddingError("embedding response indices are incomplete")
        return [vector for _, vector in sorted(ordered, key=lambda item: item[0])]

    def embed(self, texts: list[str]) -> list[list[float]]:
        self._validate_texts(texts)
        if not self.api_key.strip():
            raise EmbeddingError("TOKENHUB_API_KEY is not configured")
        # 配额守卫：日限额耗尽 fail-closed 停止调用，计数故障保持 fail-open。
        if self.quota is not None and not self.quota.attempt():
            raise EmbeddingError("TokenHub embedding blocked: daily quota exhausted")
        request = urllib.request.Request(
            self.base_url + "/embeddings",
            data=json.dumps(
                {"model": self.model, "input": texts}, ensure_ascii=False,
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key.strip()}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with self._opener(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except EmbeddingError:
            raise
        except Exception as exc:
            # Do not include request headers or the API key in diagnostics.
            raise EmbeddingError(f"TokenHub embedding request failed: {type(exc).__name__}: {exc}") from exc
        return self._parse_response(payload, len(texts))

    def embed_many(self, texts: Iterable[str]) -> list[list[float]]:
        values = list(texts)
        if not values:
            return []
        self._validate_texts(values[:MAX_BATCH_SIZE])
        if len(values) > MAX_BATCH_SIZE:
            # Validate every batch before the first request, so a late invalid
            # input cannot cause a partially billable call sequence.
            for start in range(MAX_BATCH_SIZE, len(values), MAX_BATCH_SIZE):
                self._validate_texts(values[start:start + MAX_BATCH_SIZE])
        vectors: list[list[float]] = []
        for start in range(0, len(values), MAX_BATCH_SIZE):
            vectors.extend(self.embed(values[start:start + MAX_BATCH_SIZE]))
        return vectors
