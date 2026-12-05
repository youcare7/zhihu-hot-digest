"""CloudRun PostgreSQL transport with a lazy, bounded connection pool.

The public web path never imports the driver.  A pool is created only on the
first SQL operation after the search archive has been explicitly enabled.
"""
from __future__ import annotations

import re
import threading
from typing import Any
from urllib.parse import urlparse


class CloudRunSqlError(RuntimeError):
    """A database operation failed without exposing connection credentials."""


class CloudRunSqlTransport:
    """Implement the query/execute contract used by both archive and readers."""

    def __init__(
        self,
        database_url: str,
        *,
        connect_timeout: int = 5,
        statement_timeout_ms: int = 10_000,
        pool_max_size: int = 2,
    ) -> None:
        database_url = str(database_url or "").strip()
        parsed = urlparse(database_url)
        if parsed.scheme not in ("postgres", "postgresql") or not parsed.netloc:
            raise ValueError("DIGEST_DATABASE_URL must be a PostgreSQL connection URL")
        self.database_url = database_url
        self._password = parsed.password or ""
        self.connect_timeout = max(1, int(connect_timeout))
        self.statement_timeout_ms = max(100, int(statement_timeout_ms))
        self.pool_max_size = max(1, min(8, int(pool_max_size)))
        self._pool: Any = None
        self._pool_lock = threading.Lock()

    def _get_pool(self):
        if self._pool is not None:
            return self._pool
        with self._pool_lock:
            if self._pool is None:
                from psycopg.rows import dict_row
                from psycopg_pool import ConnectionPool

                self._pool = ConnectionPool(
                    self.database_url,
                    min_size=0,
                    max_size=self.pool_max_size,
                    timeout=self.connect_timeout,
                    kwargs={
                        "autocommit": True,
                        "connect_timeout": self.connect_timeout,
                        "row_factory": dict_row,
                        "application_name": "zhihu-hot-digest",
                        "options": f"-c statement_timeout={self.statement_timeout_ms}",
                    },
                )
        return self._pool

    def _safe_error(self, operation: str, exc: Exception) -> CloudRunSqlError:
        message = str(exc)
        for secret in (self.database_url, self._password):
            if secret:
                message = message.replace(secret, "***")
        return CloudRunSqlError(
            f"CloudRun PostgreSQL {operation} failed ({type(exc).__name__}): "
            + message[:300]
        )

    def query(self, sql: str) -> list[dict]:
        if not re.match(r"^SELECT\b", sql.strip(), re.I) or ";" in sql.rstrip(";"):
            raise ValueError("query transport accepts exactly one SELECT")
        try:
            with self._get_pool().connection() as connection, connection.cursor() as cursor:
                cursor.execute(sql)
                rows = cursor.fetchall()
        except Exception as exc:
            raise self._safe_error("query", exc) from None
        if not isinstance(rows, list):
            raise CloudRunSqlError("CloudRun PostgreSQL query returned no row list")
        return [dict(row) for row in rows]

    def execute(self, sql: str) -> None:
        if not (sql.startswith("BEGIN;") and sql.endswith("COMMIT;")):
            raise ValueError("write transport requires an explicit atomic transaction")
        try:
            with self._get_pool().connection() as connection, connection.cursor() as cursor:
                # Autocommit keeps psycopg from wrapping this explicit script in
                # another transaction.  Closing the connection on an error rolls
                # back any uncommitted server-side transaction.
                cursor.execute(sql)
        except Exception as exc:
            raise self._safe_error("transaction", exc) from None

    def close(self) -> None:
        with self._pool_lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.close()
