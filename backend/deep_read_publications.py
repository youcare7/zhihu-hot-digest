"""Durable final-review records and current, cross-topic deep-read timeline."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from storage.store import atomic_write_json

from .cloudbase_state import render_sql
from .run_state import canonical_bytes, sha256_json, utc_now


def evidence_fingerprint(context: dict) -> tuple[str, str]:
    """Only actual source evidence drives re-review, never generated_at or AI copy."""
    evidence = []
    captured = []
    for event in context.get("events", []):
        for source in event.get("sources", []):
            evidence.append({
                "event_key": event.get("event_key"),
                "raw_item_id": source.get("raw_item_id"),
                "raw_payload_sha256": source.get("raw_payload_sha256"),
                "relation": source.get("relation"),
            })
            if source.get("captured_at"):
                captured.append(str(source["captured_at"]))
    evidence.sort(key=lambda row: canonical_bytes(row))
    return sha256_json(evidence), (max(captured) if captured else utc_now())


def public_deep_read(payload: dict) -> bool:
    provenance = payload.get("provenance") if isinstance(payload, dict) else {}
    review = provenance.get("final_review") if isinstance(provenance, dict) else {}
    return bool(
        isinstance(payload, dict) and payload.get("schema_version") == "deep_read.v1"
        and isinstance(payload.get("topic"), dict)
        and isinstance(payload["topic"].get("topic_key"), str)
        and isinstance(payload.get("events"), list) and payload["events"]
        and isinstance(payload.get("viewpoints"), list)
        and isinstance(review, dict) and review.get("decision") == "pass"
        and review.get("issues") == []
        and isinstance(review.get("reviewed_at"), str) and review["reviewed_at"]
        and not any(ingest.get("acceptance_only") for ingest in provenance.get("search_ingests", []))
    )


def _public_review(payload: dict) -> bool:
    provenance = payload.get("provenance") if isinstance(payload, dict) else {}
    review = provenance.get("final_review") if isinstance(provenance, dict) else {}
    return bool(
        isinstance(payload, dict) and payload.get("schema_version") == "deep_read.v1"
        and isinstance(payload.get("topic"), dict)
        and isinstance(payload["topic"].get("topic_key"), str)
        and payload.get("topic_key") == payload["topic"]["topic_key"]
        and isinstance(review, dict) and review.get("decision") == "pass"
        and review.get("issues") == []
        and isinstance(review.get("reviewed_at"), str) and review["reviewed_at"]
        and not any(ingest.get("acceptance_only") for ingest in provenance.get("search_ingests", []))
    )


def public_timeline_index_topic(payload: dict) -> bool:
    return bool(
        _public_review(payload) and payload.get("index_only") is True
        and isinstance(payload.get("question_ids"), list)
        and all(isinstance(value, str) and value.isdigit() for value in payload["question_ids"])
        and isinstance(payload.get("occurrences"), list)
        and isinstance(payload.get("event_count"), int) and payload["event_count"] >= 0
        and payload.get("occurrence_count") == len(payload["occurrences"])
    )


def timeline_topic(payload: dict) -> dict:
    """Stable full public projection shared by database export and validation."""
    events = [{
        "event_key": event.get("event_key"), "title": event.get("title", ""),
        "summary": event.get("summary", ""), "occurred_on": event.get("occurred_on"),
        "occurred_at": event.get("occurred_at"),
        "time_precision": event.get("time_precision", "unknown"),
        "sources": event.get("sources", []),
    } for event in payload.get("events", [])]
    return {
        "schema_version": "deep_read.v1",
        "topic": payload["topic"],
        "topic_key": payload["topic"]["topic_key"],
        "title": payload["topic"].get("title", ""),
        "question_ids": list(payload.get("question_ids") or payload["topic"].get("question_ids") or []),
        "occurrences": list(payload.get("occurrences") or []),
        "summary": payload.get("summary", ""),
        "main_claim": payload.get("main_claim", ""),
        "secondary_claim": payload.get("secondary_claim", ""),
        "viewpoints": payload.get("viewpoints", []),
        "discussion": payload.get("discussion", {}),
        "events": events,
        "reviewed_at": payload["provenance"]["final_review"]["reviewed_at"],
        "provenance": payload["provenance"],
    }


def timeline_index_topic(payload: dict) -> dict:
    """Lightweight manifest; full events and viewpoints stay in per-topic JSON."""
    full = timeline_topic(payload)
    return {
        key: value for key, value in {
            **full,
            "index_only": True,
            "event_count": len(full["events"]),
            "occurrence_count": len(full["occurrences"]),
        }.items() if key not in ("events", "viewpoints")
    }


class DeepReadPublicationStore:
    def __init__(self, transport) -> None:
        self.transport = transport

    def _query(self, template: str, params=()) -> list[dict]:
        rows = self.transport.query(render_sql(template, params))
        if not isinstance(rows, list):
            raise RuntimeError("database returned a non-list result")
        return rows

    def _write(self, statements: list[str]) -> None:
        if not statements:
            return
        if hasattr(self.transport, "execute_statements"):
            self.transport.execute_statements(statements)
        else:
            self.transport.execute("BEGIN;" + "".join(s.rstrip().rstrip(";") + ";" for s in statements) + "COMMIT;")

    @staticmethod
    def _object(value) -> dict:
        if isinstance(value, dict):
            return value
        try:
            parsed = json.loads(value or "{}")
        except (TypeError, json.JSONDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def pending_topics(self, service, limit: int = 5,
                       revise_retries: int = 1) -> list[tuple[str, dict]]:
        """两段筛选：SQL 预筛候选话题，仅对入选话题构建上下文并按证据指纹二次校验。

        - 从未审核过、或终审后有新证据（latest_capture > evidence_changed_at）的话题入选；
        - 同证据已 pass/reject 的话题是终态，不再消耗 AI 调用；
        - 同证据 revise 的话题允许有限重试，超过 revise_retries 次则放弃。
        """
        limit = max(1, min(20, int(limit)))
        revise_retries = max(0, int(revise_retries))
        rows = self._query(
            "SELECT le.topic_key FROM ("
            "SELECT t.topic_key,MAX(si.captured_at) AS latest_capture FROM digest.topics t "
            "JOIN digest.topic_events e ON e.topic_id=t.id "
            "JOIN digest.event_sources es ON es.event_id=e.id "
            "JOIN digest.raw_search_items ri ON ri.id=es.raw_search_item_id "
            "JOIN digest.search_ingests si ON si.id=ri.search_ingest_id "
            "WHERE si.acceptance_only=FALSE AND si.status='processed' "
            "GROUP BY t.id,t.topic_key ORDER BY latest_capture DESC LIMIT 100"
            ") le LEFT JOIN ("
            "SELECT DISTINCT ON (topic_key) topic_key,review_status,evidence_changed_at "
            "FROM digest.deep_read_publications ORDER BY topic_key,reviewed_at DESC"
            ") lp ON lp.topic_key=le.topic_key "
            "WHERE lp.topic_key IS NULL "
            "OR le.latest_capture>lp.evidence_changed_at "
            "OR lp.review_status='revise' "
            "ORDER BY le.latest_capture DESC"
        )
        pending = []
        for row in rows:
            topic_key = str(row["topic_key"])
            context = service.build(topic_key, public_only=True)
            fingerprint, _ = evidence_fingerprint(context)
            reviewed = self._query(
                "SELECT review_status,final_review FROM digest.deep_read_publications "
                "WHERE topic_key=%s AND evidence_sha256=%s ORDER BY reviewed_at DESC",
                (topic_key, fingerprint),
            )
            statuses = [str(item["review_status"]) for item in reviewed]
            if "pass" in statuses or "reject" in statuses:
                continue
            if statuses.count("revise") > revise_retries:
                continue
            # 把最近一次同证据终审问题回传给下一轮分析；限制条数和长度，
            # 反馈不参与证据指纹，避免每次重试都被当成新证据。
            latest_revise = next((item for item in reviewed
                                  if item.get("review_status") == "revise"), None)
            if latest_revise:
                review = self._object(latest_revise.get("final_review"))
                feedback = [{
                    "field": str(issue.get("field") or "")[:200],
                    "reason": str(issue.get("reason") or "")[:1000],
                    "source_item_ids": [value for value in issue.get("source_item_ids", [])
                                        if isinstance(value, int) and not isinstance(value, bool)][:20],
                } for issue in review.get("issues", [])[:20] if isinstance(issue, dict)
                    and str(issue.get("field") or "").strip()
                    and str(issue.get("reason") or "").strip()]
                if feedback:
                    context["revision_feedback"] = feedback
            pending.append((topic_key, context))
            if len(pending) >= limit:
                break
        return pending

    def record_review(self, topic_key: str, candidate: dict, review: dict,
                      provenance: dict) -> dict:
        import copy
        candidate = copy.deepcopy(candidate)
        fingerprint, changed_at = evidence_fingerprint(candidate)
        reviewed_at = utc_now()
        final_review = {
            "decision": review["decision"], "issues": copy.deepcopy(review.get("issues") or []),
            "provider": provenance.get("provider"), "model": provenance.get("model"),
            "prompt_version": provenance.get("prompt_version"),
            "input_sha256": provenance.get("input_sha256"),
            "usage": copy.deepcopy(provenance.get("usage") or {}), "reviewed_at": reviewed_at,
        }
        passed = review["decision"] == "pass"
        if passed:
            candidate["provenance"]["final_review"] = final_review
        payload_hash = sha256_json(candidate)
        statements = []
        if passed:
            topics = self._query("SELECT id FROM digest.topics WHERE topic_key=%s", (topic_key,))
            if not topics:
                raise ValueError("unknown_topic")
            topic_id = int(topics[0]["id"])
            statements.append(
                "UPDATE digest.deep_read_publications SET is_current=FALSE "
                "WHERE topic_id=" + str(topic_id) + " AND is_current=TRUE"
            )
        statements.append(render_sql(
            "INSERT INTO digest.deep_read_publications "
            "(topic_id,topic_key,payload,payload_sha256,evidence_sha256,final_review,"
            "review_status,is_current,evidence_changed_at,reviewed_at,published_at) "
            "SELECT id,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s FROM digest.topics WHERE topic_key=%s",
            [topic_key, candidate, payload_hash, fingerprint, final_review,
             review["decision"], passed, changed_at, reviewed_at,
             reviewed_at if passed else None, topic_key],
        ))
        self._write(statements)
        return {"published": passed, "payload": candidate if passed else None,
                "evidence_sha256": fingerprint, "payload_sha256": payload_hash,
                "reviewed_at": reviewed_at}

    def timeline(self, *, full: bool = False) -> dict:
        rows = self._query(
            "SELECT payload FROM digest.deep_read_publications "
            "WHERE is_current=TRUE AND review_status='pass' ORDER BY id"
        )
        topics = []
        for row in rows:
            payload = self._object(row.get("payload"))
            if public_deep_read(payload):
                topics.append(timeline_topic(payload) if full else timeline_index_topic(payload))
        topics.sort(key=lambda topic: (
            min((occurrence.get("date") for occurrence in topic.get("occurrences", [])
                 if occurrence.get("date")), default="9999-12-31"),
            topic["title"], topic["topic_key"],
        ))
        return {
            "schema_version": "deep_read_timeline.v1",
            "generated_at": utc_now(), "topic_count": len(topics),
            "time_policy": "occurred_on/occurred_at 仅表示事件发生时间；source_updated_at 是来源编辑时间；occurrences 是在榜记录；未知时间保持 null",
            "ordering": "events/occurrences: date ASC; topics: earliest appearance, then title",
            "topics": topics,
        }

    def export_timeline(self, directory: str | Path, *, full: bool = False) -> Path:
        """从同一批已通过记录重建完整发布包，容器重建后也不丢主题详情。"""
        root = Path(directory)
        full_timeline = self.timeline(full=True)
        for topic in full_timeline["topics"]:
            topic_key = topic["topic_key"]
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", topic_key):
                raise ValueError("invalid reviewed topic_key")
            atomic_write_json(root / f"{topic_key}.json", topic)
        timeline = full_timeline if full else {
            **full_timeline,
            "topics": [timeline_index_topic(topic) for topic in full_timeline["topics"]],
        }
        # 索引最后原子替换；中途失败时整包校验会拒绝新旧混发。
        path = root / "timeline.json"
        atomic_write_json(path, timeline)
        return path
