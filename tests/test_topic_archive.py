import unittest
import pathlib
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from backend.topic_archive import (
    ZhihuTopicArchive, normalize_item, parse_source_time,
)


class RecordingTransport:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.queries = []
        self.writes = []

    def query(self, sql):
        self.queries.append(sql)
        if not self.results:
            raise AssertionError("unexpected query: " + sql)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def execute(self, sql):
        self.writes.append(sql)


PAYLOAD = {
    "Items": [{
        "Title": "O'Reilly'); DROP TABLE digest.topics;-- 合成热点",
        "Url": "https://www.zhihu.com/question/123/answer/456",
        "ContentText": "原始摘要与未知字段都必须保留",
        "VoteUpCount": 42,
        "AuthorName": "测试作者",
        "AuthorityLevel": "normal",
        "EditTime": "2026-12-05 10:20:30",
        "UnexpectedFutureField": {"keep": ["完整", 1]},
    }],
    "NextPage": "opaque-future-value",
}


class NormalizationTests(unittest.TestCase):
    def test_ids_raw_payload_and_source_time_are_preserved(self):
        item = normalize_item(PAYLOAD["Items"][0], 1)
        self.assertEqual(item["question_id"], "123")
        self.assertEqual(item["answer_id"], "456")
        self.assertEqual(item["source_time_precision"], "second")
        self.assertEqual(item["raw_payload"], PAYLOAD["Items"][0])
        self.assertEqual(item["item_key"], "answer:456")

    def test_unknown_and_minute_time_have_honest_precision(self):
        self.assertEqual(parse_source_time("bad")["precision"], "unknown")
        self.assertEqual(parse_source_time("2026-12-05T10:20")["precision"], "minute")
        day = parse_source_time("2026-12-05")
        self.assertEqual((day["at"], day["on"], day["precision"]),
                         (None, "2026-12-05", "day"))


class ArchiveTests(unittest.TestCase):
    def test_capture_is_atomic_and_edit_time_is_not_occurrence_time(self):
        transport = RecordingTransport([[], [], [], [], [{"id": "7", "item_count": 1}]])
        result = ZhihuTopicArchive(transport).capture(
            PAYLOAD, query="合成查询", count=8, ingest_key="acceptance-one",
            captured_at="2026-12-05T10:21:00+00:00", acceptance_only=True,
        )
        self.assertEqual(result["ingest_id"], 7)
        self.assertFalse(result["deduplicated"])
        self.assertEqual(len(transport.writes), 1)
        sql = transport.writes[0]
        self.assertTrue(sql.startswith("BEGIN;"))
        self.assertTrue(sql.endswith("COMMIT;"))
        self.assertIn("UnexpectedFutureField", sql)
        self.assertIn("NextPage", sql)
        self.assertIn("O''Reilly''); DROP TABLE", sql)
        self.assertIn("2026-12-05 10:20:30", sql)
        self.assertIn("occurred_precision", sql)
        event_insert = sql.split("INSERT INTO digest.topic_events", 1)[1].split(
            "INSERT INTO digest.event_sources", 1,
        )[0]
        self.assertIn("'unknown'", event_insert)
        self.assertNotIn("2026-12-05 10:20:30", event_insert)

    def test_duplicate_ingest_returns_without_writes(self):
        payload_hash = __import__("backend.run_state", fromlist=["sha256_json"]).sha256_json(PAYLOAD)
        transport = RecordingTransport([[{
            "id": "7", "item_count": 1, "raw_payload_sha256": payload_hash,
        }]])
        result = ZhihuTopicArchive(transport).capture(
            PAYLOAD, query="合成查询", count=8, ingest_key="same-key",
            captured_at="2026-12-05T10:21:00+00:00",
        )
        self.assertTrue(result["deduplicated"])
        self.assertEqual(transport.writes, [])
        self.assertEqual(len(transport.queries), 1)

    def test_reused_key_with_different_payload_is_rejected(self):
        transport = RecordingTransport([[{
            "id": "7", "item_count": 1, "raw_payload_sha256": "0" * 64,
        }]])
        with self.assertRaisesRegex(ValueError, "different payload"):
            ZhihuTopicArchive(transport).capture(
                PAYLOAD, query="合成查询", count=8, ingest_key="same-key",
                captured_at="2026-12-05T10:21:00+00:00",
            )
        self.assertEqual(transport.writes, [])

    def test_exact_question_match_reuses_existing_event(self):
        transport = RecordingTransport([
            [], [{"identity_key": "question:123", "topic_key": "topic-existing"}],
            [{"id": "8", "item_count": 1}],
        ])
        ZhihuTopicArchive(transport).capture(
            PAYLOAD, query="合成查询", count=8, ingest_key="matched",
            captured_at="2026-12-05T10:21:00+00:00",
        )
        sql = transport.writes[0]
        self.assertIn("topic-existing", sql)
        self.assertIn("question:123", sql)
        self.assertIn("exact_question", sql)
        self.assertIn("'accepted'", sql)

    def test_embedding_failure_is_contained_and_vectors_remain_null(self):
        class BrokenEmbedder:
            model = "mock-model"
            def embed_many(self, texts):
                raise RuntimeError("synthetic outage")

        logs = []
        transport = RecordingTransport([[], [], [], [], [{"id": "7", "item_count": 1}]])
        result = ZhihuTopicArchive(transport, embedder=BrokenEmbedder(), logger=logs.append).capture(
            PAYLOAD, query="合成查询", count=8, ingest_key="embedding-down",
            captured_at="2026-12-05T10:21:00+00:00",
        )
        self.assertEqual(result["embedding_status"], "failed")
        self.assertIn("embedding_error", transport.writes[0])
        self.assertIn("NULL,NULL,NULL", transport.writes[0])
        self.assertTrue(logs)

    def test_embedding_recall_only_inserts_proposed_candidate(self):
        transport = RecordingTransport([[{
            "topic_key": "topic-b", "title": "候选主题", "similarity_score": "0.91",
        }]])
        candidates = ZhihuTopicArchive(transport).recall_embedding_candidates(11)
        self.assertEqual(candidates[0]["status"], "proposed")
        sql = transport.writes[0]
        self.assertIn("'embedding','proposed'", sql)
        self.assertIn("requires_review", sql)
        self.assertNotIn("event_sources", sql)
        self.assertNotIn("'accepted'", sql)

    def test_low_score_candidate_is_not_written(self):
        transport = RecordingTransport([[{
            "topic_key": "topic-b", "title": "候选主题", "similarity_score": "0.2",
        }]])
        self.assertEqual(ZhihuTopicArchive(transport).recall_embedding_candidates(11), [])
        self.assertEqual(transport.writes, [])

    def test_ai_analysis_persists_time_and_same_topic_evidence(self):
        transport = RecordingTransport([
            [{"id": 1}], [{"event_key": "event-a"}], [{"id": 11}],
        ])
        analysis = {
            "summary": "AI 总结", "main_claim": "主论点", "secondary_claim": "副论点",
            "events": [{"event_key": "event-a", "title": "", "summary": "摘要",
                        "occurred_on": "2026-01-02"}],
            "viewpoints": [{"label": "甲派", "claim": "主张", "stance": "a",
                            "source_item_ids": [11], "excerpt": "原文"}],
            "discussion": {"prompt": "讨论", "url": "javascript:bad"},
        }
        ZhihuTopicArchive(transport).apply_ai_analysis(
            "topic-a", analysis, provenance={"provider": "mock", "input_sha256": "a" * 64},
        )
        sql = transport.writes[0]
        self.assertIn("AI 总结", sql)
        self.assertIn("2026-01-02", sql)
        self.assertIn("viewpoints", sql)
        self.assertIn("discussion_url=NULL", sql)
        self.assertNotIn("title=''", sql)

    def test_ai_analysis_rejects_cross_topic_source_before_write(self):
        transport = RecordingTransport([
            [{"id": 1}], [{"event_key": "event-a"}], [{"id": 11}],
        ])
        analysis = {"viewpoints": [{"label": "甲派", "claim": "主张", "source_item_ids": [999]}]}
        with self.assertRaisesRegex(ValueError, "same topic"):
            ZhihuTopicArchive(transport).apply_ai_analysis(
                "topic-a", analysis, provenance={"provider": "mock"},
            )
        self.assertEqual(transport.writes, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
