"""CloudBase SQL transport adapter for the existing Phase 1 shadow-state contract.

The public JSON serving path does not depend on this module.  A transport must
provide ``query(rendered_sql) -> list[dict]`` and ``execute(transaction_sql)``.
The latter must execute the whole BEGIN/COMMIT script atomically or raise.

This module deliberately contains no CloudRun credential or subprocess logic.
The local MCP transport used for test-instance acceptance lives under verification/.
"""
from __future__ import annotations

import copy
import json
import math
import re
import uuid
from typing import Any, Protocol

from .run_state import (
    MD5_RE, SHA256_RE, _clean_error, _event, _report_value, _valid_date, utc_now,
)


class CloudBaseSqlTransport(Protocol):
    def query(self, sql: str) -> list[dict]: ...

    def execute(self, sql: str) -> None: ...


def sql_literal(value: Any) -> str:
    """Encode a value as a PostgreSQL literal; never accept SQL identifiers."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite floats cannot be SQL literals")
        return repr(value)
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        suffix = "::jsonb"
    elif isinstance(value, str):
        suffix = ""
    else:
        raise TypeError(f"unsupported SQL value: {type(value).__name__}")
    if "\x00" in value:
        raise ValueError("NUL is not valid in PostgreSQL text")
    return "'" + value.replace("'", "''") + "'" + suffix


def render_sql(template: str, params: tuple | list = ()) -> str:
    """Render only fixed SQL templates with %s value placeholders."""
    parts = template.split("%s")
    if len(parts) != len(params) + 1:
        raise ValueError("SQL placeholder count mismatch")
    rendered = parts[0]
    for value, suffix in zip(params, parts[1:]):
        rendered += sql_literal(value) + suffix
    return rendered


class CloudBaseStateStore:
    """State-store implementation for CloudBase's PostgreSQL management channel."""

    enabled = True
    backend_name = "cloudbase-postgresql"

    def __init__(self, transport: CloudBaseSqlTransport):
        self.transport = transport

    def _query(self, template: str, params: tuple | list = ()) -> list[dict]:
        rows = self.transport.query(render_sql(template, params))
        if not isinstance(rows, list):
            raise RuntimeError("CloudBase query transport returned a non-list result")
        return rows

    def _write(self, statements: list[str]) -> None:
        if not statements:
            return
        if hasattr(self.transport, "execute_statements"):
            self.transport.execute_statements(statements)
            return
        self.transport.execute("BEGIN;" + "".join(
            statement.rstrip().rstrip(";") + ";" for statement in statements
        ) + "COMMIT;")

    @staticmethod
    def _one(rows: list[dict]) -> dict | None:
        return rows[0] if rows else None

    def start_run(self, payload: dict) -> None:
        columns = (
            "trigger_source", "mode", "brief_date", "scheduled_for", "started_at",
            "request_id", "quota_before", "details", "service_version", "code_revision",
        )
        values = [payload.get(name) for name in columns]
        values[columns.index("request_id")] = payload["run_id"]
        for name in ("quota_before", "details"):
            values[columns.index(name)] = payload.get(name) or {}
        self._write([render_sql(
            f"INSERT INTO digest.pipeline_runs ({','.join(columns)},status,final_outcome) "
            "VALUES (" + ",".join(["%s"] * len(columns)) + ",'running','pending') "
            "ON CONFLICT DO NOTHING", values,
        )])

    def record_crawl(self, payload: dict) -> dict:
        """热榜原始响应归档：crawl_runs 头 + raw_hot_items 明细，一次事务写入。"""
        items = payload.get("items") or []
        request_id = str(payload.get("request_id") or uuid.uuid4())
        statements = [render_sql(
            "INSERT INTO digest.crawl_runs "
            "(brief_date,source,status,captured_at,capture_time_precision,"
            "payload_kind,raw_payload,raw_payload_sha256,request_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            [payload.get("brief_date"), payload.get("source") or "live",
             payload.get("status") or "success", payload.get("captured_at"),
             payload.get("capture_time_precision") or "unknown",
             payload.get("payload_kind") or "hot_list_response",
             payload.get("raw_payload") or {}, payload["raw_payload_sha256"],
             request_id],
        )]
        for item in items:
            statements.append(render_sql(
                "INSERT INTO digest.raw_hot_items "
                "(crawl_run_id,position,rank,rank_source,title,question_url,question_id,"
                "payload_kind,payload,payload_sha256,missing_fields) "
                "SELECT id,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s FROM digest.crawl_runs "
                "WHERE request_id=%s",
                [item["position"], item.get("rank"), item.get("rank_source") or "position",
                 item["title"], item.get("question_url"), item.get("question_id"),
                 item.get("payload_kind") or "hot_item", item.get("payload") or {},
                 item["payload_sha256"], item.get("missing_fields") or [], request_id],
            ))
        self._write(statements)
        row = self._one(self._query(
            "SELECT id FROM digest.crawl_runs WHERE request_id=%s", (request_id,),
        ))
        return {"crawl_run_id": int(row["id"]) if row else None, "items": len(items)}

    def finish_run(self, run_id: str, updates: dict) -> None:
        allowed = (
            "status", "final_outcome", "finished_at", "job_finished_at_raw",
            "skip_reason_code", "skip_reason_detail", "error", "quota_after",
        )
        assignments, values = [], []
        for name in allowed:
            if name in updates:
                assignments.append(f"{name}=%s")
                values.append(updates[name] or {} if name == "quota_after" else updates[name])
        if updates.get("details"):
            assignments.append("details=COALESCE(details,'{}'::jsonb)||%s")
            values.append(updates["details"])
        if not assignments:
            return
        values.append(run_id)
        self._write([render_sql(
            f"UPDATE digest.pipeline_runs SET {','.join(assignments)} WHERE request_id=%s",
            values,
        )])

    def record_candidate(self, run_id: str, record: dict) -> int:
        found = self._one(self._query(
            "SELECT id,brief_date FROM digest.pipeline_runs WHERE request_id=%s", (run_id,),
        ))
        if not found:
            raise ValueError("unknown_run")
        row = copy.deepcopy(record)
        row["pipeline_run_id"] = int(found["id"])
        row["brief_date"] = row.get("brief_date") or found.get("brief_date")
        if not _valid_date(str(row["brief_date"])):
            raise ValueError("candidate brief_date is required")
        if row.get("decision") in ("rejected", "reused") and not row.get("skip_reason_code"):
            raise ValueError("rejected/reused candidates require a reason")
        columns = (
            "pipeline_run_id", "crawl_run_id", "brief_date", "candidate_type", "source",
            "generated_at", "generated_at_precision", "source_archived_at", "payload",
            "payload_object_key", "payload_sha256", "old_payload_sha256", "old_generated_at",
            "old_coverage", "new_coverage", "old_ok_count", "new_ok_count",
            "old_hot_signature", "new_hot_signature", "guard_stats", "decision",
            "skip_reason_code", "skip_reason_detail", "cooldown_seconds",
        )
        self._write([render_sql(
            f"INSERT INTO digest.generation_candidates ({','.join(columns)}) VALUES ("
            + ",".join(["%s"] * len(columns)) + ")",
            [row.get(name) for name in columns],
        )])
        inserted = self._one(self._query(
            "SELECT id FROM digest.generation_candidates "
            "WHERE pipeline_run_id=%s AND payload_sha256=%s ORDER BY id DESC LIMIT 1",
            (row["pipeline_run_id"], row["payload_sha256"]),
        ))
        if not inserted:
            raise RuntimeError("candidate insert was not readable")
        return int(inserted["id"])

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
        found = self._one(self._query(
            "SELECT id FROM digest.pipeline_runs WHERE request_id=%s", (run_id,),
        ))
        if not found:
            return {"reported": False, "error": "unknown_run"}
        pipeline_id = int(found["id"])
        snapshot_sql = (
            "SELECT id FROM digest.publish_snapshots WHERE pipeline_run_id="
            + str(pipeline_id) + " AND content_sha256=" + sql_literal(content_sha256)
            + " ORDER BY id DESC LIMIT 1"
        )
        existing = self._one(self._query(
            "SELECT id,manifest FROM digest.publish_snapshots "
            "WHERE pipeline_run_id=%s AND content_sha256=%s ORDER BY id DESC LIMIT 1",
            (pipeline_id, content_sha256),
        ))
        manifest = copy.deepcopy((existing or {}).get("manifest") or {})
        if isinstance(manifest, str):
            manifest = json.loads(manifest)
        manifest.setdefault("generated_at", generated_at)
        uploaded = copy.deepcopy(report.get("uploaded") or [])
        keys = {item.get("key"): item for item in manifest.get("uploaded", [])
                if isinstance(item, dict)}
        keys.update({item.get("key"): item for item in uploaded if isinstance(item, dict)})
        manifest["uploaded"] = [value for value in keys.values() if value.get("key")]
        if report.get("enrichment") is not None:
            manifest["enrichment"] = copy.deepcopy(report["enrichment"])
        error = _clean_error(report.get("error"))
        insert_values = [pipeline_id, brief_date, content_sha256,
                         {"generated_at": generated_at, "uploaded": []}]
        statements = [
            f"SELECT id FROM digest.pipeline_runs WHERE id={pipeline_id} FOR UPDATE",
            render_sql(
                "INSERT INTO digest.publish_snapshots "
                "(candidate_id,pipeline_run_id,brief_date,status,content_sha256,manifest) "
                "SELECT (SELECT id FROM digest.generation_candidates "
                "WHERE pipeline_run_id=%s AND payload_sha256=%s ORDER BY id DESC LIMIT 1),"
                "%s,%s,'uploading',%s,%s WHERE NOT EXISTS ("
                + snapshot_sql + ")",
                [pipeline_id, content_sha256] + insert_values,
            ),
            render_sql(
                "INSERT INTO digest.publication_events "
                "(pipeline_run_id,snapshot_id,stage,outcome,actor,request_id,details) "
                "SELECT %s,(" + snapshot_sql + "),'upload','started','zhihu-digest-sync',%s,%s "
                "WHERE NOT EXISTS (SELECT 1 FROM digest.publication_events "
                "WHERE snapshot_id=(" + snapshot_sql + ") "
                "AND stage='upload' AND outcome='started')",
                [pipeline_id, run_id, {"brief_date": brief_date, "content_sha256": content_sha256}],
            ),
            render_sql(
                "UPDATE digest.publish_snapshots SET status=%s,manifest=%s,error=%s,"
                "uploaded_at=CASE WHEN %s='uploaded' THEN now() ELSE uploaded_at END "
                "WHERE id=(" + snapshot_sql + ")",
                [status, manifest, error or None, status],
            ),
        ]
        event = _event(
            "upload", "failed" if status == "failed" else "succeeded", "zhihu-digest-sync",
            pipeline_run_id=pipeline_id, snapshot_id=None, request_id=run_id,
            reason_code="upload_failed" if status == "failed" else None,
            reason_detail=error or None,
            details={"complete": status == "uploaded", "file": copy.deepcopy(report.get("file")),
                     "uploaded": uploaded},
        )
        statements.append(render_sql(
            "INSERT INTO digest.publication_events "
            "(pipeline_run_id,snapshot_id,stage,outcome,reason_code,reason_detail,actor,request_id,details) "
            "SELECT %s,(" + snapshot_sql + "),%s,%s,%s,%s,%s,%s,%s",
            [pipeline_id, event["stage"], event["outcome"], event["reason_code"],
             event["reason_detail"], event["actor"], run_id, event["details"]],
        ))
        if status in ("uploaded", "failed"):
            statements.append(render_sql(
                "UPDATE digest.pipeline_runs SET status='succeeded',"
                "final_outcome=CASE WHEN %s='failed' THEN 'failed' "
                "WHEN COALESCE(skip_reason_code,'')<>'' THEN 'reused' "
                "ELSE 'published' END,"
                "skip_reason_code=CASE WHEN %s='failed' THEN 'upload_failed' "
                "ELSE skip_reason_code END,"
                "skip_reason_detail=CASE WHEN %s='failed' THEN %s "
                "ELSE skip_reason_detail END,"
                "error=%s,finished_at=now(),"
                "details=COALESCE(details,'{}'::jsonb)||%s WHERE id=%s",
                [status, status, status, error or None, error or None,
                 {"publication": {"status": status, "uploaded": uploaded}}, pipeline_id],
            ))
        self._write(statements)
        snapshot = self._one(self.transport.query(snapshot_sql))
        if not snapshot:
            raise RuntimeError("publication snapshot was not readable")
        return {"reported": True, "snapshot_id": int(snapshot["id"]), "status": status}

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
        for value, pattern, label in (
            (expected_md5, MD5_RE, "expected MD5"), (actual_md5, MD5_RE, "actual MD5"),
            (expected_sha256, SHA256_RE, "expected SHA-256"),
            (actual_sha256, SHA256_RE, "actual SHA-256"),
        ):
            if value is not None and not pattern.fullmatch(str(value)):
                raise ValueError(f"invalid {label}")
        if status == "verified" and not (
                (expected_md5 and expected_md5 == actual_md5)
                or (expected_sha256 and expected_sha256 == actual_sha256)):
            raise ValueError("verified mirror requires matching observed hashes")
        snapshot_id = pipeline_id = run_id = None
        if _valid_date(brief_date) and generated_at:
            found = self._one(self._query(
                "SELECT ps.id,ps.pipeline_run_id,pr.request_id FROM digest.publish_snapshots ps "
                "LEFT JOIN digest.pipeline_runs pr ON pr.id=ps.pipeline_run_id "
                "WHERE ps.brief_date=%s AND ps.manifest->>'generated_at'=%s "
                "AND ps.status IN ('uploaded','verified') ORDER BY ps.id DESC LIMIT 1",
                (brief_date, generated_at),
            ))
            if found:
                snapshot_id = int(found["id"])
                pipeline_id = int(found["pipeline_run_id"]) if found.get("pipeline_run_id") else None
                run_id = found.get("request_id")
        details = copy.deepcopy(report.get("details") or {})
        operation_id = str(uuid.uuid4())
        details["association"] = {
            "status": "matched" if snapshot_id else "unmatched",
            "brief_date": brief_date or None, "generated_at": generated_at or None,
            "data_md5": expected_md5,
        }
        details["cloudbase_operation_id"] = operation_id
        attempt_row = self._one(self._query(
            "SELECT COALESCE(MAX(attempt_no),0)+1 AS next_attempt FROM digest.mirror_verifications "
            "WHERE snapshot_id IS NOT DISTINCT FROM %s AND target_url=%s",
            (snapshot_id, target_url),
        ))
        attempt_no = int(report.get("attemptNo") or report.get("attempt_no")
                         or (attempt_row or {}).get("next_attempt") or 1)
        scheduled_for = report.get("scheduledFor") or report.get("scheduled_for")
        started_at = report.get("startedAt") or report.get("started_at") or utc_now()
        finished_at = report.get("finishedAt") or report.get("finished_at") or utc_now()
        error = _clean_error(report.get("error"))
        columns = (
            "snapshot_id", "pipeline_run_id", "target_url", "trigger_source", "scheduled_for",
            "attempt_no", "status", "expected_sha256", "actual_sha256", "expected_md5",
            "actual_md5", "http_status", "checked_files", "file_count", "details",
            "started_at", "finished_at", "error",
        )
        values = [
            snapshot_id, pipeline_id, target_url,
            report.get("triggerSource") or report.get("trigger_source") or "unknown",
            scheduled_for, attempt_no, status, expected_sha256, actual_sha256,
            expected_md5, actual_md5, data_file.get("http_status"), checked_files,
            len(checked_files), details, started_at, finished_at, error or None,
        ]
        statements = [render_sql(
            f"INSERT INTO digest.mirror_verifications ({','.join(columns)}) VALUES ("
            + ",".join(["%s"] * len(columns)) + ")", values,
        )]
        event = _event(
            "mirror_verify", "succeeded" if status == "verified" else status,
            "zhihu-digest-mirror-sync", pipeline_run_id=pipeline_id, snapshot_id=snapshot_id,
            request_id=run_id, reason_code=None if status == "verified" else "mirror_mismatch",
            reason_detail=error or None, details=details,
        )
        statements.append(render_sql(
            "INSERT INTO digest.publication_events "
            "(pipeline_run_id,snapshot_id,stage,outcome,reason_code,reason_detail,actor,request_id,details) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            [pipeline_id, snapshot_id, event["stage"], event["outcome"], event["reason_code"],
             event["reason_detail"], event["actor"], run_id, event["details"]],
        ))
        if snapshot_id and status == "verified":
            statements.extend([
                f"UPDATE digest.publish_snapshots SET is_current=FALSE,superseded_at=now() "
                f"WHERE is_current=TRUE AND id<>{snapshot_id}",
                render_sql(
                    "UPDATE digest.publish_snapshots SET status='verified',is_current=TRUE,"
                    "verified_at=now(),origin_data_md5=%s WHERE id=%s", (actual_md5, snapshot_id),
                ),
                render_sql(
                    "INSERT INTO digest.publication_events "
                    "(pipeline_run_id,snapshot_id,stage,outcome,actor,request_id,details) "
                    "SELECT %s,%s,'current_pointer','succeeded','zhihu-digest-mirror-sync',%s,%s",
                    [pipeline_id, snapshot_id, run_id, {"operation_id": operation_id}],
                ),
            ])
        elif snapshot_id and status == "failed":
            statements.append(render_sql(
                "UPDATE digest.publish_snapshots SET status='failed',error=%s "
                "WHERE id=%s AND is_current=FALSE", (error or None, snapshot_id),
            ))
        self._write(statements)
        inserted = self._one(self._query(
            "SELECT id FROM digest.mirror_verifications WHERE details->>'cloudbase_operation_id'=%s",
            (operation_id,),
        ))
        if not inserted:
            raise RuntimeError("mirror verification was not readable")
        return {"reported": True, "associated": snapshot_id is not None,
                "mirror_id": int(inserted["id"]), "snapshot_id": snapshot_id}
