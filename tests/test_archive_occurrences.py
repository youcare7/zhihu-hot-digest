import copy
import json
import tempfile
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.archive_occurrences import collect_occurrences, question_id_from
from backend.deep_read_linking import backfill_brief_topic_keys, topic_question_index


class ArchiveOccurrenceTests(unittest.TestCase):
    def test_real_history_uses_question_id_and_preserves_unknown_hot_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for day, rank, kind in (("2026-12-04", 8, "verify"), ("2026-12-05", 3, "dispute")):
                (root / f"{day}.json").write_text(json.dumps({
                    "date": day, "source": "cache", "items": [{
                        "rank": rank, "title": "完全不同的标题也不影响 ID 匹配",
                        "question_url": "https://www.zhihu.com/question/123/answer/456",
                        "type": kind, "claim_type": "fact" if kind == "dispute" else "",
                    }],
                }), encoding="utf-8")
            (root / "2026-12-03.json").write_text(json.dumps({
                "date": "2026-12-03", "source": "demo", "items": [{
                    "rank": 1, "question_url": "https://www.zhihu.com/question/123",
                }],
            }), encoding="utf-8")
            (root / "2026-12-02.json").write_text(json.dumps({
                "date": "2026-12-02", "source": "cache", "items": [{
                    "rank": 1, "title": "同名也不能猜", "question_url": "",
                }],
            }), encoding="utf-8")
            occurrences = collect_occurrences(root, ["123"])
            self.assertEqual([row["date"] for row in occurrences], ["2026-12-04", "2026-12-05"])
            self.assertEqual(occurrences[0]["rank"], 8)
            self.assertIsNone(occurrences[0]["hot_text"])
            self.assertEqual(occurrences[1]["type"], "dispute")
            self.assertEqual(occurrences[1]["claim_type"], "fact")
            self.assertEqual(occurrences[1]["archive_url"], "/archive/2026-12-05/")

    def test_best_rank_per_day_and_invalid_files_are_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bad.json").write_text("not-json", encoding="utf-8")
            (root / "2026-12-05.json").write_text(json.dumps({
                "date": "2026-12-05", "source": "live", "items": [
                    {"rank": 9, "question_url": "https://www.zhihu.com/question/123", "heat": "123 万"},
                    {"rank": 2, "question_url": "https://www.zhihu.com/question/456"},
                ],
            }), encoding="utf-8")
            self.assertEqual(collect_occurrences(root, ["123", "456"])[0]["rank"], 2)
            self.assertEqual(collect_occurrences(root, ["123"])[0]["hot_text"], "123 万")


class BriefTopicLinkTests(unittest.TestCase):
    def timeline(self):
        return {"topics": [{
            "topic_key": "topic-a", "question_ids": ["123"],
            "provenance": {"final_review": {"decision": "pass", "issues": []}},
        }]}

    def test_unique_question_match_backfills_topic_key(self):
        brief = {"items": [{"question_url": "https://www.zhihu.com/question/123/answer/456"}]}
        self.assertEqual(backfill_brief_topic_keys(brief, self.timeline())["matched"], 1)
        self.assertEqual(brief["items"][0]["topic_key"], "topic-a")
        self.assertEqual(question_id_from(brief["items"][0]["question_url"]), "123")

    def test_title_and_ambiguous_question_never_merge(self):
        brief = {"items": [{"title": "topic-a", "question_url": ""}, {"question_url": "https://www.zhihu.com/question/999"}]}
        timeline = self.timeline()
        timeline["topics"].append(copy.deepcopy(timeline["topics"][0]) | {"topic_key": "topic-b"})
        self.assertEqual(backfill_brief_topic_keys(brief, timeline)["matched"], 0)
        self.assertNotIn("topic_key", brief["items"][0])
        self.assertEqual(topic_question_index(timeline), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
