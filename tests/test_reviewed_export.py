import copy
import json
import tempfile
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.kimi_audit import KimiAuditError, validate_review
from backend.reviewed_export import ReviewedDeepReadExporter, ReviewRejected


CANDIDATE = {
    "schema_version": "deep_read.v1",
    "topic": {"topic_key": "topic-a", "title": "主题"},
    "events": [{"event_key": "event-a", "sources": [{"raw_item_id": 11}]}],
    "viewpoints": [],
    "provenance": {},
}


class Service:
    def __init__(self):
        self.calls = []

    def build(self, topic_key, *, public_only=True):
        self.calls.append((topic_key, public_only))
        return copy.deepcopy(CANDIDATE)


class Reviewer:
    def __init__(self, review):
        self.result = review
        self.received = None

    def review(self, candidate):
        self.received = candidate
        return self.result, {
            "provider": "mock", "model": "none", "prompt_version": "review-test",
            "input_sha256": "a" * 64, "usage": {},
        }


class ReviewedExportTests(unittest.TestCase):
    def test_pass_writes_review_provenance_without_letting_reviewer_edit(self):
        service = Service()
        reviewer = Reviewer({"decision": "pass", "issues": []})
        with tempfile.TemporaryDirectory() as directory:
            path = ReviewedDeepReadExporter(service, reviewer).export("topic-a", directory)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["provenance"]["final_review"]["decision"], "pass")
            self.assertEqual(saved["events"], CANDIDATE["events"])
            self.assertNotIn("final_review", reviewer.received["provenance"])

    def test_reject_does_not_create_a_file(self):
        review = {"decision": "reject", "issues": [{"field": "summary", "reason": "无来源"}]}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ReviewRejected):
                ReviewedDeepReadExporter(Service(), Reviewer(review)).export("topic-a", directory)
            self.assertFalse((Path(directory) / "topic-a.json").exists())

    def test_reject_preserves_previous_json(self):
        review = {"decision": "revise", "issues": [{"field": "events", "reason": "时间无依据"}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "topic-a.json"
            path.write_text('{"previous":true}', encoding="utf-8")
            with self.assertRaises(ReviewRejected):
                ReviewedDeepReadExporter(Service(), Reviewer(review)).export("topic-a", directory)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"previous": True})

    def test_pass_with_issues_or_invented_review_source_fails_closed(self):
        with self.assertRaises(KimiAuditError):
            validate_review({"decision": "pass", "issues": [
                {"field": "summary", "reason": "still bad"},
            ]}, CANDIDATE)
        with self.assertRaises(KimiAuditError):
            validate_review({"decision": "reject", "issues": [
                {"field": "summary", "reason": "bad", "source_item_ids": [999]},
            ]}, CANDIDATE)
        with self.assertRaises(KimiAuditError):
            validate_review({"decision": "reject", "issues": []}, CANDIDATE)

    def test_export_path_is_validated_before_review(self):
        reviewer = Reviewer({"decision": "pass", "issues": []})
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                ReviewedDeepReadExporter(Service(), reviewer).export("../escape", directory)
        self.assertIsNone(reviewer.received)


    def test_kimi_review_uses_independent_prompt_and_mocked_response(self):
        import io
        from backend.kimi_audit import KimiAuditClient

        seen = {}

        def opener(request, timeout):
            seen["body"] = json.loads(request.data.decode("utf-8"))
            payload = {"choices": [{"message": {"content": '{"decision":"pass","issues":[]}'}}]}
            return io.BytesIO(json.dumps(payload).encode("utf-8"))

        review, provenance = KimiAuditClient("test-key", opener=opener).review(CANDIDATE)
        self.assertEqual(review["decision"], "pass")
        self.assertIn("独立的中文内容终审员", seen["body"]["messages"][0]["content"])
        self.assertEqual(provenance["prompt_version"], "deep_read_final_review.v1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
