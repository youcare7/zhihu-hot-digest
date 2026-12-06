import io
import json
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.kimi_audit import KimiAuditClient
from backend.topic_archive import ZhihuTopicArchive
from tests.test_topic_archive import PAYLOAD, RecordingTransport


class Reviewer:
    def __init__(self, decision="accept", fail=False):
        self.decision = decision
        self.fail = fail
        self.calls = []
    def review_topic_link(self, context):
        self.calls.append(context)
        if self.fail:
            raise RuntimeError("synthetic Kimi outage")
        return {"decision": self.decision, "reason": "原文指向同一具体事件"}, {
            "provider": "unit-test", "input_sha256": "a" * 64,
        }


def source_rows():
    return [[{"id": 11, "title": "新角度", "content_text": "同一事件的补充原文",
              "question_id": "999", "url": "https://www.zhihu.com/question/999"}],
            [{"event_id": 7, "identity_key": "question:123"}],
            [{"raw_item_id": 1, "title": "原事件", "content_text": "同一事件原始材料",
              "question_id": "123", "url": "https://www.zhihu.com/question/123"}]]


class TopicLinkReviewTests(unittest.TestCase):
    def make_archive(self, reviewer, candidates):
        archive = ZhihuTopicArchive(RecordingTransport(source_rows()), link_reviewer=reviewer)
        archive.recall_embedding_candidates = lambda *args, **kwargs: candidates
        return archive

    def candidates(self, count=1):
        return [{"topic_key": f"topic-{index}", "title": "同一事件", "similarity_score": 0.93,
                 "status": "proposed"} for index in range(count)]

    def test_accept_writes_event_source_and_ai_link_atomically(self):
        reviewer = Reviewer("accept")
        archive = self.make_archive(reviewer, self.candidates())
        result = archive.review_capture_links(5)
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(len(reviewer.calls), 1)
        sql = archive.transport.writes[0]
        self.assertIn("INSERT INTO digest.event_sources", sql)
        self.assertIn("'related'", sql)
        self.assertIn("'ai','accepted'", sql)
        self.assertIn("ai_accepted", sql)
        self.assertLessEqual(len(reviewer.calls[0]["candidate_topic"]["evidence"]), 3)

    def test_reject_never_writes_event_source(self):
        archive = self.make_archive(Reviewer("reject"), self.candidates())
        result = archive.review_capture_links(5)
        self.assertEqual(result["rejected"], 1)
        sql = archive.transport.writes[0]
        self.assertNotIn("INSERT INTO digest.event_sources", sql)
        self.assertIn("'ai','rejected'", sql)

    def test_ambiguous_candidates_and_reviewer_failure_do_not_merge(self):
        reviewer = Reviewer()
        ambiguous = self.make_archive(reviewer, self.candidates(2))
        result = ambiguous.review_capture_links(5)
        self.assertEqual(result["ambiguous"], 1)
        self.assertEqual(reviewer.calls, [])
        self.assertEqual(ambiguous.transport.writes, [])
        failed = self.make_archive(Reviewer(fail=True), self.candidates())
        result = failed.review_capture_links(5)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(failed.transport.writes, [])

    def test_zero_limit_does_not_query_or_call_model(self):
        reviewer = Reviewer()
        transport = RecordingTransport([])
        archive = ZhihuTopicArchive(transport, link_reviewer=reviewer, ai_link_max_per_capture=0)
        self.assertEqual(archive.review_capture_links(5)["status"], "disabled")
        self.assertEqual(transport.queries, [])
        self.assertEqual(reviewer.calls, [])

    def test_anchor_title_is_clean_and_does_not_change_source_payload(self):
        transport = RecordingTransport([[], [], [], [], [{"id": "7", "item_count": 1}]])
        ZhihuTopicArchive(transport).capture(
            PAYLOAD, query="搜索原句 - 知乎", count=8, ingest_key="anchor-title",
            captured_at="2026-12-05T10:21:00+00:00", anchor_question_id="123",
            anchor_title="干净热榜标题 - 知乎",
        )
        sql = transport.writes[0]
        self.assertIn("干净热榜标题", sql)
        self.assertNotIn("干净热榜标题 - 知乎", sql)
        self.assertIn("DO UPDATE SET title=EXCLUDED.title", sql)
        self.assertIn("anchor_title", sql)
        self.assertIn(PAYLOAD["Items"][0]["Title"].replace("'", "''"), sql)

    def test_kimi_topic_link_requires_explicit_accept_or_reject(self):
        def opener(request, timeout):
            body = {"choices": [{"message": {"content": '{"decision":"accept","reason":"同一事件原文"}'}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
            return io.BytesIO(json.dumps(body, ensure_ascii=False).encode("utf-8"))
        review, provenance = KimiAuditClient("test-key", opener=opener).review_topic_link({"source": {}})
        self.assertEqual(review["decision"], "accept")
        self.assertEqual(provenance["prompt_version"], "topic_link_review.v1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
