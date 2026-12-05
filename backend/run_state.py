"""Phase 1 run-state shadow writes; public JSON remains the serving path.

The PostgreSQL driver is imported only when shadow writes are explicitly enabled.
In-memory storage is for tests. Every production call goes through ShadowStateStore,
so a state error can never abort generation, upload, or mirror publication.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

CN_TZ = dt.timezone(dt.timedelta(hours=8))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MD5_RE = re.compile(r"^[0-9a-f]{32}$")


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def new_run_id() -> str:
    return str(uuid.uuid4())


def normalise_reason_code(value: Any) -> str | None:
    """数据库原因代码只允许小写字母、数字和下划线；详细原文另行保留。"""
    if value is None:
        return None
    code = re.sub(r"[^a-z0-9_]+", "_", str(value).lower()).strip("_")
    return code or None


def parse_timestamp(value: Any) -> tuple[str | None, str]:
    """Return an ISO timestamp and honest precision; never invent unknown time."""
    text = str(value or "").strip()
    if not text:
        return None, "unknown"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            parsed = dt.datetime.strptime(text, fmt).replace(tzinfo=CN_TZ)
            precision = "second" if fmt.endswith("%S") else "minute"
            return parsed.isoformat(), precision
        except ValueError:
            pass
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, "unknown"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CN_TZ)
    return parsed.isoformat(), "second"


@dataclass
class RefreshOutcome:
    """Structured result of one refresh, including a rejected candidate."""

    decision: str = "pending"
    reason_code: str | None = None
    reason_detail: str = ""
    candidate: dict | None = None
    old_candidate: dict | None = None
    old_coverage: int = 0
    new_coverage: int = 0
    old_ok_count: int = 0
    new_ok_count: int = 0
    old_hot_signature: list[str] = field(default_factory=list)
    new_hot_signature: list[str] = field(default_factory=list)
    cooldown_seconds: int | None = None
    error: str = ""

    def summary(self) -> dict:
        return {
            "decision": self.decision,
            "reason_code": normalise_reason_code(self.reason_code),
            "reason_detail": self.reason_detail,
            "old_coverage": self.old_coverage,
            "new_coverage": self.new_coverage,
            "old_ok_count": self.old_ok_count,
            "new_ok_count": self.new_ok_count,
            "old_hot_signature": list(self.old_hot_signature),
            "new_hot_signature": list(self.new_hot_signature),
            "candidate_sha256": sha256_json(self.candidate) if self.candidate is not None else None,
            "old_payload_sha256": sha256_json(self.old_candidate) if self.old_candidate is not None else None,
            "cooldown_seconds": self.cooldown_seconds,
            "error": self.error,
        }

    def candidate_record(self, candidate_type: str = "full") -> dict:
        candidate = self.candidate if isinstance(self.candidate, dict) else {
            "date": "", "source": "diagnostic", "items": [], "diagnostic_only": True,
        }
        old = self.old_candidate if isinstance(self.old_candidate, dict) else None
        generated_at, precision = parse_timestamp(candidate.get("generated_at"))
        old_generated_at, _ = parse_timestamp((old or {}).get("generated_at"))
        return {
            "brief_date": candidate.get("date") or (old or {}).get("date"),
            "candidate_type": candidate_type,
            "source": str(candidate.get("source") or "unknown"),
            "generated_at": generated_at,
            "generated_at_precision": precision,
            "source_archived_at": None,
            "payload": copy.deepcopy(candidate),
            "payload_object_key": None,
            "payload_sha256": sha256_json(candidate),
            "old_payload_sha256": sha256_json(old) if old is not None else None,
            "old_generated_at": old_generated_at,
            "old_coverage": self.old_coverage,
            "new_coverage": self.new_coverage,
            "old_ok_count": self.old_ok_count,
            "new_ok_count": self.new_ok_count,
            "old_hot_signature": list(self.old_hot_signature),
            "new_hot_signature": list(self.new_hot_signature),
            "guard_stats": copy.deepcopy(candidate.get("guard_stats") or {}),
            "decision": self.decision,
            "skip_reason_code": normalise_reason_code(self.reason_code),
            "skip_reason_detail": self.reason_detail or self.error,
            "cooldown_seconds": self.cooldown_seconds,
        }


def _report_value(report: dict, snake: str, camel: str, default=None):
    return report.get(snake, report.get(camel, default))


def _valid_date(value: Any) -> bool:
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        return False
    try:
        dt.date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _clean_error(value: Any, limit: int = 500) -> str:
    return str(value or "")[:limit]


def _event(stage: str, outcome: str, actor: str, **fields) -> dict:
    return {
        "pipeline_run_id": fields.get("pipeline_run_id"),
        "snapshot_id": fields.get("snapshot_id"),
        "stage": stage,
        "outcome": outcome,
        "reason_code": fields.get("reason_code"),
        "reason_detail": fields.get("reason_detail"),
        "actor": actor,
        "request_id": fields.get("request_id"),
        "details": fields.get("details") or {},
    }


class InMemoryStateStore:
    """Deterministic test double implementing the same observable contracts."""

    enabled = True
    backend_name = "memory"

    def __init__(self):
        self.runs: dict[str, dict] = {}
        self.candidates: list[dict] = []
        self.snapshots: list[dict] = []
        self.events: list[dict] = []
        self.mirrors: list[dict] = []

    def start_run(self, payload: dict) -> None:
        run_id = str(payload["run_id"])
        row = copy.deepcopy(payload)
        row.pop("run_id", None)
        row.update({
            "id": len(self.runs) + 1,
            "request_id": run_id,
            "status": "running",
            "final_outcome": "pending",
            "details": dict(payload.get("details") or {}),
            "created_at": utc_now(),
        })
        self.runs[run_id] = row

    def finish_run(self, run_id: str, updates: dict) -> None:
        row = self.runs[str(run_id)]
        incoming = copy.deepcopy(updates)
        details = incoming.pop("details", None)
        if details:
            row.setdefault("details", {}).update(details)
        row.update(incoming)
        row.setdefault("finished_at", utc_now())

    def record_candidate(self, run_id: str, record: dict) -> int:
        run = self.runs[str(run_id)]
        row = copy.deepcopy(record)
        row["pipeline_run_id"] = run["id"]
        row["brief_date"] = row.get("brief_date") or run.get("brief_date")
        if not _valid_date(row["brief_date"]):
            raise ValueError("candidate brief_date is required")
        if row["decision"] in ("rejected", "reused") and not row.get("skip_reason_code"):
            raise ValueError("rejected/reused candidates require a reason")
        row["id"] = len(self.candidates) + 1
        self.candidates.append(row)
        return row["id"]

    def _matching_candidate(self, run: dict, content_sha256: str) -> int | None:
        for candidate in reversed(self.candidates):
            if (candidate["pipeline_run_id"] == run["id"]
                    and candidate["payload_sha256"] == content_sha256):
                return candidate["id"]
        return None

    def record_publication(self, report: dict) -> dict:
        run_id = str(_report_value(report, "run_id", "runId", ""))
        run = self.runs.get(run_id)
        if run is None:
            return {"reported": False, "error": "unknown_run"}
        status = report.get("status")
        brief_date = _report_value(report, "brief_date", "briefDate")
        content_sha256 = _report_value(report, "content_sha256", "contentSha256", "")
        if status not in ("uploading", "uploaded", "failed"):
            raise ValueError("invalid publication status")
        if not _valid_date(brief_date) or not SHA256_RE.fullmatch(content_sha256):
            raise ValueError("valid briefDate and contentSha256 are required")
        generated_at = str(_report_value(report, "generated_at", "generatedAt", ""))
        uploaded = copy.deepcopy(report.get("uploaded") or [])
        snapshot = next((item for item in reversed(self.snapshots)
                         if item["pipeline_run_id"] == run["id"]
                         and item["content_sha256"] == content_sha256), None)
        if snapshot is None:
            snapshot = {
                "id": len(self.snapshots) + 1,
                "candidate_id": self._matching_candidate(run, content_sha256),
                "pipeline_run_id": run["id"],
                "publication_version": 1,
                "brief_date": brief_date,
                "status": "uploading",
                "content_sha256": content_sha256,
                "manifest": {"generated_at": generated_at, "uploaded": []},
                "is_current": False,
                "created_at": utc_now(),
                "uploaded_at": None,
                "verified_at": None,
                "superseded_at": None,
                "error": None,
            }
            self.snapshots.append(snapshot)
            self.events.append(_event(
                "upload", "started", "zhihu-digest-sync",
                pipeline_run_id=run["id"], snapshot_id=snapshot["id"], request_id=run_id,
                details={"brief_date": brief_date, "content_sha256": content_sha256},
            ))
        keys = {item.get("key"): item for item in snapshot["manifest"].get("uploaded", [])}
        keys.update({item.get("key"): item for item in uploaded if isinstance(item, dict)})
        snapshot["manifest"]["uploaded"] = [value for value in keys.values() if value.get("key")]
        if report.get("enrichment") is not None:
            snapshot["manifest"]["enrichment"] = copy.deepcopy(report["enrichment"])
        error = _clean_error(report.get("error"))
        snapshot["status"] = status
        snapshot["error"] = error or None
        if status == "uploaded":
            snapshot["uploaded_at"] = utc_now()
        file_info = report.get("file")
        if status != "failed":
            self.events.append(_event(
                "upload", "succeeded", "zhihu-digest-sync",
                pipeline_run_id=run["id"], snapshot_id=snapshot["id"], request_id=run_id,
                details={"complete": status == "uploaded", "file": copy.deepcopy(file_info),
                         "uploaded": uploaded},
            ))
        else:
            self.events.append(_event(
                "upload", "failed", "zhihu-digest-sync",
                pipeline_run_id=run["id"], snapshot_id=snapshot["id"], request_id=run_id,
                reason_code="upload_failed", reason_detail=error,
                details={"file": copy.deepcopy(file_info), "uploaded": uploaded},
            ))
        if status in ("uploaded", "failed"):
            self.finish_run(run_id, {
                "status": "succeeded",
                "final_outcome": "published" if status == "uploaded" else "failed",
                "skip_reason_code": None if status == "uploaded" else "upload_failed",
                "skip_reason_detail": None if status == "uploaded" else error,
                "error": error or None,
                "finished_at": utc_now(),
                "details": {"publication": {"status": status, "uploaded": uploaded}},
            })
        return {"reported": True, "snapshot_id": snapshot["id"], "status": status}

    def _find_mirror_snapshot(self, brief_date: str, generated_at: str) -> dict | None:
        if not (_valid_date(brief_date) and generated_at):
            return None
        return next((item for item in reversed(self.snapshots)
                     if item["brief_date"] == brief_date
                     and item.get("manifest", {}).get("generated_at") == generated_at
                     and item["status"] in ("uploaded", "verified")), None)

    def record_mirror(self, report: dict) -> dict:
        status = report.get("status")
        if status not in ("verified", "failed", "skipped"):
            raise ValueError("invalid mirror status")
        brief_date = str(_report_value(report, "brief_date", "briefDate", "") or "")
        generated_at = str(_report_value(report, "generated_at", "generatedAt", "") or "")
        target_url = str(_report_value(report, "target_url", "targetUrl", "") or "")
        expected_md5 = _report_value(report, "expected_md5", "dataMd5")
        actual_md5 = _report_value(report, "actual_md5", "actualMd5")
        checked_files = copy.deepcopy(report.get("checkedFiles") or report.get("checked_files") or [])
        data_file = next((item for item in checked_files if item.get("path") == "data.js"), {})
        actual_md5 = actual_md5 or data_file.get("actual_md5")
        expected_sha256 = report.get("expectedSha256") or data_file.get("expected_sha256")
        actual_sha256 = report.get("actualSha256") or data_file.get("actual_sha256")
        if expected_md5 is not None and not MD5_RE.fullmatch(str(expected_md5)):
            raise ValueError("invalid expected MD5")
        if actual_md5 is not None and not MD5_RE.fullmatch(str(actual_md5)):
            raise ValueError("invalid actual MD5")
        if status == "verified" and not (
                (expected_md5 and expected_md5 == actual_md5)
                or (expected_sha256 and expected_sha256 == actual_sha256)):
            raise ValueError("verified mirror requires matching observed hashes")
        snapshot = self._find_mirror_snapshot(brief_date, generated_at)
        snapshot_id = snapshot["id"] if snapshot else None
        run_id = None
        if snapshot is not None:
            run_id = next((key for key, run in self.runs.items()
                           if run["id"] == snapshot["pipeline_run_id"]), None)
        association = "matched" if snapshot is not None else "unmatched"
        details = copy.deepcopy(report.get("details") or {})
        details["association"] = {
            "status": association, "brief_date": brief_date or None,
            "generated_at": generated_at or None, "data_md5": expected_md5,
        }
        next_attempt = 1 + max((item["attempt_no"] for item in self.mirrors
                                if item["snapshot_id"] == snapshot_id
                                and item["target_url"] == target_url), default=0)
        row = {
            "id": len(self.mirrors) + 1,
            "snapshot_id": snapshot_id,
            "pipeline_run_id": snapshot["pipeline_run_id"] if snapshot else None,
            "target_url": target_url,
            "trigger_source": report.get("triggerSource") or report.get("trigger_source") or "unknown",
            "scheduled_for": report.get("scheduledFor") or report.get("scheduled_for"),
            "attempt_no": int(report.get("attemptNo") or report.get("attempt_no") or next_attempt),
            "status": status,
            "expected_sha256": expected_sha256,
            "actual_sha256": actual_sha256,
            "expected_md5": expected_md5,
            "actual_md5": actual_md5,
            "http_status": data_file.get("http_status"),
            "checked_files": checked_files,
            "file_count": len(checked_files),
            "details": details,
            "started_at": report.get("startedAt") or report.get("started_at") or utc_now(),
            "finished_at": report.get("finishedAt") or report.get("finished_at") or utc_now(),
            "error": _clean_error(report.get("error")) or None,
        }
        self.mirrors.append(row)
        outcome = "succeeded" if status == "verified" else status
        self.events.append(_event(
            "mirror_verify", outcome, "zhihu-digest-mirror-sync",
            pipeline_run_id=row["pipeline_run_id"], snapshot_id=row["snapshot_id"],
            request_id=run_id, reason_code=None if status == "verified" else "mirror_mismatch",
            reason_detail=row["error"], details=details,
        ))
        if snapshot is not None and status == "verified":
            now = utc_now()
            superseded = []
            for other in self.snapshots:
                if other["id"] != snapshot["id"] and other["is_current"]:
                    other["is_current"] = False
                    other["superseded_at"] = now
                    superseded.append(other["id"])
            snapshot["status"] = "verified"
            snapshot["verified_at"] = now
            snapshot["origin_data_md5"] = actual_md5
            snapshot["is_current"] = True
            self.events.append(_event(
                "current_pointer", "succeeded", "zhihu-digest-mirror-sync",
                pipeline_run_id=row["pipeline_run_id"], snapshot_id=snapshot["id"],
                request_id=run_id, details={"previous_current_replaced": bool(superseded),
                                            "superseded_snapshot_ids": superseded},
            ))
        elif snapshot is not None and status == "failed" and not snapshot["is_current"]:
            snapshot["status"] = "failed"
            snapshot["error"] = row["error"]
        return {"reported": True, "associated": snapshot is not None,
                "mirror_id": row["id"], "snapshot_id": row["snapshot_id"]}


class PostgresStateStore:
    """Small psycopg 3 adapter. Construction never imports the driver or connects.

    与 cloudrun_sql.CloudRunSqlTransport 一致：惰性、有界连接池 + 连接/语句/锁超时，
    避免长时间运行进程持有失效连接且避免慢查询拖垮定时任务。连接上下文在干净退出
    时提交、异常时回滚，保持原有的多语句原子性。
    """

    enabled = True
    backend_name = "postgresql"

    def __init__(self, database_url: str, connect_timeout: int = 5):
        self.database_url = database_url
        self.connect_timeout = max(1, int(connect_timeout))
        self._pool = None
        self._pool_lock = threading.Lock()

    def _get_pool(self):
        if self._pool is None:
            with self._pool_lock:
                if self._pool is None:
                    from psycopg_pool import ConnectionPool
                    self._pool = ConnectionPool(
                        self.database_url,
                        min_size=0,
                        max_size=2,
                        timeout=self.connect_timeout,
                        kwargs={
                            "connect_timeout": self.connect_timeout,
                            "application_name": "zhihu-hot-digest-state",
                            "options": "-c statement_timeout=10000 -c lock_timeout=3000",
                        },
                    )
        return self._pool

    def _connect(self):
        return self._get_pool().connection()

    @staticmethod
    def _json(value):
        from psycopg.types.json import Jsonb
        return Jsonb(value)

    def start_run(self, payload: dict) -> None:
        columns = [
            "trigger_source", "mode", "brief_date", "scheduled_for", "started_at",
            "request_id", "quota_before", "details", "service_version", "code_revision",
        ]
        values = [payload.get(name) for name in columns]
        values[columns.index("request_id")] = payload["run_id"]
        for name in ("quota_before", "details"):
            values[columns.index(name)] = self._json(payload.get(name) or {})
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM digest.pipeline_runs WHERE request_id=%s", (payload["run_id"],))
            if cur.fetchone():
                return
            cur.execute(
                f"INSERT INTO digest.pipeline_runs ({','.join(columns)},status,final_outcome) "
                "VALUES (" + ",".join(["%s"] * len(columns)) + ",'running','pending')", values,
            )

    def finish_run(self, run_id: str, updates: dict) -> None:
        allowed = {
            "status", "final_outcome", "finished_at", "job_finished_at_raw",
            "skip_reason_code", "skip_reason_detail", "error", "quota_after",
        }
        assignments, values = [], []
        for name in allowed:
            if name in updates:
                assignments.append(f"{name}=%s")
                value = updates[name]
                values.append(self._json(value or {}) if name == "quota_after" else value)
        with self._connect() as conn, conn.cursor() as cur:
            if updates.get("details"):
                assignments.append("details=details||%s::jsonb")
                values.append(json.dumps(updates["details"], ensure_ascii=False))
            if not assignments:
                return
            values.append(run_id)
            cur.execute(f"UPDATE digest.pipeline_runs SET {','.join(assignments)} WHERE request_id=%s", values)

    def record_crawl(self, payload: dict) -> dict:
        items = payload.get("items") or []
        columns = [
            "brief_date", "source", "status", "captured_at", "capture_time_precision",
            "payload_kind", "raw_payload", "raw_payload_sha256", "request_id",
        ]
        values = [payload.get(name) for name in columns]
        values[columns.index("request_id")] = payload.get("request_id") or uuid.uuid4().hex
        values[columns.index("raw_payload")] = self._json(payload.get("raw_payload") or {})
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO digest.crawl_runs ({','.join(columns)}) "
                "VALUES (" + ",".join(["%s"] * len(columns)) + ") RETURNING id",
                values,
            )
            crawl_run_id = int(cur.fetchone()[0])
            for item in items:
                cur.execute(
                    "INSERT INTO digest.raw_hot_items "
                    "(crawl_run_id,position,rank,rank_source,title,question_url,question_id,"
                    "payload_kind,payload,payload_sha256,missing_fields) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    [crawl_run_id, item["position"], item.get("rank"),
                     item.get("rank_source") or "position", item["title"],
                     item.get("question_url"), item.get("question_id"),
                     item.get("payload_kind") or "hot_item",
                     self._json(item.get("payload") or {}), item["payload_sha256"],
                     self._json(item.get("missing_fields") or [])],
                )
        return {"crawl_run_id": crawl_run_id, "items": len(items)}

    def record_candidate(self, run_id: str, record: dict) -> int:
        columns = [
            "pipeline_run_id", "crawl_run_id", "brief_date", "candidate_type", "source",
            "generated_at", "generated_at_precision", "source_archived_at", "payload",
            "payload_object_key", "payload_sha256", "old_payload_sha256", "old_generated_at",
            "old_coverage", "new_coverage", "old_ok_count", "new_ok_count",
            "old_hot_signature", "new_hot_signature", "guard_stats", "decision",
            "skip_reason_code", "skip_reason_detail", "cooldown_seconds",
        ]
        json_columns = {"payload", "old_hot_signature", "new_hot_signature", "guard_stats"}
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id,brief_date FROM digest.pipeline_runs WHERE request_id=%s", (run_id,))
            found = cur.fetchone()
            if not found:
                raise ValueError("unknown_run")
            row = dict(record)
            row["pipeline_run_id"] = found[0]
            row["brief_date"] = row.get("brief_date") or found[1]
            if not _valid_date(str(row["brief_date"])):
                raise ValueError("candidate brief_date is required")
            values = [self._json(row.get(name)) if name in json_columns else row.get(name)
                      for name in columns]
            cur.execute(
                f"INSERT INTO digest.generation_candidates ({','.join(columns)}) "
                "VALUES (" + ",".join(["%s"] * len(columns)) + ") RETURNING id", values,
            )
            return int(cur.fetchone()[0])

    def _insert_event(self, cur, event: dict) -> None:
        columns = ["pipeline_run_id", "snapshot_id", "stage", "outcome", "reason_code",
                   "reason_detail", "actor", "request_id", "details"]
        values = [self._json(event.get(name) or {}) if name == "details" else event.get(name)
                  for name in columns]
        cur.execute(
            f"INSERT INTO digest.publication_events ({','.join(columns)}) VALUES "
            "(" + ",".join(["%s"] * len(columns)) + ")", values,
        )

    def record_publication(self, report: dict) -> dict:
        run_id = str(_report_value(report, "run_id", "runId", ""))
        status = report.get("status")
        brief_date = _report_value(report, "brief_date", "briefDate")
        content_sha256 = str(_report_value(report, "content_sha256", "contentSha256", ""))
        generated_at = str(_report_value(report, "generated_at", "generatedAt", ""))
        if status not in ("uploading", "uploaded", "failed"):
            raise ValueError("invalid publication status")
        if not _valid_date(brief_date) or not SHA256_RE.fullmatch(content_sha256):
            raise ValueError("valid briefDate and contentSha256 are required")
        uploaded = copy.deepcopy(report.get("uploaded") or [])
        error = _clean_error(report.get("error"))
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM digest.pipeline_runs WHERE request_id=%s FOR UPDATE", (run_id,))
            found = cur.fetchone()
            if not found:
                return {"reported": False, "error": "unknown_run"}
            pipeline_id = int(found[0])
            cur.execute(
                "SELECT id,manifest FROM digest.publish_snapshots "
                "WHERE pipeline_run_id=%s AND content_sha256=%s ORDER BY id DESC LIMIT 1 FOR UPDATE",
                (pipeline_id, content_sha256),
            )
            existing = cur.fetchone()
            if existing:
                snapshot_id, manifest = int(existing[0]), dict(existing[1] or {})
            else:
                candidate_id = None
                cur.execute(
                    "SELECT id FROM digest.generation_candidates "
                    "WHERE pipeline_run_id=%s AND payload_sha256=%s ORDER BY id DESC LIMIT 1",
                    (pipeline_id, content_sha256),
                )
                candidate = cur.fetchone()
                if candidate:
                    candidate_id = int(candidate[0])
                manifest = {"generated_at": generated_at, "uploaded": []}
                cur.execute(
                    "INSERT INTO digest.publish_snapshots "
                    "(candidate_id,pipeline_run_id,brief_date,status,content_sha256,manifest) "
                    "VALUES (%s,%s,%s,'uploading',%s,%s) RETURNING id",
                    (candidate_id, pipeline_id, brief_date, content_sha256, self._json(manifest)),
                )
                snapshot_id = int(cur.fetchone()[0])
                self._insert_event(cur, _event(
                    "upload", "started", "zhihu-digest-sync", pipeline_run_id=pipeline_id,
                    snapshot_id=snapshot_id, request_id=run_id,
                    details={"brief_date": brief_date, "content_sha256": content_sha256},
                ))
            keys = {item.get("key"): item for item in manifest.get("uploaded", [])
                    if isinstance(item, dict)}
            keys.update({item.get("key"): item for item in uploaded if isinstance(item, dict)})
            manifest["uploaded"] = [value for value in keys.values() if value.get("key")]
            if report.get("enrichment") is not None:
                manifest["enrichment"] = copy.deepcopy(report["enrichment"])
            cur.execute(
                "UPDATE digest.publish_snapshots SET status=%s,manifest=%s,error=%s,"
                "uploaded_at=CASE WHEN %s='uploaded' THEN now() ELSE uploaded_at END WHERE id=%s",
                (status, self._json(manifest), error or None, status, snapshot_id),
            )
            event = _event(
                "upload", "failed" if status == "failed" else "succeeded", "zhihu-digest-sync",
                pipeline_run_id=pipeline_id, snapshot_id=snapshot_id, request_id=run_id,
                reason_code="upload_failed" if status == "failed" else None,
                reason_detail=error or None,
                details={"complete": status == "uploaded", "file": copy.deepcopy(report.get("file")),
                         "uploaded": uploaded},
            )
            self._insert_event(cur, event)
            if status in ("uploaded", "failed"):
                cur.execute(
                    "UPDATE digest.pipeline_runs SET status='succeeded',final_outcome=%s,"
                    "skip_reason_code=%s,skip_reason_detail=%s,error=%s,finished_at=now(),"
                    "details=details||%s::jsonb WHERE id=%s",
                    ("published" if status == "uploaded" else "failed",
                     None if status == "uploaded" else "upload_failed", error or None,
                     error or None, json.dumps({"publication": {"status": status, "uploaded": uploaded}},
                                                ensure_ascii=False), pipeline_id),
                )
            return {"reported": True, "snapshot_id": snapshot_id, "status": status}

    def record_mirror(self, report: dict) -> dict:
        status = report.get("status")
        if status not in ("verified", "failed", "skipped"):
            raise ValueError("invalid mirror status")
        brief_date = str(_report_value(report, "brief_date", "briefDate", "") or "")
        generated_at = str(_report_value(report, "generated_at", "generatedAt", "") or "")
        target_url = str(_report_value(report, "target_url", "targetUrl", "") or "")
        expected_md5 = _report_value(report, "expected_md5", "dataMd5")
        actual_md5 = _report_value(report, "actual_md5", "actualMd5")
        checked_files = copy.deepcopy(report.get("checkedFiles") or report.get("checked_files") or [])
        data_file = next((item for item in checked_files if item.get("path") == "data.js"), {})
        actual_md5 = actual_md5 or data_file.get("actual_md5")
        expected_sha256 = report.get("expectedSha256") or data_file.get("expected_sha256")
        actual_sha256 = report.get("actualSha256") or data_file.get("actual_sha256")
        if status == "verified" and not (
                (expected_md5 and expected_md5 == actual_md5)
                or (expected_sha256 and expected_sha256 == actual_sha256)):
            raise ValueError("verified mirror requires matching observed hashes")
        details = copy.deepcopy(report.get("details") or {})
        with self._connect() as conn, conn.cursor() as cur:
            snapshot_id = pipeline_id = run_id = None
            if _valid_date(brief_date) and generated_at:
                cur.execute(
                    "SELECT id,pipeline_run_id FROM digest.publish_snapshots "
                    "WHERE brief_date=%s AND manifest->>'generated_at'=%s "
                    "AND status IN ('uploaded','verified') ORDER BY id DESC LIMIT 1",
                    (brief_date, generated_at),
                )
                found = cur.fetchone()
                if found:
                    snapshot_id = int(found[0])
                    pipeline_id = found[1]
                    if pipeline_id is not None:
                        cur.execute("SELECT request_id FROM digest.pipeline_runs WHERE id=%s", (pipeline_id,))
                        run_row = cur.fetchone()
                        run_id = run_row[0] if run_row else None
            details["association"] = {
                "status": "matched" if snapshot_id else "unmatched",
                "brief_date": brief_date or None, "generated_at": generated_at or None,
                "data_md5": expected_md5,
            }
            cur.execute(
                "SELECT COALESCE(MAX(attempt_no),0)+1 FROM digest.mirror_verifications "
                "WHERE snapshot_id IS NOT DISTINCT FROM %s AND target_url=%s",
                (snapshot_id, target_url),
            )
            next_attempt = cur.fetchone()[0]
            attempt_no = int(report.get("attemptNo") or report.get("attempt_no") or next_attempt)
            cur.execute(
                "INSERT INTO digest.mirror_verifications "
                "(snapshot_id,pipeline_run_id,target_url,trigger_source,scheduled_for,attempt_no,status,"
                "expected_sha256,actual_sha256,expected_md5,actual_md5,http_status,checked_files,"
                "file_count,details,started_at,finished_at,error) VALUES "
                "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (snapshot_id, pipeline_id, target_url,
                 report.get("triggerSource") or report.get("trigger_source") or "unknown",
                 report.get("scheduledFor") or report.get("scheduled_for"), attempt_no, status,
                 expected_sha256, actual_sha256, expected_md5, actual_md5,
                 data_file.get("http_status"), self._json(checked_files), len(checked_files),
                 self._json(details), report.get("startedAt") or report.get("started_at") or utc_now(),
                 report.get("finishedAt") or report.get("finished_at") or utc_now(),
                 _clean_error(report.get("error")) or None),
            )
            mirror_id = int(cur.fetchone()[0])
            error = _clean_error(report.get("error"))
            self._insert_event(cur, _event(
                "mirror_verify", "succeeded" if status == "verified" else status,
                "zhihu-digest-mirror-sync", pipeline_run_id=pipeline_id, snapshot_id=snapshot_id,
                request_id=run_id, reason_code=None if status == "verified" else "mirror_mismatch",
                reason_detail=error or None, details=details,
            ))
            if snapshot_id and status == "verified":
                cur.execute(
                    "UPDATE digest.publish_snapshots SET is_current=FALSE,superseded_at=now() "
                    "WHERE is_current=TRUE AND id<>%s", (snapshot_id,),
                )
                cur.execute(
                    "UPDATE digest.publish_snapshots SET status='verified',is_current=TRUE,"
                    "verified_at=now(),origin_data_md5=%s WHERE id=%s", (actual_md5, snapshot_id),
                )
                self._insert_event(cur, _event(
                    "current_pointer", "succeeded", "zhihu-digest-mirror-sync",
                    pipeline_run_id=pipeline_id, snapshot_id=snapshot_id, request_id=run_id,
                    details={"verified_mirror_id": mirror_id},
                ))
            elif snapshot_id and status == "failed":
                cur.execute(
                    "UPDATE digest.publish_snapshots SET status='failed',error=%s "
                    "WHERE id=%s AND is_current=FALSE", (error or None, snapshot_id),
                )
            return {"reported": True, "associated": snapshot_id is not None,
                    "mirror_id": mirror_id, "snapshot_id": snapshot_id}


class ShadowStateStore:
    """Fail-open facade: return diagnostics for reports, never raise to business code."""

    def __init__(self, backend=None, log=None, secret: str = ""):
        self.backend = backend
        self.log = log or (lambda message: None)
        self.secret = secret
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return self.backend is not None

    @property
    def backend_name(self) -> str:
        return self.backend.backend_name if self.backend is not None else "disabled"

    def _safe_error(self, exc: Exception) -> str:
        message = str(exc)
        if self.secret:
            message = message.replace(self.secret, "***")
            parsed = urlparse(self.secret)
            if parsed.password:
                message = message.replace(parsed.password, "***")
        self.last_error = _clean_error(message, 300)
        return self.last_error

    def _call(self, method: str, *args):
        if self.backend is None:
            if method in ("record_publication", "record_mirror"):
                return {"reported": False, "error": "state_shadow_disabled"}
            return None
        try:
            return getattr(self.backend, method)(*args)
        except Exception as exc:
            error = self._safe_error(exc)
            self.log(f"数据库影子写入已隔离（{method}）：{error}")
            if method in ("record_publication", "record_mirror"):
                return {"reported": False, "error": error}
            return None

    def start_run(self, payload: dict) -> None:
        return self._call("start_run", payload)

    def finish_run(self, run_id: str, updates: dict) -> None:
        return self._call("finish_run", run_id, updates)

    def record_candidate(self, run_id: str, record: dict) -> int | None:
        return self._call("record_candidate", run_id, record)

    def record_crawl(self, payload: dict):
        return self._call("record_crawl", payload)

    def record_publication(self, report: dict) -> dict:
        return self._call("record_publication", report)

    def record_mirror(self, report: dict) -> dict:
        return self._call("record_mirror", report)


def build_state_store(environ=None, log=None, cloudbase_transport=None) -> ShadowStateStore:
    env = os.environ if environ is None else environ
    enabled = str(env.get("DIGEST_STATE_ENABLED", "0")).strip().lower() in ("1", "true", "yes", "on")
    database_url = str(env.get("DIGEST_DATABASE_URL", "")).strip()
    backend = None
    if enabled and cloudbase_transport is not None:
        # Transport injection keeps runtime credentials outside this repository.
        # Local MCP acceptance explicitly supplies its test-only transport.
        from .cloudbase_state import CloudBaseStateStore
        backend = CloudBaseStateStore(cloudbase_transport)
    elif enabled and not database_url and str(env.get("CLOUDBASE_APIKEY", "")).strip():
        try:
            from .cloudbase_rdb import CloudBaseRdbTransport
            from .cloudbase_state import CloudBaseStateStore
            backend = CloudBaseStateStore(CloudBaseRdbTransport())
        except Exception as exc:
            if log:
                log(f"CloudBase RPC 初始化失败，影子写入保持关闭：{type(exc).__name__}: {exc}"[:400])
    elif enabled and database_url:
        try:
            timeout = int(env.get("DIGEST_DB_CONNECT_TIMEOUT", "5"))
        except (TypeError, ValueError):
            timeout = 5
        backend = PostgresStateStore(database_url, timeout)
    elif enabled and log:
        log("DIGEST_STATE_ENABLED=1 但未配置可用的数据库传输，数据库影子写入保持关闭")
    # 脱敏密钥：PostgreSQL 连接串或 CloudBase API Key 都可能出现在错误消息里。
    secret = database_url or str(env.get("CLOUDBASE_APIKEY", "")).strip()
    return ShadowStateStore(backend, log=log, secret=secret)
