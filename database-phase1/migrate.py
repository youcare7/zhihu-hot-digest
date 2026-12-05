#!/usr/bin/env python3
"""Versioned PostgreSQL migrations for the digest Phase 1 schema.

Default operation is read-only status. Database changes require --apply.
The connection URL is read from an environment variable and is never printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MIGRATIONS = ROOT / "migrations"
NAME_RE = re.compile(r"^V(?P<version>\d+)__[a-z0-9_]+\.sql$")
ADVISORY_LOCK = 741852963


def migration_files(directory: Path = MIGRATIONS) -> list[dict]:
    files = []
    seen = set()
    for path in sorted(directory.glob("V*.sql")):
        match = NAME_RE.match(path.name)
        if not match:
            raise ValueError(f"非法迁移文件名：{path.name}")
        version = match.group("version").zfill(4)
        if version in seen:
            raise ValueError(f"重复迁移版本：{version}")
        seen.add(version)
        sql = path.read_text(encoding="utf-8")
        if re.search(r"^\s*(BEGIN|COMMIT|ROLLBACK)\s*;", sql, re.IGNORECASE | re.MULTILINE):
            raise ValueError(f"迁移文件不得自行控制事务：{path.name}")
        files.append({
            "version": version,
            "name": path.name,
            "path": path,
            "sql": sql,
            "checksum": hashlib.sha256(sql.encode("utf-8")).hexdigest(),
        })
    if not files:
        raise ValueError("没有找到迁移文件")
    return files


def database_url(env_name: str) -> str:
    value = os.environ.get(env_name, "").strip()
    if not value:
        raise RuntimeError(f"缺少环境变量 {env_name}；不要把数据库密码写进命令行或文件")
    return value


def connect(env_name: str):
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError("真实数据库操作需要 psycopg 3；离线校验不需要安装依赖") from exc
    return psycopg.connect(database_url(env_name))


def public_migration(item: dict) -> dict:
    return {key: item[key] for key in ("version", "name", "checksum")}


def check_files() -> dict:
    files = migration_files()
    return {"ok": True, "migrations": [public_migration(item) for item in files]}


def read_applied(cursor) -> dict[str, str]:
    cursor.execute("SELECT to_regclass('digest.schema_migrations')")
    if cursor.fetchone()[0] is None:
        return {}
    cursor.execute("SELECT version, checksum FROM digest.schema_migrations")
    return {str(version): str(checksum) for version, checksum in cursor.fetchall()}


def status(env_name: str) -> dict:
    files = migration_files()
    with connect(env_name) as conn, conn.cursor() as cursor:
        applied = read_applied(cursor)
    for item in files:
        checksum = applied.get(item["version"])
        if checksum and checksum != item["checksum"]:
            raise RuntimeError(f"已应用迁移被修改：{item['name']}")
    return {
        "ok": True,
        "applied": [public_migration(item) for item in files if item["version"] in applied],
        "pending": [public_migration(item) for item in files if item["version"] not in applied],
    }


def apply_migrations(env_name: str) -> dict:
    files = migration_files()
    applied_now = []
    with connect(env_name) as conn, conn.cursor() as cursor:
        with conn.transaction():
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", (ADVISORY_LOCK,))
            cursor.execute("CREATE SCHEMA IF NOT EXISTS digest")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS digest.schema_migrations (
                    version TEXT PRIMARY KEY,
                    checksum TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            applied = read_applied(cursor)
            for item in files:
                previous = applied.get(item["version"])
                if previous:
                    if previous != item["checksum"]:
                        raise RuntimeError(f"已应用迁移被修改：{item['name']}")
                    continue
                cursor.execute(item["sql"])
                cursor.execute(
                    "INSERT INTO digest.schema_migrations (version, checksum) VALUES (%s, %s)",
                    (item["version"], item["checksum"]),
                )
                applied_now.append(public_migration(item))
    return {"ok": True, "applied": applied_now, "count": len(applied_now)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url-env", default="DIGEST_DATABASE_URL")
    parser.add_argument("--check-files", action="store_true", help="仅离线检查迁移文件")
    parser.add_argument("--apply", action="store_true", help="实际连接数据库并应用迁移")
    args = parser.parse_args()
    try:
        if args.check_files:
            result = check_files()
        elif args.apply:
            result = apply_migrations(args.database_url_env)
        else:
            result = status(args.database_url_env)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        secret = os.environ.get(args.database_url_env, "")
        message = str(exc).replace(secret, "***") if secret else str(exc)
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
