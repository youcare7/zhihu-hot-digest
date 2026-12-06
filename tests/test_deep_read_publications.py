import copy
import json
import tempfile
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.deep_read_publications import DeepReadPublicationStore, evidence_fingerprint, public_deep_read
from backend.deep_read_read import load_timeline, load_topic, valid_timeline


REVIEW = {"decision": "pass", "issues": [], "provider": "test", "model": "test",
          "prompt_version": "v1", "input_sha256": "a" * 64, "usage": {}, "reviewed_at": "2026-12-06T00:00:00+00:00"}


def candidate():
    return {
        "schema_version": "deep_read.v1",
        "topic": {"topic_key": "topic-a", "title": "主题"},
        "summary": "总结", "main_claim": "主论点", "secondary_claim": "",
        "events": [{"event_key": "event-a", "title": "事件", "summary": "", "occurred_on": None,
                    "occurred_at": None, "time_precision": "unknown",
                    "sources": [{"raw_item_id": 1, "raw_payload_sha256": "b" * 64,
                                 "relation": "primary", "captured_at": "2026-12-06T00:00:00+00:00",
                                 "source_updated_at": "2026-12-05T00:00:00+00:00"}]}],
        "viewpoints": [], "discussion": {},
        "provenance": {"search_ingests": [{"acceptance_only": False}], "final_review": copy.deepcopy(REVIEW)},
    }


class DeepReadPublicationTests(unittest.TestCase):
    def test_only_passed_non_acceptance_payload_is_public(self):
        self.assertTrue(public_deep_read(candidate()))
        rejected = candidate()
        rejected["provenance"]["final_review"]["decision"] = "reject"
        self.assertFalse(public_deep_read(rejected))
        acceptance = candidate()
        acceptance["provenance"]["search_ingests"][0]["acceptance_only"] = True
        self.assertFalse(public_deep_read(acceptance))

    def test_fingerprint_ignores_ai_and_generated_time_but_tracks_new_evidence(self):
        one = candidate()
        fingerprint, _ = evidence_fingerprint(one)
        one["generated_at"] = "tomorrow"
        one["summary"] = "AI 改写"
        self.assertEqual(evidence_fingerprint(one)[0], fingerprint)
        one["events"][0]["sources"][0]["raw_payload_sha256"] = "c" * 64
        self.assertNotEqual(evidence_fingerprint(one)[0], fingerprint)

    def test_timeline_contains_only_current_passed_rows_and_honest_null_time(self):
        class Transport:
            def query(self, sql):
                return [{"payload": json.dumps(candidate())}]

        timeline = DeepReadPublicationStore(Transport()).timeline()
        self.assertEqual(timeline["topic_count"], 1)
        self.assertTrue(timeline["topics"][0]["index_only"])
        self.assertNotIn("events", timeline["topics"][0])
        self.assertEqual(timeline["topics"][0]["event_count"], 1)
        self.assertEqual(timeline["topics"][0]["occurrence_count"], 0)
        self.assertTrue(valid_timeline(timeline))
        full = DeepReadPublicationStore(Transport()).timeline(full=True)
        self.assertIsNone(full["topics"][0]["events"][0]["occurred_on"])
        self.assertEqual(full["topics"][0]["events"][0]["sources"][0]["source_updated_at"], "2026-12-05T00:00:00+00:00")
        self.assertTrue(valid_timeline(full))

    def test_pending_topics_honors_single_select_transport_contract(self):
        class Transport:
            def __init__(self):
                self.queries = []

            def query(self, sql):
                self.queries.append(sql)
                if not sql.lstrip().upper().startswith("SELECT") or ";" in sql.rstrip(";"):
                    raise ValueError("query transport accepts exactly one SELECT")
                return [{"topic_key": "topic-a"}] if len(self.queries) == 1 else []

        class Service:
            def build(self, topic_key, public_only):
                self.called = (topic_key, public_only)
                return candidate()

        transport = Transport()
        service = Service()
        pending = DeepReadPublicationStore(transport).pending_topics(service, limit=1)
        self.assertEqual([topic_key for topic_key, _ in pending], ["topic-a"])
        self.assertEqual(service.called, ("topic-a", True))
        self.assertEqual(len(transport.queries), 2)

    def test_static_readers_never_call_database_and_reject_traversal(self):
        class Api:
            def _fetch_remote_data(self, *args, **kwargs):
                return None

        with tempfile.TemporaryDirectory() as directory:
            api = Api()
            api.DATA_DIR = Path(directory)
            (api.DATA_DIR / "deep_read").mkdir()
            (api.DATA_DIR / "deep_read" / "topic-a.json").write_text(json.dumps(candidate()), encoding="utf-8")
            self.assertEqual(load_topic(api, "topic-a")["topic"]["title"], "主题")
            self.assertIsNone(load_topic(api, "../secret"))
            self.assertEqual(load_timeline(api)["topic_count"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
