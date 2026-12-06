import copy
import json
import tempfile
import unittest
from pathlib import Path
import sys
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.deep_read_pipeline import DeepReadPipeline, install_from_env, run_safely
from backend.deep_read_publications import public_deep_read


CONTEXT = {
    "schema_version": "deep_read.v1",
    "topic": {"topic_key": "topic-a", "title": "主题"},
    "provenance": {"search_ingests": [{"acceptance_only": False}]},
    "viewpoints": [],
    "events": [{"event_key": "event-a", "sources": [{"raw_item_id": 1, "raw_payload_sha256": "a" * 64}]}],
}


class Reviewer:
    api_key = "not-a-real-key"

    def __init__(self, decision="pass"):
        self.decision = decision
        self.audits = 0
        self.reviews = 0
        self.persisted = 0

    def audit(self, context):
        self.audits += 1
        return {
            "summary": "总结", "main_claim": "", "secondary_claim": "",
            "events": [], "viewpoints": [], "discussion": {},
        }, {
            "provider": "unit-test", "model": "none", "prompt_version": "test",
            "input_sha256": "a" * 64, "usage": {},
        }

    def persist_analysis(self, archive, topic_key, analysis, provenance):
        self.persisted += 1

    def review(self, candidate):
        self.reviews += 1
        issues = [] if self.decision == "pass" else [{"field": "summary", "reason": "无证据"}]
        return {"decision": self.decision, "issues": issues}, {
            "provider": "unit-test", "model": "none", "prompt_version": "test",
            "input_sha256": "b" * 64, "usage": {},
        }


class Store:
    def __init__(self, reviewer, pending=True):
        self.reviewer = reviewer
        self.pending = pending
        self.records = []
        self.timeline_value = {"topic_count": 0}

    def pending_topics(self, service, limit, revise_retries=1):
        return [("topic-a", copy.deepcopy(CONTEXT))] if self.pending else []

    def record_review(self, topic_key, candidate, review, provenance):
        self.records.append(review)
        if review["decision"] != "pass":
            return {"published": False}
        candidate["provenance"]["final_review"] = {
            **provenance, "decision": "pass", "issues": [], "reviewed_at": "2026-12-06T00:00:00+00:00",
        }
        self.timeline_value = {"topic_count": 1}
        return {"published": True, "payload": candidate}

    def export_timeline(self, directory):
        (Path(directory) / "timeline.json").write_text('{"schema_version":"deep_read_timeline.v1","topic_count":0,"topics":[]}', encoding="utf-8")

    def timeline(self):
        return self.timeline_value


class DeepReadPipelineTests(unittest.TestCase):
    def make_pipeline(self, directory, decision="pass", pending=True):
        reviewer = Reviewer(decision)
        pipeline = DeepReadPipeline(type("Archive", (), {"transport": object()})(), directory=directory, reviewer=reviewer)
        pipeline.store = Store(reviewer, pending)
        pipeline.service = type("Service", (), {
            "build": lambda self, key, public_only=True: copy.deepcopy(CONTEXT),
            "merge_analysis_candidate": lambda self, context, analysis, provenance: copy.deepcopy(context),
        })()
        return pipeline, reviewer

    def test_two_independent_calls_pass_then_write(self):
        with tempfile.TemporaryDirectory() as directory:
            pipeline, reviewer = self.make_pipeline(directory)
            result = pipeline.run()
            self.assertEqual((reviewer.audits, reviewer.reviews), (1, 1))
            self.assertEqual(reviewer.persisted, 1)
            self.assertEqual((result["audited"], result["published"], result["failed"]), (1, 1, 0))
            saved = json.loads((Path(directory) / "topic-a.json").read_text(encoding="utf-8"))
            self.assertTrue(public_deep_read(saved))

    def test_rejected_review_is_recorded_but_not_exported(self):
        with tempfile.TemporaryDirectory() as directory:
            pipeline, reviewer = self.make_pipeline(directory, "reject")
            result = pipeline.run()
            self.assertEqual((result["published"], result["rejected"]), (0, 1))
            self.assertEqual(reviewer.persisted, 0)
            self.assertFalse((Path(directory) / "topic-a.json").exists())
            self.assertEqual(pipeline.store.records[0]["decision"], "reject")

    def test_no_new_evidence_means_no_model_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            pipeline, reviewer = self.make_pipeline(directory, pending=False)
            result = pipeline.run()
            self.assertEqual(result["candidates"], 0)
            self.assertEqual((reviewer.audits, reviewer.reviews), (0, 0))

    def test_configuration_is_explicit_and_safe_failure_does_not_raise(self):
        with self.assertRaisesRegex(ValueError, "MOONSHOT_API_KEY"):
            install_from_env(type("App", (), {"_SEARCH_ARCHIVE": object()})(), environ={"DIGEST_DEEP_READ_ENABLED": "1"})
        self.assertFalse(run_safely(type("App", (), {"_DEEP_READ": None})())["enabled"])

    def test_real_merge_repairs_wrong_source_before_final_review(self):
        from backend.deep_read import DeepReadService
        original = {
            "topic": {"topic_key": "topic-a", "title": "主题"},
            "events": [{"event_key": "event-a", "sources": [
                {"raw_item_id": 1, "content_text": "不相关原文"},
                {"raw_item_id": 2, "content_text": "真正   原文"},
            ]}],
            "viewpoints": [],
            "provenance": {"event_ai": {}, "viewpoint_ai": {}, "search_ingests": []},
        }
        with tempfile.TemporaryDirectory() as directory:
            pipeline, reviewer = self.make_pipeline(directory, "revise")
            pipeline.service = DeepReadService(object())
            pipeline.store.pending_topics = lambda *a, **k: [("topic-a", original)]
            reviewer.audit = lambda context: ({
                "summary": "总结", "events": [], "discussion": {},
                "viewpoints": [{"label": "甲派", "claim": "主张", "stance": "a",
                                "source_item_ids": [1], "excerpt": "真正 原文"}],
            }, {"provider": "unit-test"})
            reviewed = {}
            reviewer.review = lambda candidate: (
                reviewed.setdefault("candidate", candidate),
                {"decision": "revise", "issues": [{"field": "summary", "reason": "需修改"}]},
                {"provider": "unit-test"},
            )[1:]
            result = pipeline.run()
            self.assertEqual(result["rejected"], 1)
            sources = reviewed["candidate"]["viewpoints"][0]["sources"]
            self.assertEqual([source["raw_item_id"] for source in sources], [2])
            self.assertEqual(reviewed["candidate"]["provenance"]["evidence_guard"]["status"], "passed")

    def test_invalid_candidate_is_blocked_before_spending_review_quota(self):
        with tempfile.TemporaryDirectory() as directory:
            pipeline, reviewer = self.make_pipeline(directory)
            invalid = copy.deepcopy(CONTEXT)
            invalid["events"][0]["sources"][0]["content_text"] = "甲来源原文"
            invalid["viewpoints"] = [{"sources": [
                {"raw_item_id": 1, "content_text": "甲来源原文", "excerpt": "乙来源原文"},
            ]}]
            pipeline.service.merge_analysis_candidate = lambda *args: invalid
            result = pipeline.run()
            self.assertEqual(result["failed"], 1)
            self.assertEqual(reviewer.reviews, 0)
            self.assertEqual(pipeline.store.records, [])
            self.assertIn("evidence guard blocked", result["errors"][0]["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
