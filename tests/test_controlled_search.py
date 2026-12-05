import json
import pathlib
import tempfile
import unittest
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from scripts.controlled_search import SEARCH_PATH, TEST_ENV_ID, run_controlled_search


class FakeClient:
    def __init__(self, payload=None):
        self.payload = payload or {
            "Items": [{"Title": "真实候选", "FutureField": {"keep": True}}],
            "NextCursor": "preserve-me",
        }
        self.calls = []

    def get(self, path, params):
        self.calls.append((path, params))
        return self.payload


class FakeQuota:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.calls = []

    def attempt(self, kind, stage=None):
        self.calls.append((kind, stage))
        return self.allowed


class FailClient:
    def get(self, *args):
        raise AssertionError("unexpected network call")


class ControlledSearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.output = pathlib.Path(self.temp.name) / "capture.json"

    def tearDown(self):
        self.temp.cleanup()

    def test_default_plan_has_no_side_effects(self):
        report = run_controlled_search(
            "关键词", output=self.output, client=FailClient(), quota=FailClient(),
        )
        self.assertEqual(report["mode"], "plan")
        self.assertEqual(report["network_calls"], 0)
        self.assertEqual(report["database_writes"], 0)
        self.assertEqual(report["model_calls"], 0)
        self.assertFalse(self.output.exists())

    def test_live_fetches_once_and_preserves_complete_data(self):
        client = FakeClient()
        quota = FakeQuota()
        report = run_controlled_search(
            "关键词", count=3, live=True, output=self.output,
            client=client, quota=quota,
        )
        self.assertEqual(client.calls, [(SEARCH_PATH, {"Query": "关键词", "Count": 3})])
        self.assertEqual(quota.calls, [("search", "controlled_search")])
        self.assertEqual(report["network_calls"], 1)
        self.assertEqual(report["database_writes"], 0)
        saved = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(saved["raw_data"], client.payload)
        self.assertEqual(saved["raw_data"]["NextCursor"], "preserve-me")
        self.assertEqual(saved["raw_data"]["Items"][0]["FutureField"], {"keep": True})

    def test_quota_denial_prevents_network(self):
        client = FakeClient()
        with self.assertRaisesRegex(RuntimeError, "配额"):
            run_controlled_search(
                "关键词", live=True, output=self.output,
                client=client, quota=FakeQuota(False),
            )
        self.assertEqual(client.calls, [])
        self.assertFalse(self.output.exists())

    def test_production_url_is_not_accepted_as_test_url(self):
        client = FakeClient()
        quota = FakeQuota()
        with self.assertRaisesRegex(ValueError, "DIGEST_TEST_DATABASE_URL"):
            run_controlled_search(
                "关键词", live=True, write_test_db=True, output=self.output,
                environ={"DIGEST_DATABASE_URL": "postgresql://production"},
                client=client, quota=quota,
            )
        self.assertEqual(client.calls, [])
        self.assertEqual(quota.calls, [])

    def test_non_test_environment_is_rejected_before_network(self):
        client = FakeClient()
        with self.assertRaisesRegex(ValueError, "测试环境"):
            run_controlled_search(
                "关键词", live=True, write_test_db=True,
                test_env_id="genuine-dove-d8gywlbm2e6dbc1b8", output=self.output,
                environ={"DIGEST_TEST_DATABASE_URL": "postgresql://unused"},
                client=client, quota=FakeQuota(),
            )
        self.assertEqual(client.calls, [])

    def test_test_archive_is_acceptance_only_after_raw_file_is_saved(self):
        client = FakeClient()

        class Archive:
            def __init__(self):
                self.calls = []

            def capture(inner_self, payload, **kwargs):
                inner_self.calls.append((payload, kwargs))
                self.assertTrue(self.output.exists())
                return {
                    "ingest_id": 9, "ingest_key": "controlled-test",
                    "deduplicated": False, "verified": True, "stored_item_count": 1,
                }

        archive = Archive()
        report = run_controlled_search(
            "关键词", live=True, write_test_db=True, test_env_id=TEST_ENV_ID,
            output=self.output, client=client, quota=FakeQuota(), archive=archive,
        )
        self.assertEqual(report["database_writes"], 1)
        self.assertTrue(report["archive"]["verified"])
        payload, kwargs = archive.calls[0]
        self.assertEqual(payload, client.payload)
        self.assertTrue(kwargs["acceptance_only"])
        self.assertEqual(kwargs["details"]["test_env_id"], TEST_ENV_ID)
        saved = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(saved["raw_data"], client.payload)
        self.assertTrue(saved["archive"]["verified"])

    def test_local_mcp_channel_needs_no_database_url(self):
        from unittest.mock import patch

        client = FakeClient()

        class Archive:
            def __init__(self):
                self.closed = False

            def capture(self, payload, **kwargs):
                return {"ingest_id": 10, "verified": True, "stored_item_count": 1}

            def close(self):
                self.closed = True

        archive = Archive()
        with patch("scripts.controlled_search._build_test_archive", return_value=archive) as build:
            report = run_controlled_search(
                "关键词", live=True, write_test_db=True, use_test_mcp=True,
                output=self.output, environ={}, client=client, quota=FakeQuota(),
            )
        build.assert_called_once_with({}, use_test_mcp=True)
        self.assertTrue(report["archive"]["verified"])
        self.assertTrue(archive.closed)

    def test_local_mcp_channel_requires_test_write(self):
        with self.assertRaisesRegex(ValueError, "write-test-db"):
            run_controlled_search(
                "关键词", use_test_mcp=True, output=self.output,
                client=FailClient(), quota=FailClient(),
            )

    def test_readback_accepts_cloudbase_string_json_and_boolean(self):
        from unittest.mock import patch
        from scripts.controlled_search import _build_test_archive

        payload = {"Items": [{"Title": "真实候选", "FutureField": {"keep": True}}],
                   "HasMore": False}

        class Transport:
            def __init__(self):
                self.calls = []

            def query(inner_self, sql):
                inner_self.calls.append(sql)
                if len(inner_self.calls) == 1:
                    return [{
                        "raw_payload": json.dumps(payload),
                        "item_count": "1",
                        "acceptance_only": "true",
                    }]
                return [{"raw_payload": json.dumps(payload["Items"][0])}]

        class Archive:
            def capture(self, _payload, **_kwargs):
                return {"ingest_id": 7, "deduplicated": True}

        transport = Transport()
        with patch("backend.cloudrun_sql.CloudRunSqlTransport", return_value=transport), \
                patch("backend.topic_archive.ZhihuTopicArchive", return_value=Archive()):
            archive = _build_test_archive({"DIGEST_TEST_DATABASE_URL": "postgresql://test"})
        result = archive.capture(payload)
        self.assertTrue(result["verified"])
        self.assertTrue(result["deduplicated"])
        self.assertEqual(result["stored_item_count"], 1)
        self.assertEqual(len(transport.calls), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
