"""Run exactly one real Zhihu search only when ``--live`` is explicit.

Planning is the default and performs no network, database, or model operation.
Database writes require either the dedicated test URL or an explicit local-only
managed test channel, plus the canonical test environment. Raw Data is saved
locally before any optional archive operation.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.quota_ledger import QuotaLedger
from backend.run_state import sha256_json
from core.zhihu_client import ZhihuClient
from storage.store import atomic_write_json

TEST_ENV_ID = "zhihu-digest-test-d5d4b292a0fcfe"
SEARCH_PATH = "/api/v1/content/zhihu_search"
DEFAULT_OUTPUT = ROOT.parent / "verification" / "controlled-search-capture.json"


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _json_value(value: Any) -> Any:
    """CloudBase MCP serializes JSON/JSONB columns as strings."""
    return json.loads(value) if isinstance(value, str) else value


def _is_true(value: Any) -> bool:
    return value is True or (
        isinstance(value, str) and value.strip().lower() == "true"
    )


def _build_test_archive(environ, *, use_test_mcp: bool = False):
    from backend.topic_archive import ZhihuTopicArchive

    if use_test_mcp:
        # Local device authorization only; never package or use this in CloudRun.
        verification_dir = str(ROOT.parent / "verification")
        if verification_dir not in sys.path:
            sys.path.insert(0, verification_dir)
        from cloudbase_mcp_sql import CloudBaseMcpSqlTransport

        transport = CloudBaseMcpSqlTransport(TEST_ENV_ID)
    else:
        # Never fall back to DIGEST_DATABASE_URL: that is the production runtime key.
        database_url = str(environ.get("DIGEST_TEST_DATABASE_URL", "")).strip()
        if not database_url:
            raise ValueError("写测试库必须单独配置 DIGEST_TEST_DATABASE_URL")
        from backend.cloudrun_sql import CloudRunSqlTransport

        transport = CloudRunSqlTransport(
            database_url,
            connect_timeout=int(environ.get("DIGEST_DB_CONNECT_TIMEOUT", "5")),
        )
    archive = ZhihuTopicArchive(transport)

    class VerifyingArchive:
        def capture(self, payload: dict, **kwargs):
            result = archive.capture(payload, **kwargs)
            ingest_id = int(result["ingest_id"])
            ingest_rows = transport.query(
                "SELECT raw_payload,item_count,acceptance_only FROM digest.search_ingests "
                f"WHERE id={ingest_id}"
            )
            item_rows = transport.query(
                "SELECT raw_payload FROM digest.raw_search_items "
                f"WHERE search_ingest_id={ingest_id} ORDER BY position"
            )
            expected = [item for item in payload.get("Items", []) if isinstance(item, dict)]
            if len(ingest_rows) != 1 or _json_value(ingest_rows[0].get("raw_payload")) != payload:
                raise RuntimeError("测试库原始 Data 回读校验失败")
            if not _is_true(ingest_rows[0].get("acceptance_only")):
                raise RuntimeError("测试库验收标记回读校验失败")
            if int(ingest_rows[0].get("item_count", -1)) != len(expected):
                raise RuntimeError("测试库条目计数回读校验失败")
            if [_json_value(row.get("raw_payload")) for row in item_rows] != expected:
                raise RuntimeError("测试库原始条目逐条回读校验失败")
            result.update({"verified": True, "stored_item_count": len(item_rows)})
            return result

        def close(self):
            transport.close()

    return VerifyingArchive()


def run_controlled_search(
    query: str,
    *,
    count: int = 3,
    live: bool = False,
    write_test_db: bool = False,
    use_test_mcp: bool = False,
    test_env_id: str = TEST_ENV_ID,
    output: str | pathlib.Path | None = None,
    environ=None,
    client: Any = None,
    quota: Any = None,
    archive: Any = None,
) -> dict:
    env = os.environ if environ is None else environ
    query = str(query or "").strip()
    if not query or isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10:
        raise ValueError("query 必须非空，count 必须在 1..10")
    if write_test_db and not live:
        raise ValueError("--write-test-db 必须与 --live 同时使用")
    if use_test_mcp and not write_test_db:
        raise ValueError("--use-test-mcp 必须与 --write-test-db 同时使用")
    if write_test_db and test_env_id != TEST_ENV_ID:
        raise ValueError("受控写入只允许固定的 CloudBase 测试环境")
    output_path = pathlib.Path(output) if output is not None else DEFAULT_OUTPUT
    if not live:
        return {
            "ok": True,
            "mode": "plan",
            "network_calls": 0,
            "database_writes": 0,
            "model_calls": 0,
            "request": {"path": SEARCH_PATH, "Query": query, "Count": count},
            "write_test_db_requested": False,
        }

    # Validate all write configuration before consuming the one search call.
    owns_archive = write_test_db and archive is None
    if owns_archive:
        archive = _build_test_archive(env, use_test_mcp=use_test_mcp)
    if client is None:
        secret = str(env.get("ZHIHU_ACCESS_SECRET", "")).strip()
        if not secret:
            raise ValueError("真实搜索需要服务端 ZHIHU_ACCESS_SECRET")
        client = ZhihuClient(
            str(env.get("ZHIHU_BASE", "https://developer.zhihu.com")),
            secret,
            timeout=int(env.get("REQUEST_TIMEOUT", "30")),
        )
    if quota is None:
        try:
            search_limit = int(env.get("QUOTA_SEARCH_DAILY", "2000"))
        except (TypeError, ValueError):
            search_limit = 2000
        quota = QuotaLedger(
            ROOT / "data" / "quota_ledger.json",
            limits={"search": max(0, search_limit)},
        )
    if not quota.attempt("search", stage="controlled_search"):
        raise RuntimeError("站内搜索当日配额已用尽，未发起请求")

    captured_at = _utc_now()
    # ZhihuClient.get has no retry loop; this function calls it exactly once.
    payload = client.get(SEARCH_PATH, {"Query": query, "Count": count})
    items = payload.get("Items") if isinstance(payload, dict) else []
    report = {
        "ok": True,
        "mode": "live",
        "network_calls": 1,
        "database_writes": 0,
        "model_calls": 0,
        "query": query,
        "count": count,
        "captured_at": captured_at,
        "returned_item_count": len(items) if isinstance(items, list) else 0,
        "raw_payload_sha256": sha256_json(payload),
        "raw_data": payload,
        "archive": {"status": "not_requested", "verified": False},
    }
    # Preserve the real response even if the optional database step fails.
    atomic_write_json(output_path, report)
    if write_test_db:
        try:
            archive_result = archive.capture(
                payload,
                query=query,
                count=count,
                captured_at=captured_at,
                acceptance_only=True,
                details={"controlled_search": True, "test_env_id": test_env_id},
            )
        except Exception as exc:
            report["ok"] = False
            report["archive"] = {
                "status": "failed",
                "verified": False,
                "error_type": type(exc).__name__,
            }
            atomic_write_json(output_path, report)
            raise RuntimeError(
                f"真实搜索已保存，但测试库归档失败（{type(exc).__name__}）；原始文件未丢失"
            ) from None
        finally:
            if owns_archive:
                close = getattr(archive, "close", None)
                if callable(close):
                    close()
        report["database_writes"] = 1
        report["archive"] = archive_result
        atomic_write_json(output_path, report)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="单条知乎真实搜索受控联调；默认只显示计划")
    parser.add_argument("--query", required=True)
    parser.add_argument("--count", type=int, default=3)
    parser.add_argument("--live", action="store_true", help="明确授权一次真实知乎搜索")
    parser.add_argument("--write-test-db", action="store_true", help="写入固定测试库并回读校验")
    parser.add_argument("--use-test-mcp", action="store_true", help="仅使用本机设备授权测试通道")
    parser.add_argument("--test-env-id", default=TEST_ENV_ID)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    args = parser.parse_args(argv)
    report = run_controlled_search(
        args.query,
        count=args.count,
        live=args.live,
        write_test_db=args.write_test_db,
        use_test_mcp=args.use_test_mcp,
        test_env_id=args.test_env_id,
        output=args.output,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
