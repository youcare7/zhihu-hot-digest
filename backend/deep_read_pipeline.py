"""Failure-contained, bounded two-stage Kimi deep-read pipeline."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

from storage.store import atomic_write_json

from .deep_read import DeepReadService
from .deep_read_publications import DeepReadPublicationStore, public_deep_read
from .kimi_audit import KimiAuditClient, validate_review


def enabled(env) -> bool:
    return str(env.get("DIGEST_DEEP_READ_ENABLED", "0")).strip().lower() in ("1", "true", "yes", "on")


class DeepReadPipeline:
    def __init__(self, archive: Any, *, directory: str | Path, reviewer=None,
                 max_topics: int = 3) -> None:
        self.archive = archive
        self.service = DeepReadService(archive.transport)
        self.store = DeepReadPublicationStore(archive.transport)
        self.directory = Path(directory)
        self.reviewer = reviewer or KimiAuditClient()
        self.max_topics = max(1, min(10, int(max_topics)))

    def _error(self, exc: Exception) -> str:
        message = str(exc)
        key = getattr(self.reviewer, "api_key", "")
        if key:
            message = message.replace(key, "***")
        return f"{type(exc).__name__}: {message}"[:300]

    def run(self) -> dict:
        result = {
            "enabled": True, "candidates": 0, "audited": 0, "published": 0,
            "rejected": 0, "failed": 0, "errors": [],
            "max_topics": self.max_topics, "topics": [],
        }
        pending = self.store.pending_topics(self.service, limit=self.max_topics)
        result["candidates"] = len(pending)
        for topic_key, context in pending:
            try:
                # Input analysis and output review are deliberately independent.
                self.reviewer.audit_and_store(self.archive, topic_key, context)
                result["audited"] += 1
                candidate = self.service.build(topic_key, public_only=True)
                review, provenance = self.reviewer.review(copy.deepcopy(candidate))
                validate_review(review, candidate)
                saved = self.store.record_review(topic_key, candidate, review, provenance)
                if saved["published"]:
                    payload = saved["payload"]
                    if not public_deep_read(payload):
                        raise ValueError("passed publication failed the public contract")
                    atomic_write_json(self.directory / f"{topic_key}.json", payload)
                    result["published"] += 1
                    result["topics"].append({"topic_key": topic_key, "decision": "pass"})
                else:
                    result["rejected"] += 1
                    result["topics"].append({
                        "topic_key": topic_key, "decision": review["decision"],
                        "issues": review["issues"],
                    })
            except Exception as exc:
                result["failed"] += 1
                error = self._error(exc)
                result["errors"].append({"topic_key": topic_key, "error": error})
        self.store.export_timeline(self.directory)
        result["timeline_topics"] = self.store.timeline()["topic_count"]
        return result


def install_from_env(app: Any, *, environ=None):
    env = os.environ if environ is None else environ
    if not enabled(env):
        return None
    archive = getattr(app, "_SEARCH_ARCHIVE", None)
    if archive is None:
        raise ValueError("深读需要先启用搜索归档并提供数据库传输")
    if not str(env.get("MOONSHOT_API_KEY", "")).strip():
        raise ValueError("DIGEST_DEEP_READ_ENABLED=1 但未配置 MOONSHOT_API_KEY")
    try:
        max_topics = int(env.get("DIGEST_DEEP_READ_MAX_TOPICS", "3"))
    except (TypeError, ValueError):
        max_topics = 3
    return DeepReadPipeline(archive, directory=app.DATA_DIR / "deep_read", max_topics=max_topics)


def run_safely(app: Any) -> dict:
    pipeline = getattr(app, "_DEEP_READ", None)
    if pipeline is None:
        return {"enabled": False, "reason": "disabled_or_missing_configuration"}
    try:
        return pipeline.run()
    except Exception as exc:
        app._log(f"深读时间轴异常（不影响简报发布）：{type(exc).__name__}: {exc}"[:400])
        return {"enabled": True, "failed": 1, "error": str(exc)[:250],
                "published": 0, "rejected": 0}
