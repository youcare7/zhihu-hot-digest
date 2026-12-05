"""Select and construct the configured server-side database transport lazily."""
from __future__ import annotations

import os


def transport_from_env(environ=None):
    env = os.environ if environ is None else environ
    database_url = str(env.get("DIGEST_DATABASE_URL", "")).strip()
    if database_url:
        from .cloudrun_sql import CloudRunSqlTransport

        def integer(name, default):
            try:
                return int(env.get(name, str(default)))
            except (TypeError, ValueError):
                return default

        return CloudRunSqlTransport(
            database_url,
            connect_timeout=integer("DIGEST_DB_CONNECT_TIMEOUT", 5),
            statement_timeout_ms=integer("DIGEST_DB_STATEMENT_TIMEOUT_MS", 10_000),
            pool_max_size=integer("DIGEST_DB_POOL_MAX_SIZE", 2),
        )
    if str(env.get("CLOUDBASE_APIKEY", "")).strip():
        from .cloudbase_rdb import CloudBaseRdbTransport
        return CloudBaseRdbTransport()
    return None
