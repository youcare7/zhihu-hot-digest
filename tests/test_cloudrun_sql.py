import unittest
import pathlib
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from unittest.mock import patch

from backend.cloudrun_sql import CloudRunSqlError, CloudRunSqlTransport


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql):
        self.connection.statements.append(sql)

    def fetchall(self):
        return self.connection.rows


class FakeConnection:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.statements = []

    def cursor(self):
        return FakeCursor(self)


class FakePool:
    def __init__(self, connection=None, error=None):
        self.connection_value = connection or FakeConnection([{"id": 1}])
        self.error = error
        self.closed = False

    def connection(self):
        pool = self

        class Context:
            def __enter__(self):
                if pool.error:
                    raise pool.error
                return pool.connection_value

            def __exit__(self, *args):
                return False

        return Context()

    def close(self):
        self.closed = True


class CloudRunSqlTransportTests(unittest.TestCase):
    def test_construction_is_lazy_and_does_not_import_driver(self):
        real_import = __import__

        def guarded_import(name, *args, **kwargs):
            if name.startswith("psycopg"):
                raise AssertionError("constructor imported psycopg")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=guarded_import):
            transport = CloudRunSqlTransport("postgresql://user:secret@example.invalid/db")
        self.assertIsNone(transport._pool)

    def test_query_returns_dict_rows(self):
        transport = CloudRunSqlTransport("postgresql://user:secret@example.invalid/db")
        pool = FakePool()
        transport._pool = pool
        self.assertEqual(transport.query("SELECT id FROM digest.topics"), [{"id": 1}])
        self.assertEqual(pool.connection_value.statements, ["SELECT id FROM digest.topics"])

    def test_execute_requires_and_preserves_explicit_transaction(self):
        transport = CloudRunSqlTransport("postgresql://user:secret@example.invalid/db")
        pool = FakePool()
        transport._pool = pool
        with self.assertRaises(ValueError):
            transport.execute("DELETE FROM digest.topics")
        transport.execute("BEGIN;SELECT 1;COMMIT;")
        self.assertEqual(pool.connection_value.statements, ["BEGIN;SELECT 1;COMMIT;"])

    def test_non_select_or_multiple_queries_are_rejected_before_pool_use(self):
        transport = CloudRunSqlTransport("postgresql://user:secret@example.invalid/db")
        for sql in ("DELETE FROM digest.topics", "SELECT 1; SELECT 2"):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                transport.query(sql)
        self.assertIsNone(transport._pool)

    def test_database_error_redacts_url_and_password(self):
        secret = "s3cr3t-value"
        url = f"postgresql://user:{secret}@example.invalid/db"
        transport = CloudRunSqlTransport(url)
        transport._pool = FakePool(error=RuntimeError(f"failed {url} password={secret}"))
        with self.assertRaises(CloudRunSqlError) as caught:
            transport.query("SELECT 1")
        message = str(caught.exception)
        self.assertNotIn(secret, message)
        self.assertNotIn(url, message)
        self.assertIn("RuntimeError", message)

    def test_close_releases_pool(self):
        transport = CloudRunSqlTransport("postgresql://user:secret@example.invalid/db")
        pool = FakePool()
        transport._pool = pool
        transport.close()
        self.assertTrue(pool.closed)
        self.assertIsNone(transport._pool)


if __name__ == "__main__":
    unittest.main(verbosity=2)
