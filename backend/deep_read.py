"""Assemble evidence-bound deep-read JSON without changing legacy timeline contracts."""
from __future__ import annotations

import copy
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from storage.store import atomic_write_json

from .cloudbase_state import CloudBaseSqlTransport, render_sql
from .topic_archive import http_url, parse_source_time, viewpoint_key_for


def _json_object(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _integer(value: Any) -> int | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    return str(value) if value is not None else ""


def _normalized_excerpt(value: Any) -> str:
    return re.sub(r"\s+", " ", _text(value)).strip()


def _first_source_excerpt(value: Any, limit: int = 280) -> str:
    raw = _text(value).strip()
    paragraphs = re.split(r"(?:\r?\n)\s*(?:\r?\n)+", raw)
    first = next((part for part in paragraphs if part.strip()), raw)
    return _normalized_excerpt(first)[:limit]


def normalize_analysis_evidence(context: dict, analysis: dict) -> dict:
    """Bind every viewpoint excerpt to verbatim source text before review or SQL.

    A unique verbatim hit elsewhere in the same topic may repair a wrong ID. If
    the excerpt is absent or ambiguous, keep the first declared source and use a
    deterministic excerpt from it. Empty source text fails closed.
    """
    corrected = copy.deepcopy(analysis)
    source_lookup = {
        source.get("raw_item_id"): source
        for event in context.get("events", []) if isinstance(event, dict)
        for source in event.get("sources", []) if isinstance(source, dict)
        and isinstance(source.get("raw_item_id"), int)
        and not isinstance(source.get("raw_item_id"), bool)
    }
    for viewpoint in corrected.get("viewpoints") or []:
        if not isinstance(viewpoint, dict):
            continue
        source_ids = viewpoint.get("source_item_ids") or []
        excerpt = _normalized_excerpt(viewpoint.get("excerpt"))
        bound_matches = [raw_id for raw_id in source_ids if raw_id in source_lookup
                         and excerpt and excerpt in _normalized_excerpt(source_lookup[raw_id].get("content_text"))]
        if bound_matches:
            viewpoint["source_item_ids"] = bound_matches
            viewpoint["excerpt"] = excerpt
            continue
        unique_matches = [raw_id for raw_id, source in source_lookup.items()
                          if excerpt and excerpt in _normalized_excerpt(source.get("content_text"))]
        if excerpt and len(unique_matches) == 1:
            viewpoint["source_item_ids"] = unique_matches
            viewpoint["excerpt"] = excerpt
            continue
        fallback_id = next((raw_id for raw_id in source_ids
                            if raw_id in source_lookup
                            and _normalized_excerpt(source_lookup[raw_id].get("content_text"))), None)
        if fallback_id is None:
            raise ValueError("viewpoint evidence requires non-empty source text")
        viewpoint["source_item_ids"] = [fallback_id]
        viewpoint["excerpt"] = _first_source_excerpt(source_lookup[fallback_id].get("content_text"))
    return corrected


EVIDENCE_GUARD_VERSION = "verbatim-source.v1"


def validate_candidate_evidence(candidate: dict) -> dict:
    """Fail closed if any final excerpt is not verbatim text from its own source."""
    for viewpoint_index, viewpoint in enumerate(candidate.get("viewpoints") or []):
        if not isinstance(viewpoint, dict):
            raise ValueError(f"evidence guard requires viewpoints[{viewpoint_index}] to be an object")
        sources = viewpoint.get("sources") or []
        if not sources:
            raise ValueError(f"evidence guard requires viewpoints[{viewpoint_index}] to have sources")
        for source_index, source in enumerate(sources):
            if not isinstance(source, dict):
                raise ValueError("evidence guard requires source objects")
            excerpt = _normalized_excerpt(source.get("excerpt"))
            content = _normalized_excerpt(source.get("content_text"))
            if not excerpt or not content or excerpt not in content:
                raw_id = source.get("raw_item_id")
                raise ValueError(
                    "evidence guard blocked "
                    f"viewpoints[{viewpoint_index}].sources[{source_index}] raw_item_id={raw_id}")
    return candidate


class DeepReadService:
    def __init__(self, transport: CloudBaseSqlTransport, *, archive_directory=None) -> None:
        self.transport = transport
        self.archive_directory = Path(archive_directory) if archive_directory is not None else (
            Path(__file__).resolve().parents[1] / "data" / "archive"
        )

    def _query(self, template: str, params: tuple | list = ()) -> list[dict]:
        rows = self.transport.query(render_sql(template, params))
        if not isinstance(rows, list):
            raise RuntimeError("CloudBase query transport returned a non-list result")
        return rows

    @staticmethod
    def _source(row: dict) -> dict:
        return {
            "raw_item_id": _integer(row.get("raw_item_id")),
            "title": _text(row.get("source_title")),
            "url": http_url(row.get("url")),
            "content_text": _text(row.get("content_text")),
            "question_id": _text(row.get("question_id")) or None,
            "answer_id": _text(row.get("answer_id")) or None,
            "author_name": _text(row.get("author_name")) or None,
            "vote_up_count": _integer(row.get("vote_up_count")),
            "authority_level": _text(row.get("authority_level")) or None,
            "source_updated_at": _text(row.get("source_updated_at")) or None,
            "source_updated_on": _text(row.get("source_updated_on")) or None,
            "source_time_precision": _text(row.get("source_time_precision")) or "unknown",
            "captured_at": _text(row.get("captured_at")),
            "raw_payload_sha256": _text(row.get("raw_payload_sha256")),
            "relation": _text(row.get("relation")),
        }

    def build(self, topic_key: str, *, public_only: bool = True) -> dict:
        topics = self._query(
            "SELECT id,topic_key,title,normalized_title,summary,main_claim,secondary_claim,"
            "discussion_prompt,discussion_url,ai_provenance FROM digest.topics WHERE topic_key=%s",
            (topic_key,),
        )
        if not topics:
            raise ValueError("unknown_topic")
        topic = topics[0]
        topic_id = int(topic["id"])
        events = self._query(
            "SELECT id,event_key,title,summary,occurred_at,occurred_on,occurred_precision,"
            "ai_provenance FROM digest.topic_events WHERE topic_id=%s "
            "ORDER BY occurred_on ASC NULLS LAST,occurred_at ASC NULLS LAST,id ASC",
            (topic_id,),
        )
        source_rows = self._query(
            "SELECT es.event_id,ri.id AS raw_item_id,ri.title AS source_title,ri.url,"
            "ri.content_text,ri.question_id,ri.answer_id,ri.author_name,ri.vote_up_count,"
            "ri.authority_level,ri.source_updated_at,ri.source_updated_on,ri.source_time_precision,"
            "ri.raw_payload_sha256,si.captured_at,si.ingest_key,si.acceptance_only,es.relation,"
            "es.evidence_note FROM digest.event_sources es "
            "JOIN digest.raw_search_items ri ON ri.id=es.raw_search_item_id "
            "JOIN digest.search_ingests si ON si.id=ri.search_ingest_id "
            "JOIN digest.topic_events e ON e.id=es.event_id "
            "WHERE e.topic_id=%s AND (%s=FALSE OR si.acceptance_only=FALSE) "
            "ORDER BY es.event_id,es.source_order,es.id",
            (topic_id, bool(public_only)),
        )
        viewpoint_rows = self._query(
            "SELECT id,viewpoint_key,label,claim,stance,sort_order,ai_provenance "
            "FROM digest.viewpoints WHERE topic_id=%s AND is_current=TRUE "
            "ORDER BY sort_order,id",
            (topic_id,),
        )
        viewpoint_sources = self._query(
            "SELECT vs.viewpoint_id,ri.id AS raw_item_id,ri.title AS source_title,ri.url,"
            "ri.content_text,ri.question_id,ri.answer_id,ri.author_name,ri.vote_up_count,"
            "ri.authority_level,ri.source_updated_at,ri.source_updated_on,ri.source_time_precision,"
            "ri.raw_payload_sha256,si.captured_at,si.ingest_key,si.acceptance_only,"
            "vs.relation,vs.excerpt FROM digest.viewpoint_sources vs "
            "JOIN digest.raw_search_items ri ON ri.id=vs.raw_search_item_id "
            "JOIN digest.search_ingests si ON si.id=ri.search_ingest_id "
            "JOIN digest.viewpoints v ON v.id=vs.viewpoint_id "
            "WHERE v.topic_id=%s AND (%s=FALSE OR si.acceptance_only=FALSE) "
            "ORDER BY vs.viewpoint_id,vs.id",
            (topic_id, bool(public_only)),
        )
        if public_only and not source_rows:
            raise ValueError("topic has no public search evidence")

        sources_by_event: dict[int, list[dict]] = {}
        ingests: dict[str, dict] = {}
        for row in source_rows:
            source = self._source(row)
            source["evidence_note"] = _text(row.get("evidence_note"))
            sources_by_event.setdefault(int(row["event_id"]), []).append(source)
            ingests[str(row["ingest_key"])] = {
                "ingest_key": _text(row.get("ingest_key")),
                "captured_at": _text(row.get("captured_at")),
                "acceptance_only": str(row.get("acceptance_only")).lower() == "true",
            }
        event_output = []
        event_provenance = {}
        for row in events:
            event_id = int(row["id"])
            sources = sources_by_event.get(event_id, [])
            if not sources:
                continue
            event_key = _text(row["event_key"])
            event_output.append({
                "event_key": event_key,
                "title": _text(row["title"]),
                "summary": _text(row["summary"]),
                "occurred_on": _text(row["occurred_on"]) or None,
                "occurred_at": _text(row["occurred_at"]) or None,
                "time_precision": _text(row["occurred_precision"]),
                "sources": sources,
            })
            event_provenance[event_key] = _json_object(row.get("ai_provenance"))

        sources_by_viewpoint: dict[int, list[dict]] = {}
        for row in viewpoint_sources:
            source = self._source(row)
            source["excerpt"] = _text(row.get("excerpt"))
            sources_by_viewpoint.setdefault(int(row["viewpoint_id"]), []).append(source)
        viewpoints = []
        viewpoint_provenance = {}
        for row in viewpoint_rows:
            key = _text(row["viewpoint_key"])
            viewpoints.append({
                "viewpoint_key": key,
                "label": _text(row["label"]),
                "claim": _text(row["claim"]),
                "stance": _text(row["stance"]),
                "sources": sources_by_viewpoint.get(int(row["id"]), []),
            })
            viewpoint_provenance[key] = _json_object(row.get("ai_provenance"))

        from .archive_occurrences import collect_occurrences
        question_ids = sorted({source["question_id"] for sources in sources_by_event.values()
                               for source in sources if source.get("question_id")})
        occurrences = collect_occurrences(self.archive_directory, question_ids)
        return {
            "schema_version": "deep_read.v1",
            "topic": {
                "topic_key": _text(topic["topic_key"]),
                "title": _text(topic["title"]),
                "normalized_title": _text(topic["normalized_title"]),
                "question_ids": question_ids,
            },
            "question_ids": question_ids,
            "occurrences": occurrences,
            "summary": _text(topic["summary"]),
            "main_claim": _text(topic["main_claim"]),
            "secondary_claim": _text(topic["secondary_claim"]),
            "events": event_output,
            "viewpoints": viewpoints,
            "discussion": {
                "prompt": _text(topic["discussion_prompt"]),
                "url": http_url(topic["discussion_url"]),
            },
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "provenance": {
                "storage": "cloudbase-postgresql",
                "topic_ai": _json_object(topic.get("ai_provenance")),
                "event_ai": event_provenance,
                "viewpoint_ai": viewpoint_provenance,
                "search_ingests": list(ingests.values()),
            },
        }

    def merge_analysis_candidate(self, context: dict, analysis: dict,
                                 provenance: dict) -> dict:
        """在内存中把已校验的分析合成最终候选，不写库。

        终审通过后才由 apply_ai_analysis 落主表；revise/reject 的分析
        不会污染主表，也不会在下次重审时作为旧上下文喂回模型。
        """
        analysis = normalize_analysis_evidence(context, analysis)
        candidate = copy.deepcopy(context)
        topic_key = _text(candidate["topic"]["topic_key"])
        candidate["summary"] = _text(analysis.get("summary"))
        candidate["main_claim"] = _text(analysis.get("main_claim"))
        candidate["secondary_claim"] = _text(analysis.get("secondary_claim"))
        discussion = analysis.get("discussion") if isinstance(analysis.get("discussion"), dict) else {}
        candidate["discussion"] = {
            "prompt": _text(discussion.get("prompt")),
            "url": http_url(discussion.get("url")),
        }
        source_lookup = {
            source["raw_item_id"]: source
            for event in candidate["events"]
            for source in event.get("sources", [])
            if isinstance(source.get("raw_item_id"), int)
        }
        touched_events = {}
        for event_update in analysis.get("events") or []:
            if not isinstance(event_update, dict):
                raise ValueError("analysis events must contain objects")
            key = _text(event_update.get("event_key"))
            target = next(
                (event for event in candidate["events"] if event["event_key"] == key),
                None,
            )
            if target is None:
                raise ValueError("analysis event_key does not belong to the topic")
            title = _text(event_update.get("title"))
            if title:
                target["title"] = title  # 空 AI 标题不允许抹掉来源标题
            target["summary"] = _text(event_update.get("summary"))
            if "occurred_at" in event_update or "occurred_on" in event_update:
                parsed = parse_source_time(
                    event_update.get("occurred_at") or event_update.get("occurred_on"))
                if parsed["precision"] == "unknown":
                    raise ValueError("a supplied occurrence time must be valid")
                target["occurred_at"] = parsed["at"]
                target["occurred_on"] = parsed["on"]
                target["time_precision"] = parsed["precision"]
            touched_events[key] = provenance
        viewpoints = []
        viewpoint_provenance = {}
        for viewpoint in analysis.get("viewpoints") or []:
            if not isinstance(viewpoint, dict) or not _text(viewpoint.get("label")) \
                    or not _text(viewpoint.get("claim")):
                raise ValueError("each viewpoint requires a label and claim")
            label = _text(viewpoint["label"])
            claim = _text(viewpoint["claim"])
            stance = viewpoint.get("stance") or "other"
            if stance not in ("main", "secondary", "a", "b", "other"):
                raise ValueError("invalid viewpoint stance")
            source_ids = viewpoint.get("source_item_ids") or []
            if not isinstance(source_ids, list):
                raise ValueError("source_item_ids must be an array")
            sources = []
            for raw_id in source_ids:
                if isinstance(raw_id, bool) or not isinstance(raw_id, int):
                    raise ValueError("source_item_ids must be integers")
                source = source_lookup.get(raw_id)
                if source is None:
                    raise ValueError("viewpoint evidence must belong to the same topic")
                entry = copy.deepcopy(source)
                entry.pop("evidence_note", None)
                entry["excerpt"] = _text(viewpoint.get("excerpt"))
                sources.append(entry)
            viewpoint_key = viewpoint_key_for(topic_key, label, claim)
            viewpoints.append({
                "viewpoint_key": viewpoint_key,
                "label": label,
                "claim": claim,
                "stance": stance,
                "sources": sources,
            })
            viewpoint_provenance[viewpoint_key] = provenance
        candidate["viewpoints"] = viewpoints
        candidate["provenance"]["topic_ai"] = provenance
        candidate["provenance"]["event_ai"].update(touched_events)
        candidate["provenance"]["viewpoint_ai"] = viewpoint_provenance
        validate_candidate_evidence(candidate)
        candidate["provenance"]["evidence_guard"] = {
            "version": EVIDENCE_GUARD_VERSION, "status": "passed",
        }
        return candidate

    def export(self, topic_key: str, directory: str | Path, *,
               public_only: bool = True) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", topic_key):
            raise ValueError("unsafe topic_key for file export")
        path = Path(directory) / f"{topic_key}.json"
        atomic_write_json(path, self.build(topic_key, public_only=public_only))
        return path
