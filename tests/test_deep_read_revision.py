import copy
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.deep_read_publications import DeepReadPublicationStore, evidence_fingerprint


def candidate():
    return {
        "schema_version": "deep_read.v1", "topic": {"topic_key": "topic-a", "title": "主题"},
        "events": [{"event_key": "event-a", "sources": [{
            "raw_item_id": 1, "raw_payload_sha256": "a" * 64, "relation": "primary",
            "captured_at": "2026-12-06T00:00:00+00:00",
        }]}],
        "provenance": {"search_ingests": []},
    }


class RevisionFeedbackTests(unittest.TestCase):
    def test_latest_revise_issues_are_bounded_and_do_not_change_fingerprint(self):
        issues = [{"field": f"field-{index}", "reason": "需要修正" * 500,
                   "source_item_ids": [1, True, "2"]} for index in range(30)]

        class Transport:
            def __init__(self):
                self.calls = 0
            def query(self, sql):
                self.calls += 1
                if self.calls == 1:
                    return [{"topic_key": "topic-a"}]
                return [{"review_status": "revise", "final_review": {"issues": issues}}]

        class Service:
            def build(self, topic_key, public_only):
                return candidate()

        pending = DeepReadPublicationStore(Transport()).pending_topics(Service(), limit=1)
        feedback = pending[0][1]["revision_feedback"]
        self.assertEqual(len(feedback), 20)
        self.assertEqual(feedback[0]["source_item_ids"], [1])
        self.assertLessEqual(len(feedback[0]["reason"]), 1000)
        without_feedback = copy.deepcopy(pending[0][1])
        without_feedback.pop("revision_feedback")
        self.assertEqual(evidence_fingerprint(pending[0][1]), evidence_fingerprint(without_feedback))


if __name__ == "__main__":
    unittest.main(verbosity=2)
