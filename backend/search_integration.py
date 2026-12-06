"""Optional, failure-contained search archival hook for the existing app.

CloudRun construction is lazy and network-free.  Both search archival and its
optional embedding client require independent, explicit environment switches.
"""
from __future__ import annotations

import inspect
import os
from typing import Any


def _enabled(env: Any, name: str) -> bool:
    return str(env.get(name, "0")).strip().lower() in ("1", "true", "yes", "on")


def _int(env: Any, name: str, default: int) -> int:
    try:
        return int(env.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def install(app: Any, archive: Any = None) -> Any:
    app._SEARCH_ARCHIVE = archive
    return archive


def install_from_env(app: Any, *, environ=None, transport=None, embedder=None) -> Any:
    env = os.environ if environ is None else environ
    if not _enabled(env, "DIGEST_SEARCH_ARCHIVE_ENABLED"):
        return install(app)
    if transport is None:
        from .database_transport import transport_from_env

        transport = transport_from_env(env)
        if transport is None:
            raise ValueError(
                "DIGEST_SEARCH_ARCHIVE_ENABLED=1 但未配置 DIGEST_DATABASE_URL 或服务端 CLOUDBASE_APIKEY"
            )
    if embedder is None and _enabled(env, "DIGEST_SEARCH_EMBEDDING_ENABLED"):
        from .model_quota import QuotaCounterAdapter
        from .tokenhub_embedding import TokenHubEmbeddingClient

        guard = getattr(app, "_QUOTA", None)
        quota = QuotaCounterAdapter(guard, "embedding") if guard is not None else None
        embedder = TokenHubEmbeddingClient(quota=quota)
    from .topic_archive import ZhihuTopicArchive

    link_reviewer = None
    if _enabled(env, "DIGEST_TOPIC_LINK_AI_ENABLED"):
        from .kimi_audit import KimiAuditClient
        from .model_quota import QuotaCounterAdapter

        guard = getattr(app, "_QUOTA", None)
        quota = QuotaCounterAdapter(guard, "kimi") if guard is not None else None
        link_reviewer = KimiAuditClient(quota=quota)
    archive = ZhihuTopicArchive(
        transport, embedder=embedder, logger=app._log, link_reviewer=link_reviewer,
        ai_link_max_per_capture=_int(env, "DIGEST_TOPIC_LINK_AI_MAX_PER_CAPTURE", 3),
    )
    return install(app, archive)


def _optional_capabilities(callback) -> tuple[set[str], bool]:
    """Inspect a replaceable callable once per call; never retry its internal TypeError."""
    try:
        parameters = inspect.signature(callback).parameters.values()
    except (TypeError, ValueError):
        return set(), False
    names = {parameter.name for parameter in parameters
             if parameter.kind in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY)}
    variadic = any(parameter.kind == parameter.VAR_KEYWORD for parameter in parameters)
    return names, variadic


def capture_safely(app: Any, payload: dict, *, query: str, count: int,
                   anchor_question_id: str | None = None,
                   anchor_title: str | None = None) -> None:
    archive = getattr(app, "_SEARCH_ARCHIVE", None)
    if archive is None:
        return
    try:
        names, variadic = _optional_capabilities(archive.capture)
        optional = {}
        if anchor_question_id and (variadic or "anchor_question_id" in names):
            optional["anchor_question_id"] = anchor_question_id
        if anchor_title and (variadic or "anchor_title" in names):
            optional["anchor_title"] = anchor_title
        archive.capture(payload, query=query, count=count, **optional)
    except Exception as exc:
        app._log(f"搜索归档失败（不影响现有生成链路）：{type(exc).__name__}: {exc}"[:500])
