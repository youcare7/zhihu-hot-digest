"""Publish deep-read JSON only after an independent final review passes."""
from __future__ import annotations

import copy
import datetime as dt
import re
from pathlib import Path

from storage.store import atomic_write_json

from .deep_read import DeepReadService
from .kimi_audit import validate_review


class ReviewRejected(RuntimeError):
    def __init__(self, review: dict):
        super().__init__("final review did not pass; previous JSON remains untouched")
        self.review = review


class ReviewedDeepReadExporter:
    def __init__(self, service: DeepReadService, reviewer) -> None:
        self.service = service
        self.reviewer = reviewer

    def export(self, topic_key: str, directory: str | Path, *,
               public_only: bool = True) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", topic_key):
            raise ValueError("unsafe topic_key for file export")
        candidate = self.service.build(topic_key, public_only=public_only)
        review, provenance = self.reviewer.review(copy.deepcopy(candidate))
        validate_review(review, candidate)
        if review["decision"] != "pass":
            raise ReviewRejected(review)
        candidate["provenance"]["final_review"] = {
            "decision": "pass",
            "issues": [],
            "provider": provenance.get("provider"),
            "model": provenance.get("model"),
            "prompt_version": provenance.get("prompt_version"),
            "input_sha256": provenance.get("input_sha256"),
            "usage": provenance.get("usage") or {},
            "reviewed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        path = Path(directory) / f"{topic_key}.json"
        atomic_write_json(path, candidate)
        return path
