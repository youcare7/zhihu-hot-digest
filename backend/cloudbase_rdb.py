"""Server-only CloudBase PostgREST RPC transport for the digest schema.

No TCP address or account-level cloud credential is needed. CLOUDBASE_APIKEY is
kept in memory, sent only to the environment's official HTTPS gateway, and never
included in diagnostics. The database functions perform their own role check.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Callable

_ENV_ID = re.compile(r"^[a-z0-9][a-z0-9-]{2,127}$")


class CloudBaseRdbError(RuntimeError):
    pass


def transaction_statements(script: str) -> list[str]:
    """Split only SQL delimiters, never semicolons inside quoted source JSON."""
    if not (script.startswith("BEGIN;") and script.endswith("COMMIT;")):
        raise ValueError("write transport requires an explicit atomic transaction")
    body = script[len("BEGIN;"):-len("COMMIT;")]
    result: list[str] = []
    current: list[str] = []
    quoted = False
    index = 0
    while index < len(body):
        char = body[index]
        if char == "'":
            current.append(char)
            if quoted and index + 1 < len(body) and body[index + 1] == "'":
                current.append("'")
                index += 2
                continue
            quoted = not quoted
        elif char == ";" and not quoted:
            statement = "".join(current).strip()
            if statement:
                result.append(statement)
            current = []
        else:
            current.append(char)
        index += 1
    if quoted:
        raise ValueError("unterminated SQL string in transaction")
    statement = "".join(current).strip()
    if statement:
        result.append(statement)
    if not result:
        raise ValueError("empty transaction")
    return result


class CloudBaseRdbTransport:
    def __init__(self, env_id: str | None = None, api_key: str | None = None, *,
                 timeout: float = 20.0, opener: Callable | None = None) -> None:
        self.env_id = (env_id if env_id is not None else os.environ.get("CLOUDBASE_ENV_ID", "")).strip()
        self._api_key = (api_key if api_key is not None else os.environ.get("CLOUDBASE_APIKEY", "")).strip()
        if not _ENV_ID.fullmatch(self.env_id):
            raise ValueError("a valid CLOUDBASE_ENV_ID is required")
        if not self._api_key:
            raise ValueError("DIGEST 数据库 RPC 需要服务端 CLOUDBASE_APIKEY")
        self.base_url = f"https://{self.env_id}.api.tcloudbasegateway.com/v1/rdb/rest/rpc"
        self.timeout = max(1.0, min(60.0, float(timeout)))
        self._opener = opener or urllib.request.urlopen

    def _call(self, function: str, payload: dict) -> Any:
        request = urllib.request.Request(
            f"{self.base_url}/{function}",
            data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "zhihu-hot-digest/1.0",
            },
            method="POST",
        )
        try:
            with self._opener(request, timeout=self.timeout) as response:
                raw = response.read(8_000_001)
            if len(raw) > 8_000_000:
                raise CloudBaseRdbError("CloudBase RPC response exceeds 8 MB")
            return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                body = exc.read(1000).decode("utf-8", errors="replace")
                parsed = json.loads(body)
                detail = str(parsed.get("message") or parsed.get("hint") or "")[:200]
            except Exception:
                pass
            raise CloudBaseRdbError(
                f"CloudBase RPC {function} failed: HTTP {exc.code} {detail}".rstrip()
            ) from None
        except CloudBaseRdbError:
            raise
        except Exception as exc:
            message = str(exc).replace(self._api_key, "***")[:250]
            raise CloudBaseRdbError(
                f"CloudBase RPC {function} failed ({type(exc).__name__}): {message}"
            ) from None

    def query(self, sql: str) -> list[dict]:
        if not re.match(r"^SELECT\b", sql.strip(), re.I):
            raise ValueError("query transport accepts exactly one SELECT")
        try:
            parsed = transaction_statements("BEGIN;" + sql.strip().rstrip(";") + ";COMMIT;")
        except ValueError:
            raise ValueError("query transport accepts exactly one SELECT") from None
        if len(parsed) != 1:
            raise ValueError("query transport accepts exactly one SELECT")
        rows = self._call("digest_service_query", {"sql": sql})
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise CloudBaseRdbError("CloudBase RPC query returned a non-row-list result")
        return rows

    def execute_statements(self, statements: list[str]) -> None:
        if not statements or len(statements) > 250:
            raise ValueError("an RPC transaction requires 1 to 250 statements")
        if any(not isinstance(statement, str) or not statement.strip() for statement in statements):
            raise ValueError("transaction statements must be non-empty strings")
        result = self._call("digest_service_transaction", {"statements": statements})
        if not isinstance(result, dict) or result.get("ok") is not True \
                or result.get("statement_count") != len(statements):
            raise CloudBaseRdbError("CloudBase RPC transaction acknowledgement is invalid")

    def execute(self, sql: str) -> None:
        self.execute_statements(transaction_statements(sql))
