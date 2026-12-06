"""Failure-contained, bounded two-stage Kimi deep-read pipeline."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

from storage.store import atomic_write_json

from .deep_read import (
    DeepReadService, EVIDENCE_GUARD_VERSION, normalize_analysis_evidence,
    validate_candidate_evidence,
)
from .deep_read_publications import DeepReadPublicationStore, public_deep_read
from .kimi_audit import KimiAuditClient, validate_review


DEEP_READ_PIPELINE_VERSION = "2026-12-06.evidence-guard.v1"


def enabled(env) -> bool:
    return str(env.get("DIGEST_DEEP_READ_ENABLED", "0")).strip().lower() in ("1", "true", "yes", "on")


class DeepReadPipeline:
    def __init__(self, archive: Any, *, directory: str | Path, reviewer=None,
                 max_topics: int = 3, revise_retries: int = 1, archive_directory=None) -> None:
        self.archive = archive
        self.service = DeepReadService(archive.transport, archive_directory=archive_directory)
        self.store = DeepReadPublicationStore(archive.transport)
        self.directory = Path(directory)
        self.reviewer = reviewer or KimiAuditClient()
        self.max_topics = max(1, min(10, int(max_topics)))
        self.revise_retries = max(0, min(5, int(revise_retries)))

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
        pending = self.store.pending_topics(
            self.service, limit=self.max_topics, revise_retries=self.revise_retries)
        result["candidates"] = len(pending)
        for topic_key, context in pending:
            try:
                # 输入分析与终审相互独立；分析先在内存中合成候选，
                # 终审通过后才写回主表——revise/reject 不在主表留脏数据。
                analysis, analysis_provenance = self.reviewer.audit(copy.deepcopy(context))
                result["audited"] += 1
                # 候选、终审与最终落库共用同一份确定性纠偏后的引文。
                analysis = normalize_analysis_evidence(context, analysis)
                candidate = self.service.merge_analysis_candidate(
                    context, analysis, analysis_provenance)
                # 不依赖模型自觉：任何错配都在消耗终审配额前直接阻断。
                validate_candidate_evidence(candidate)
                candidate.setdefault("provenance", {})["evidence_guard"] = {
                    "version": EVIDENCE_GUARD_VERSION, "status": "passed",
                }
                review, review_provenance = self.reviewer.review(copy.deepcopy(candidate))
                validate_review(review, candidate)
                saved = self.store.record_review(topic_key, candidate, review, review_provenance)
                if saved["published"]:
                    payload = saved["payload"]
                    if not public_deep_read(payload):
                        raise ValueError("passed publication failed the public contract")
                    # 先审后写：只有 pass 的分析才允许进入主表（单事务 + 观点版本化）。
                    self.reviewer.persist_analysis(
                        self.archive, topic_key, analysis, analysis_provenance)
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
    try:
        revise_retries = int(env.get("DIGEST_DEEP_READ_REVISE_RETRIES", "1"))
    except (TypeError, ValueError):
        revise_retries = 1
    # 模型客户端接入配额守卫：日限额耗尽时 fail-closed 停止调用，防止补跑/重试连带超支。
    from .model_quota import QuotaCounterAdapter
    guard = getattr(app, "_QUOTA", None)
    quota = QuotaCounterAdapter(guard, "kimi") if guard is not None else None
    reviewer = KimiAuditClient(quota=quota)
    return DeepReadPipeline(
        archive, directory=app.DATA_DIR / "deep_read", reviewer=reviewer,
        max_topics=max_topics, revise_retries=revise_retries,
        archive_directory=app.DATA_DIR / "archive")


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
