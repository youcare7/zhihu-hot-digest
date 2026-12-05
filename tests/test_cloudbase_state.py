# -*- coding: utf-8 -*-
"""Offline contracts for the CloudBase SQL shadow-state adapter."""
import unittest
import pathlib
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from backend.cloudbase_state import CloudBaseStateStore, render_sql, sql_literal
from backend.run_state import ShadowStateStore, build_state_store


class RecordingTransport:
    def __init__(self, query_results=None):
        self.query_results = list(query_results or [])
        self.queries = []
        self.writes = []

    def query(self, sql):
        self.queries.append(sql)
        if not self.query_results:
            raise AssertionError("unexpected query: " + sql)
        result = self.query_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def execute(self, sql):
        self.writes.append(sql)


class SqlEncodingTests(unittest.TestCase):
    def test_quotes_json_unicode_and_injection_text_are_values(self):
        hostile = "O'Reilly'); DROP TABLE digest.pipeline_runs;--\n看山"
        rendered = render_sql("SELECT %s,%s,%s,%s", [hostile, {"标题": hostile}, None, True])
        self.assertIn("'O''Reilly''); DROP TABLE digest.pipeline_runs;--", rendered)
        self.assertIn("看山", rendered)
        self.assertIn("::jsonb", rendered)
        self.assertIn("NULL,TRUE", rendered)
        self.assertEqual(rendered.count("DROP TABLE"), 2)

    def test_placeholder_count_and_invalid_values_are_rejected(self):
        with self.assertRaises(ValueError):
            render_sql("SELECT %s,%s", [1])
        with self.assertRaises(ValueError):
            sql_literal("bad\x00value")
        with self.assertRaises(ValueError):
            sql_literal(float("nan"))
        with self.assertRaises(TypeError):
            sql_literal(object())


class CloudBaseStateTests(unittest.TestCase):
    def test_start_run_is_atomic_and_idempotent(self):
        transport = RecordingTransport()
        store = CloudBaseStateStore(transport)
        store.start_run({
            "run_id": "00000000-0000-0000-0000-000000000001",
            "trigger_source": "manual", "mode": "enrichOnly", "brief_date": "2026-12-05",
            "details": {"acceptance": "O'Reilly"},
        })
        self.assertEqual(len(transport.writes), 1)
        sql = transport.writes[0]
        self.assertTrue(sql.startswith("BEGIN;INSERT INTO digest.pipeline_runs"))
        self.assertTrue(sql.endswith("COMMIT;"))
        self.assertIn("ON CONFLICT DO NOTHING", sql)
        self.assertIn("O''Reilly", sql)

    def test_factory_injects_transport_only_when_enabled(self):
        transport = RecordingTransport()
        enabled = build_state_store(
            {"DIGEST_STATE_ENABLED": "1"}, cloudbase_transport=transport,
        )
        disabled = build_state_store({}, cloudbase_transport=transport)
        self.assertIsInstance(enabled.backend, CloudBaseStateStore)
        self.assertIs(enabled.backend.transport, transport)
        self.assertFalse(disabled.enabled)

    def test_unchanged_mirror_is_linked_and_marks_snapshot_current(self):
        run_id = "00000000-0000-0000-0000-000000000004"
        md5 = "0123456789abcdef0123456789abcdef"
        transport = RecordingTransport([
            [{"id": "12", "pipeline_run_id": "7", "request_id": run_id}],
            [{"next_attempt": "1"}], [{"id": "4"}],
        ])
        store = CloudBaseStateStore(transport)
        result = store.record_mirror({
            "status": "verified", "briefDate": "2026-12-05",
            "generatedAt": "2026-12-05 20:00:00", "dataMd5": md5,
            "targetUrl": "https://example.invalid/acceptance",
            "checkedFiles": [{"path": "data.js", "expected_md5": md5, "actual_md5": md5}],
        })
        self.assertEqual(result, {
            "reported": True, "associated": True, "mirror_id": 4, "snapshot_id": 12,
        })
        sql = transport.writes[0]
        self.assertIn("is_current=TRUE", sql)
        self.assertIn("'current_pointer'", sql)
        self.assertIn(md5, sql)
        self.assertIn("cloudbase_operation_id", sql)

    def test_unknown_candidate_is_rejected_before_write(self):
        transport = RecordingTransport([[]])
        store = CloudBaseStateStore(transport)
        with self.assertRaisesRegex(ValueError, "unknown_run"):
            store.record_candidate("missing", {})
        self.assertEqual(transport.writes, [])

    def test_upload_failure_preserves_partial_manifest_and_reason(self):
        run_id = "00000000-0000-0000-0000-000000000002"
        digest = "a" * 64
        transport = RecordingTransport([
            [{"id": "7"}], [],
            [{"id": "12"}],
        ])
        store = CloudBaseStateStore(transport)
        result = store.record_publication({
            "runId": run_id, "status": "failed", "briefDate": "2026-12-05",
            "generatedAt": "2026-12-05 20:00:00", "contentSha256": digest,
            "uploaded": [{"key": "digest/brief.json", "fileId": "cos://brief"}],
            "file": {"key": "digest/current.json"}, "error": "COS denied: O'Reilly",
        })
        self.assertEqual(result, {"reported": True, "snapshot_id": 12, "status": "failed"})
        sql = transport.writes[0]
        self.assertIn("FOR UPDATE", sql)
        self.assertIn("WHERE NOT EXISTS", sql)
        self.assertIn("'upload_failed'", sql)
        self.assertIn("COS denied: O''Reilly", sql)
        self.assertIn("digest/brief.json", sql)
        self.assertIn("COMMIT;", sql)

    def test_failed_transport_is_contained_by_shadow_facade(self):
        transport = RecordingTransport([RuntimeError("test gateway offline")])
        shadow = ShadowStateStore(CloudBaseStateStore(transport))
        result = shadow.record_publication({
            "runId": "00000000-0000-0000-0000-000000000003", "status": "uploaded",
            "briefDate": "2026-12-05", "contentSha256": "b" * 64,
        })
        self.assertFalse(result["reported"])
        self.assertEqual(result["error"], "test gateway offline")

    def test_verified_mirror_requires_real_matching_hash(self):
        store = CloudBaseStateStore(RecordingTransport())
        with self.assertRaisesRegex(ValueError, "matching observed hashes"):
            store.record_mirror({
                "status": "verified", "briefDate": "2026-12-05",
                "generatedAt": "unknown", "expected_md5": "a" * 32,
                "actual_md5": "b" * 32,
            })


if __name__ == "__main__":
    unittest.main(verbosity=2)
