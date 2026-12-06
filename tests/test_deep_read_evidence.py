import copy
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.deep_read import (
    DeepReadService, normalize_analysis_evidence, validate_candidate_evidence,
)


def context(texts):
    return {
        "topic": {"topic_key": "topic-a", "title": "主题"},
        "events": [{"event_key": "event-a", "title": "事件", "sources": [
            {"raw_item_id": index, "content_text": text, "url": f"https://www.zhihu.com/question/123/answer/{index}"}
            for index, text in enumerate(texts, 1)
        ]}],
        "viewpoints": [],
        "provenance": {"event_ai": {}, "viewpoint_ai": {}, "search_ingests": []},
    }


def analysis(source_ids, excerpt):
    return {
        "summary": "总结", "main_claim": "", "secondary_claim": "", "events": [],
        "viewpoints": [{"label": "甲派", "claim": "主张", "stance": "a",
                        "source_item_ids": source_ids, "excerpt": excerpt}],
        "discussion": {},
    }


class EvidenceNormalizationTests(unittest.TestCase):
    def test_unicode_whitespace_and_unique_hit_repair_wrong_source_id(self):
        original = context(["不相关原文", "第一段。\n\n真正   原文\t在这里。"])
        corrected = normalize_analysis_evidence(original, analysis([1], "真正\n原文 在这里。"))
        viewpoint = corrected["viewpoints"][0]
        self.assertEqual(viewpoint["source_item_ids"], [2])
        self.assertEqual(viewpoint["excerpt"], "真正 原文 在这里。")
        self.assertEqual(original["viewpoints"] if "viewpoints" in original else [], [])
        candidate = DeepReadService(object()).merge_analysis_candidate(
            original, corrected, {"provider": "test"})
        self.assertEqual(candidate["viewpoints"][0]["sources"][0]["raw_item_id"], 2)
        self.assertEqual(candidate["viewpoints"][0]["sources"][0]["excerpt"], "真正 原文 在这里。")

    def test_ambiguous_excerpt_falls_back_to_first_declared_source(self):
        original = context(["重复句子。第一段其余内容。", "重复句子。另一段。"])
        corrected = normalize_analysis_evidence(original, analysis([2, 1], "重复句子"))
        viewpoint = corrected["viewpoints"][0]
        self.assertEqual(viewpoint["source_item_ids"], [2, 1])
        self.assertEqual(viewpoint["excerpt"], "重复句子")

    def test_non_matching_or_ambiguous_quote_uses_deterministic_source_excerpt(self):
        original = context(["首段 原文。\n\n第二段不应进入。", "首段 原文。另一来源"])
        corrected = normalize_analysis_evidence(original, analysis([1], "模型编造的话"))
        viewpoint = corrected["viewpoints"][0]
        self.assertEqual(viewpoint["source_item_ids"], [1])
        self.assertEqual(viewpoint["excerpt"], "首段 原文。")

    def test_empty_source_text_and_cross_topic_id_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "non-empty source text"):
            normalize_analysis_evidence(context(["", "  "]), analysis([1], "不存在"))
        from backend.kimi_audit import KimiAuditError, validate_analysis
        with self.assertRaisesRegex(KimiAuditError, "fabricated or cross-topic"):
            validate_analysis(analysis([999], "有效原文"), context(["有效原文"]))

    def test_duplicate_urls_do_not_create_new_source_identity(self):
        original = context(["相同链接", "相同链接"])
        for source in original["events"][0]["sources"]:
            source["url"] = "https://www.zhihu.com/question/123"
        corrected = normalize_analysis_evidence(original, analysis([1], "不存在"))
        self.assertEqual(corrected["viewpoints"][0]["source_item_ids"], [1])
        self.assertEqual(corrected["viewpoints"][0]["excerpt"], "相同链接")

    def test_final_candidate_guard_rejects_cross_source_excerpt(self):
        original = context(["甲来源原文", "乙来源原文"])
        corrected = normalize_analysis_evidence(original, analysis([1, 2], "乙来源原文"))
        candidate = DeepReadService(object()).merge_analysis_candidate(
            original, corrected, {"provider": "test"})
        self.assertEqual([s["raw_item_id"] for s in candidate["viewpoints"][0]["sources"]], [2])
        self.assertEqual(candidate["provenance"]["evidence_guard"]["status"], "passed")
        validate_candidate_evidence(candidate)
        candidate["viewpoints"][0]["sources"].append({
            "raw_item_id": 1, "content_text": "甲来源原文", "excerpt": "乙来源原文",
        })
        with self.assertRaisesRegex(ValueError, "evidence guard blocked"):
            validate_candidate_evidence(candidate)


if __name__ == "__main__":
    unittest.main(verbosity=2)
