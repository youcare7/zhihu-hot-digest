import json
import tempfile
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.deep_read import DeepReadService


class RecordingTransport:
    def __init__(self, results):
        self.results = list(results)
        self.queries = []
        self.writes = []

    def query(self, sql):
        self.queries.append(sql)
        if not self.results:
            raise AssertionError("unexpected query: " + sql)
        return self.results.pop(0)

    def execute(self, sql):
        self.writes.append(sql)


def rows():
    topic = {
        "id": 1, "topic_key": "topic-a", "title": "主题", "normalized_title": "主题",
        "summary": "AI 总结", "main_claim": "主论点", "secondary_claim": "副论点",
        "discussion_prompt": "讨论问题", "discussion_url": "javascript:unsafe",
        "ai_provenance": {"provider": "mock"},
    }
    event = {
        "id": 2, "event_key": "event-a", "title": "事件", "summary": "摘要",
        "occurred_at": None, "occurred_on": "2026-01-02", "occurred_precision": "day",
        "ai_provenance": {"provider": "mock"},
    }
    source = {
        "event_id": 2, "raw_item_id": 11, "source_title": "来源标题",
        "url": "https://www.zhihu.com/question/123/answer/456", "content_text": "原文",
        "question_id": "123", "answer_id": "456", "author_name": "作者",
        "vote_up_count": 42, "authority_level": "normal", "source_updated_at": None,
        "source_updated_on": None, "source_time_precision": "unknown",
        "raw_payload_sha256": "a" * 64, "captured_at": "2026-12-05T10:00:00+00:00",
        "ingest_key": "ingest-a", "acceptance_only": "false", "relation": "primary",
        "evidence_note": "证据",
    }
    viewpoint = {
        "id": 3, "viewpoint_key": "view-a", "label": "甲派", "claim": "主张",
        "stance": "a", "sort_order": 1, "ai_provenance": {"provider": "mock"},
    }
    viewpoint_source = dict(source)
    viewpoint_source.pop("event_id")
    viewpoint_source.update({"viewpoint_id": 3, "relation": "supports", "excerpt": "原文"})
    return [[topic], [event], [source], [viewpoint], [viewpoint_source]]


class DeepReadTests(unittest.TestCase):
    def test_contract_keeps_time_precision_sources_and_viewpoints(self):
        transport = RecordingTransport(rows())
        result = DeepReadService(transport).build("topic-a")
        self.assertEqual(result["schema_version"], "deep_read.v1")
        self.assertEqual(result["summary"], "AI 总结")
        self.assertEqual(result["events"][0]["occurred_on"], "2026-01-02")
        self.assertEqual(result["events"][0]["time_precision"], "day")
        self.assertIsNone(result["events"][0]["occurred_at"])
        self.assertEqual(result["events"][0]["sources"][0]["raw_item_id"], 11)
        self.assertEqual(result["viewpoints"][0]["sources"][0]["excerpt"], "原文")
        self.assertIsNone(result["discussion"]["url"])
        self.assertEqual(result["provenance"]["topic_ai"], {"provider": "mock"})
        self.assertIn("ORDER BY occurred_on ASC NULLS LAST", transport.queries[1])

    def test_acceptance_rows_are_excluded_from_public_export(self):
        transport = RecordingTransport([[{
            "id": 1, "topic_key": "topic-a", "title": "主题", "normalized_title": "主题",
            "summary": "", "main_claim": "", "secondary_claim": "", "discussion_prompt": "",
            "discussion_url": None, "ai_provenance": {},
        }], [], [], [], []])
        with self.assertRaisesRegex(ValueError, "no public search evidence"):
            DeepReadService(transport).build("topic-a")
        self.assertIn("si.acceptance_only=FALSE", transport.queries[2])

    def test_atomic_export_creates_versioned_json(self):
        transport = RecordingTransport(rows())
        with tempfile.TemporaryDirectory() as directory:
            path = DeepReadService(transport).export("topic-a", directory)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["topic"]["topic_key"], "topic-a")
            self.assertEqual(path.parent, Path(directory))

    def test_path_traversal_topic_key_is_rejected_before_query(self):
        transport = RecordingTransport([])
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "unsafe topic_key"):
                DeepReadService(transport).export("../escape", directory)
        self.assertEqual(transport.queries, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
