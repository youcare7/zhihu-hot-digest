#!/usr/bin/env python3
"""Plan or apply an idempotent import of existing daily archive JSON files.

Dry-run is the default and never imports psycopg or opens a network connection.
Historical archive time is preserved as source_archived_at; it is never
misrepresented as the original crawl or generation time.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_ARCHIVE = ROOT.parent / "data" / "archive"
CN = timezone(timedelta(hours=8))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
QUESTION_RE = re.compile(r"/question/(\d+)")
ARCHIVE_ITEM_FIELDS = (
    "punch", "lou", "vote", "quotes", "crosscheck", "gap_link",
    "item_generated_at", "heat",
)
JSON_COLUMNS = {
    "crawl_runs": {"raw_payload"},
    "raw_hot_items": {"payload", "missing_fields"},
    "pipeline_runs": {"quota_before", "quota_after", "details"},
    "generation_candidates": {
        "payload", "old_hot_signature", "new_hot_signature", "guard_stats",
    },
    "publish_snapshots": {"manifest"},
    "publication_events": {"details"},
}


def canonical_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_json(value) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def parse_cn_minute(value):
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=CN).isoformat()
        except ValueError:
            pass
    return None


def simulated(data: dict) -> bool:
    if data.get("source") == "demo" or "模拟" in str(data.get("generated_at") or ""):
        return True
    if "模拟数据" in str(data.get("notice") or ""):
        return True
    for item in data.get("items") or []:
        if "/question/mock-" in str(item.get("question_url") or ""):
            return True
    return False


def build_record(path: Path) -> dict:
    raw = path.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 不是 JSON 对象")
    brief_date = str(data.get("date") or "")
    if not DATE_RE.fullmatch(brief_date) or brief_date != path.stem:
        raise ValueError(f"{path.name} 日期与文件名不一致")
    items = data.get("items")
    if not isinstance(items, list):
        raise ValueError(f"{path.name} items 不是数组")
    source = str(data.get("source") or "unknown")
    is_demo = simulated(data)
    is_fallback = source == "fallback"
    is_curated = data.get("provenance") == "curated"
    payload_hash = sha256_json(data)
    import_key = f"archive:{brief_date}:{payload_hash}"
    raw_items = []
    for position, item in enumerate(items, 1):
        if not isinstance(item, dict) or not str(item.get("title") or "").strip():
            raise ValueError(f"{path.name} 第 {position} 条缺少标题")
        rank = item.get("rank")
        rank_valid = isinstance(rank, int) and not isinstance(rank, bool) and rank > 0
        url = str(item.get("question_url") or "").strip() or None
        match = QUESTION_RE.search(url or "")
        raw_items.append({
            "position": position,
            "rank": rank if rank_valid else position,
            "rank_source": "source" if rank_valid else "position",
            "title": str(item["title"]).strip(),
            "question_url": url,
            "question_id": match.group(1) if match else None,
            "payload_kind": "archive_item",
            "payload": item,
            "payload_sha256": sha256_json(item),
            "missing_fields": [name for name in ARCHIVE_ITEM_FIELDS if name not in item],
        })
    crawl_run = {
        "brief_date": brief_date,
        "source": "archive_import",
        "status": "imported",
        "captured_at": None,
        "capture_time_precision": "unknown",
        "is_demo": is_demo,
        "is_fallback": is_fallback,
        "is_curated": is_curated,
        "payload_kind": "archive_document",
        "raw_payload": data,
        "raw_payload_sha256": payload_hash,
        "raw_payload_object_key": None,
        "import_key": import_key,
        "request_id": None,
        "error": None,
    }
    pipeline_run = {
        "crawl_run_id": None,
        "trigger_source": "import",
        "mode": "import",
        "status": "imported",
        "final_outcome": "imported",
        "brief_date": brief_date,
        "scheduled_for": None,
        "started_at": None,
        "finished_at": None,
        "job_finished_at_raw": None,
        "service_version": None,
        "code_revision": "archive-backfill-v1",
        "request_id": None,
        "skip_reason_code": None,
        "skip_reason_detail": None,
        "error": None,
        "quota_before": {},
        "quota_after": {},
        "details": {
            "source_file": path.name,
            "source_file_sha256": hashlib.sha256(raw).hexdigest(),
            "historical_capture_time_known": False,
        },
    }
    candidate = {
        "pipeline_run_id": None,
        "crawl_run_id": None,
        "brief_date": brief_date,
        "candidate_type": "import",
        "source": source,
        "generated_at": None,
        "generated_at_precision": "unknown",
        "source_archived_at": parse_cn_minute(data.get("archived_at")),
        "payload": data,
        "payload_object_key": None,
        "payload_sha256": payload_hash,
        "old_payload_sha256": None,
        "old_generated_at": None,
        "old_coverage": None,
        "new_coverage": None,
        "old_ok_count": None,
        "new_ok_count": None,
        "old_hot_signature": [],
        "new_hot_signature": [],
        "guard_stats": {},
        "decision": "imported",
        "skip_reason_code": None,
        "skip_reason_detail": None,
        "cooldown_seconds": None,
    }
    snapshot = None
    if source in ("live", "cache"):
        snapshot = {
            "candidate_id": None,
            "pipeline_run_id": None,
            "publication_version": 1,
            "brief_date": brief_date,
            "status": "imported",
            "content_sha256": payload_hash,
            "manifest": {
                "imported": True,
                "source_file": path.name,
                "historical_mirror_verified": False,
                "publication_eligible": not (is_demo or is_fallback or is_curated),
                "known_archive_losses": list(ARCHIVE_ITEM_FIELDS),
            },
            "brief_object_key": None,
            "current_object_key": None,
            "weekly_object_key": None,
            "origin_data_md5": None,
            "is_current": False,
            "code_revision": "archive-backfill-v1",
            "uploaded_at": None,
            "verified_at": None,
            "superseded_at": None,
            "error": None,
        }
    event = {
        "pipeline_run_id": None,
        "snapshot_id": None,
        "stage": "import",
        "outcome": "succeeded",
        "reason_code": None,
        "reason_detail": "历史归档导入；未据此推断原始抓取、生成或镜像验证时间",
        "actor": "archive-backfill-v1",
        "request_id": None,
        "details": {"source_file": path.name},
    }
    return {
        "import_key": import_key,
        "crawl_run": crawl_run,
        "raw_items": raw_items,
        "pipeline_run": pipeline_run,
        "candidate": candidate,
        "snapshot": snapshot,
        "event": event,
    }


def build_plan(archive_dir: Path) -> dict:
    paths = sorted(archive_dir.glob("*.json"))
    if not paths:
        raise ValueError(f"没有找到归档 JSON：{archive_dir}")
    records = [build_record(path) for path in paths]
    dates = [record["crawl_run"]["brief_date"] for record in records]
    return {
        "format_version": 1,
        "mode": "dry_run_plan",
        "records": records,
        "summary": {
            "files": len(records),
            "items": sum(len(record["raw_items"]) for record in records),
            "curated": sum(record["crawl_run"]["is_curated"] for record in records),
            "demo": sum(record["crawl_run"]["is_demo"] for record in records),
            "fallback": sum(record["crawl_run"]["is_fallback"] for record in records),
            "snapshots": sum(record["snapshot"] is not None for record in records),
            "mirror_verifications": 0,
            "first_date": min(dates),
            "last_date": max(dates),
        },
    }


def insert_row(cursor, table: str, row: dict) -> int:
    from psycopg.types.json import Jsonb

    columns = list(row)
    json_columns = JSON_COLUMNS.get(table, set())
    values = [Jsonb(row[name]) if name in json_columns else row[name] for name in columns]
    sql = (
        f"INSERT INTO digest.{table} ({', '.join(columns)}) "
        f"VALUES ({', '.join(['%s'] * len(columns))}) RETURNING id"
    )
    cursor.execute(sql, values)
    return int(cursor.fetchone()[0])


def apply_plan(plan: dict, env_name: str) -> dict:
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError("真实回填需要 psycopg 3；生成回填计划不需要安装依赖") from exc
    url = os.environ.get(env_name, "").strip()
    if not url:
        raise RuntimeError(f"缺少环境变量 {env_name}")
    applied = 0
    skipped = 0
    with psycopg.connect(url) as conn, conn.cursor() as cursor:
        for record in plan["records"]:
            with conn.transaction():
                key = record["import_key"]
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
                cursor.execute("SELECT id FROM digest.crawl_runs WHERE import_key = %s", (key,))
                if cursor.fetchone():
                    skipped += 1
                    continue
                crawl = dict(record["crawl_run"])
                crawl_id = insert_row(cursor, "crawl_runs", crawl)
                for source_item in record["raw_items"]:
                    item = dict(source_item, crawl_run_id=crawl_id)
                    insert_row(cursor, "raw_hot_items", item)
                pipeline = dict(record["pipeline_run"], crawl_run_id=crawl_id)
                pipeline_id = insert_row(cursor, "pipeline_runs", pipeline)
                candidate = dict(record["candidate"], pipeline_run_id=pipeline_id, crawl_run_id=crawl_id)
                candidate_id = insert_row(cursor, "generation_candidates", candidate)
                snapshot_id = None
                if record["snapshot"]:
                    snapshot = dict(
                        record["snapshot"], candidate_id=candidate_id, pipeline_run_id=pipeline_id,
                    )
                    snapshot_id = insert_row(cursor, "publish_snapshots", snapshot)
                event = dict(
                    record["event"], pipeline_run_id=pipeline_id, snapshot_id=snapshot_id,
                )
                insert_row(cursor, "publication_events", event)
                applied += 1
    return {"ok": True, "applied": applied, "skipped_existing": skipped}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-dir", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--output", type=Path, help="保存完整回填计划 JSON")
    parser.add_argument("--apply", action="store_true", help="实际写入数据库；默认只生成计划")
    parser.add_argument("--database-url-env", default="DIGEST_DATABASE_URL")
    args = parser.parse_args()
    try:
        plan = build_plan(args.archive_dir)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        result = apply_plan(plan, args.database_url_env) if args.apply else {"ok": True, **plan["summary"]}
        if args.output:
            result["plan_file"] = str(args.output.resolve())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        secret = os.environ.get(args.database_url_env, "")
        message = str(exc).replace(secret, "***") if secret else str(exc)
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
