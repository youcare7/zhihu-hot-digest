import copy
import json
from pathlib import Path
import sys
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app
from backend.deep_read_artifacts import artifacts
from backend.deep_read_publications import DeepReadPublicationStore
from tests._app_state import AppStateTestCase
from tests.test_deep_read_publications import candidate


class DeepReadDeliveryTests(AppStateTestCase):
    def setUp(self):
        super().setUp()
        app.DATA_DIR = self.tmp_path
        app.JOB_TRIGGER_TOKEN = "deep-read-test"
        self.directory = self.tmp_path / "deep_read"
        self.directory.mkdir()
        self.payload = candidate()
        self.timeline = DeepReadPublicationStore(type("Transport", (), {
            "query": lambda _transport, _sql, payload=self.payload: [{"payload": json.dumps(payload)}],
        })()).timeline()
        (self.directory / "timeline.json").write_text(json.dumps(self.timeline), encoding="utf-8")
        (self.directory / "topic-a.json").write_text(json.dumps(self.payload), encoding="utf-8")

    def test_only_complete_reviewed_bundle_is_exported(self):
        self.assertEqual([row["key"] for row in artifacts(self.directory)], [
            "digest/deep_read/timeline.json", "digest/deep_read/topic-a.json",
        ])
        stale = copy.deepcopy(self.payload)
        stale["summary"] = "与清单不一致的旧文件"
        (self.directory / "topic-a.json").write_text(json.dumps(stale), encoding="utf-8")
        self.assertEqual(artifacts(self.directory), [])

    def test_export_restores_passed_topic_after_container_restart(self):
        (self.directory / "topic-a.json").unlink()
        self.assertEqual(artifacts(self.directory), [])
        store = DeepReadPublicationStore(type("Transport", (), {
            "query": lambda _transport, _sql, payload=self.payload: [{"payload": json.dumps(payload)}],
        })())
        store.export_timeline(self.directory)
        restored = json.loads((self.directory / "topic-a.json").read_text(encoding="utf-8"))
        self.assertEqual(restored["topic"]["topic_key"], "topic-a")
        self.assertEqual(restored["provenance"]["final_review"]["decision"], "pass")
        self.assertEqual([row["key"] for row in artifacts(self.directory)], [
            "digest/deep_read/timeline.json", "digest/deep_read/topic-a.json",
        ])

    def test_static_routes_serve_only_reviewed_json_and_escape_javascript(self):
        client = app.app.test_client()
        self.payload["topic"]["title"] = "</script><script>bad()</script>"
        timeline = DeepReadPublicationStore(type("Transport", (), {
            "query": lambda _transport, _sql, payload=self.payload: [{"payload": json.dumps(payload)}],
        })()).timeline()
        (self.directory / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")
        (self.directory / "topic-a.json").write_text(json.dumps(self.payload), encoding="utf-8")
        script = client.get("/deep-read/timeline.js")
        self.assertEqual(script.status_code, 200)
        self.assertEqual(script.headers["X-Content-Type-Options"], "nosniff")
        self.assertNotIn("</script>", script.get_data(as_text=True))
        self.assertEqual(client.get("/deep-read/timeline.json").get_json()["topic_count"], 1)
        self.assertEqual(client.get("/deep-read/topic-a.json").get_json()["topic"]["topic_key"], "topic-a")
        self.assertEqual(client.get("/deep-read/missing.json").status_code, 404)
        self.assertEqual(client.get("/deep-read/..%2Fsecret.json").status_code, 404)

    def test_daily_result_exposes_deep_read_without_exposing_database(self):
        marker = {"enabled": True, "published": 2, "artifacts": [{"key": "digest/deep_read/timeline.json", "payload": {}}]}
        app._set_job_state(running=False, ok=True, deep_read=marker)
        response = app.app.test_client().get("/jobs/daily/result", headers={"Authorization": "Bearer deep-read-test"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["deep_read"], marker)

    def test_invalid_remote_timeline_falls_back_to_local_without_generation(self):
        app.DATA_REMOTE_BASE_URL = "https://storage.example.com/public"
        def reject_invalid(kind, **kwargs):
            value = {"topics": []}
            return value if kwargs["validator"](value) else None
        with mock.patch.object(app, "_fetch_remote_data", side_effect=reject_invalid), \
                mock.patch.object(app, "_start_background_refresh", side_effect=AssertionError("must not generate")):
            response = app.app.test_client().get("/deep-read/timeline.json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["topic_count"], 1)


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)
