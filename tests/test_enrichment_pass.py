# -*- coding: utf-8 -*-
"""互动组件富化 pass 回归测试（锐评/站队/吃瓜/楼上导读，2026-11-26）。

运行：python tests/test_enrichment_pass.py（在仓库根目录下）
"""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402
from tests._app_state import AppStateTestCase  # noqa: E402


def dispute_item():
    return {
        "rank": 1, "title": "测试热点", "type": "dispute", "claim_type": "fact",
        "background": "背景说明", "focus": "争论焦点", "consensus": "双方共识",
        "sides": [{"label": "甲方", "claim": "口径一"}, {"label": "乙方", "claim": "口径二"}],
        "gap": "缺官方附表",
    }


def consensus_item():
    return {
        "rank": 2, "title": "共识热点", "type": "consensus", "background": "背景说明",
        "focus": "焦点", "consensus": "站内结论", "sides": [], "gap": "缺口",
    }


ENRICH_OUT = {
    "punch": "一句足够锋利的锐评",
    "vote": {"blue": "甲派说法", "orange": "乙派说法", "melon": "旁观吃瓜"},
    "quotes": ["吃瓜金句一", "吃瓜金句二"],
    "lou": {
        "angle": "没人提过的切入角度",
        "tips": ["开篇金句", "提纲二", "提纲三"],
        "personas": {"考研党": "视角一", "上班族": "视角二", "业内人士": "视角三"},
    },
}


class TestEnrichmentPass(AppStateTestCase):
    def setUp(self):
        super().setUp()
        app.RETRY_WAIT = 0
        app.RETRY_TIMES = 1
        app.QUOTA_GUARD_DISABLED = False
        app.MOCK_MODE = False
        app.GEN_BUDGET_SECONDS = 0
        app._GEN_DEADLINE = 0.0
        app._QUOTA = app.QuotaGuard(self.tmp_path / "quota.json")
        app.QUOTA_LIMITS.update({"hot_list": 100, "search": 2000, "zhida": 50,
                                 "model_alt": 500, "web_search": 0})
        self.calls = []

    def _chat_once(self, url, headers, payload, label):
        self.calls.append({"label": label, "prompt": payload["messages"][0]["content"]})
        return json.dumps(ENRICH_OUT, ensure_ascii=False)

    def test_dispute_item_gets_all_components(self):
        app._chat = self._chat_once
        item = dispute_item()
        app._run_enrichment_pass([item])
        self.assertEqual(item["punch"], "一句足够锋利的锐评")
        self.assertEqual(item["vote"]["blue"], "甲派说法")
        self.assertEqual(item["quotes"], ["吃瓜金句一", "吃瓜金句二"])
        self.assertEqual(item["lou"]["angle"], "没人提过的切入角度")
        self.assertEqual(len(item["lou"]["tips"]), 3)
        self.assertEqual(set(item["lou"]["personas"]), set(app.LOU_PERSONAS))
        # 恰好 1 次直答调用（无重试）
        self.assertEqual(len(self.calls), 1)
        # prompt 必须带上双方立场与「不编造/不出 URL」红线
        self.assertIn("【甲方·甲方】", self.calls[0]["prompt"])
        self.assertIn("不得输出任何 URL", self.calls[0]["prompt"])

    def test_consensus_item_no_vote_or_quotes(self):
        app._chat = self._chat_once
        item = consensus_item()
        app._run_enrichment_pass([item])
        self.assertEqual(item["punch"], "一句足够锋利的锐评")
        self.assertNotIn("vote", item)
        self.assertNotIn("quotes", item)
        self.assertIn("lou", item)
        self.assertNotIn('"vote"', self.calls[0]["prompt"])

    def test_bad_json_retried_once_then_success(self):
        responses = ["这不是 JSON", json.dumps(ENRICH_OUT, ensure_ascii=False)]

        def flaky(url, headers, payload, label):
            self.calls.append(1)
            return responses[len(self.calls) - 1]

        app._chat = flaky
        item = dispute_item()
        app._run_enrichment_pass([item])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(item["punch"], "一句足够锋利的锐评")

    def test_bare_quotes_in_model_text_are_conservatively_escaped(self):
        expected = json.loads(json.dumps(ENRICH_OUT, ensure_ascii=False))
        expected["punch"] = '锐评中的"英文引号"必须保留'
        expected["vote"]["blue"] = '甲方说"设计目标"，但不能丢掉原文'
        malformed = json.dumps(expected, ensure_ascii=False)
        malformed = malformed.replace('\\"英文引号\\"', '"英文引号"')
        malformed = malformed.replace('\\"设计目标\\"', '"设计目标"')
        with self.assertRaises(json.JSONDecodeError):
            json.loads(malformed)
        self.assertEqual(app.extract_json(malformed), expected)
        sanitized = app._sanitize_enrichment(app.extract_json(malformed), dispute_item())
        self.assertEqual(sanitized["punch"], expected["punch"])
        self.assertEqual(sanitized["vote"]["blue"], expected["vote"]["blue"])

    def test_quote_repair_does_not_accept_broken_json_structure(self):
        with self.assertRaises(app.UpstreamError):
            app.extract_json('{"punch":"合法开头" "lou":{}}')

    def test_persistent_bad_json_keeps_item_healthy(self):
        def broken(url, headers, payload, label):
            self.calls.append(1)
            return "{broken"

        app._chat = broken
        item = dispute_item()
        app._run_enrichment_pass([item])
        self.assertEqual(len(self.calls), 2)  # 重试一次后放弃
        self.assertNotIn("punch", item)
        self.assertEqual(item["background"], "背景说明")  # 条目本身绝不降级
        self.assertEqual(item["type"], "dispute")

    def test_quota_exhaustion_stops_pass_early(self):
        app._QUOTA = app.QuotaGuard(self.tmp_path / "quota0.json")
        app.QUOTA_LIMITS.update({"zhida": 0})
        app._chat = self._chat_once
        first, second = dispute_item(), consensus_item()
        second["rank"] = 3
        app._run_enrichment_pass([first, second])
        self.assertEqual(self.calls, [])  # 配额守卫在调用前拦截
        self.assertNotIn("punch", first)
        self.assertNotIn("punch", second)

    def test_degraded_item_skipped_without_call(self):
        app._chat = self._chat_once
        item = dispute_item()
        item["background"] = app.NO_BACKGROUND
        app._run_enrichment_pass([item])
        self.assertEqual(self.calls, [])
        self.assertNotIn("punch", item)

    def test_existing_components_not_clobbered_when_model_omits(self):
        def no_vote(url, headers, payload, label):
            self.calls.append(1)
            out = {"punch": "新锐评", "lou": ENRICH_OUT["lou"]}  # 模型漏了 vote/quotes
            return json.dumps(out, ensure_ascii=False)

        app._chat = no_vote
        item = dispute_item()
        item["vote"] = {"blue": "旧蓝", "orange": "旧橙", "melon": "旧瓜"}
        item["quotes"] = ["旧金句一", "旧金句二"]
        app._run_enrichment_pass([item])
        self.assertEqual(item["punch"], "新锐评")          # 缺的补上
        self.assertEqual(item["vote"]["blue"], "旧蓝")      # 已有的不被空覆盖
        self.assertEqual(item["quotes"], ["旧金句一", "旧金句二"])

    def test_mock_mode_skips_pass(self):
        app.MOCK_MODE = True
        app._chat = self._chat_once
        item = dispute_item()
        app._run_enrichment_pass([item])
        self.assertEqual(self.calls, [])
        self.assertNotIn("punch", item)

    def test_sanitize_drops_dirty_types(self):
        raw = {
            "punch": ["不是字符串"],
            "vote": "不是对象",
            "quotes": ["只有一条"],
            "lou": {"angle": "角度", "tips": "不是列表",
                    "personas": {"考研党": "只有一个人"}},
        }
        out = app._sanitize_enrichment(raw, dispute_item())
        self.assertEqual(out, {})

        raw2 = {
            "punch": "锐评",
            "vote": {"blue": "蓝", "orange": "橙", "melon": None},
            "quotes": ["一", "二", "三"],
        }
        out2 = app._sanitize_enrichment(raw2, dispute_item())
        self.assertNotIn("vote", out2)          # melon 缺失 → 整组丢弃
        self.assertEqual(out2["quotes"], ["一", "二"])  # 只保留 2 条
        self.assertEqual(out2["punch"], "锐评")

    def test_long_text_clipped_to_limits(self):
        raw = {
            "punch": "长" * 100,
            "lou": {"angle": "角" * 100,
                    "tips": ["提" * 100],
                    "personas": {n: "人" * 100 for n in app.LOU_PERSONAS}},
        }
        out = app._sanitize_enrichment(raw, consensus_item())
        self.assertLessEqual(len(out["punch"]), app.PUNCH_MAX)
        self.assertLessEqual(len(out["lou"]["angle"]), app.LOU_ANGLE_MAX)
        self.assertLessEqual(len(out["lou"]["tips"][0]), app.LOU_TIP_MAX)
        for v in out["lou"]["personas"].values():
            self.assertLessEqual(len(v), app.LOU_PERSONA_MAX)

    def test_enrich_prompt_only_includes_present_material(self):
        item = consensus_item()
        item["consensus"] = ""
        item["gap"] = app.EMPTY_GAP
        prompt = app._build_enrich_prompt(item, False)
        self.assertNotIn("【共识底座】", prompt)
        self.assertNotIn("【待补拼图】", prompt)
        self.assertNotIn("【甲方·", prompt)

    def test_deadline_extension_contract(self):
        # 已过期/禁用的 deadline：扩展后给足追加预算；禁用（0）保持禁用
        app._GEN_DEADLINE = time.monotonic() - 10
        app._extend_deadline_for_enrichment()
        self.assertGreater(app._GEN_DEADLINE, time.monotonic())
        self.assertLessEqual(
            app._GEN_DEADLINE - time.monotonic(), app.ENRICH_BUDGET_SECONDS + 1)

        app._GEN_DEADLINE = 0.0
        app._extend_deadline_for_enrichment()
        self.assertEqual(app._GEN_DEADLINE, 0.0)

    def test_enrichment_runs_after_main_gen_exhausted_budget(self):
        """065 线上事故回归：主生成耗尽整批预算后，富化仍须执行。"""
        app._chat = self._chat_once
        # 未扩展 deadline（旧行为）：第一次富化调用即被预算打断，0 消耗 0 产出
        app._GEN_DEADLINE = time.monotonic() - 1
        broken = dispute_item()
        app._run_enrichment_pass([broken])
        self.assertNotIn("punch", broken)
        self.assertEqual(self.calls, [])
        # build_brief 尾部先扩展再富化（新行为）：组件正常产出
        app._GEN_DEADLINE = time.monotonic() - 1
        app._extend_deadline_for_enrichment()
        fixed = dispute_item()
        app._run_enrichment_pass([fixed])
        self.assertEqual(fixed["punch"], "一句足够锋利的锐评")
        self.assertEqual(len(self.calls), 1)


    # ---- 2026-11-27：富化配额底线 ----
    def test_reserve_skips_enrichment_when_remaining_below_threshold(self):
        app._chat = self._chat_once
        app.ENRICH_QUOTA_RESERVE = 20
        app.QUOTA_LIMITS.update({"zhida": 80})
        for _ in range(61):              # 已用 61 次 → 剩余 19 < 20
            app._QUOTA.attempt("zhida")
        first, second = dispute_item(), consensus_item()
        app._run_enrichment_pass([first, second])
        self.assertEqual(self.calls, [])
        self.assertNotIn("punch", first)
        self.assertEqual(app._QUOTA.used("zhida"), 61)   # 一次也没多花

    def test_reserve_allows_enrichment_at_threshold_and_stops_when_crossed(self):
        app._chat = self._chat_once
        app.ENRICH_QUOTA_RESERVE = 20
        app.QUOTA_LIMITS.update({"zhida": 80})
        for _ in range(59):              # 剩余 21 → 富化 1 条后剩 20 → 再 1 条后剩 19，停止
            app._QUOTA.attempt("zhida")
        items = [dict(consensus_item(), rank=r) for r in (1, 2, 3, 4)]
        app._run_enrichment_pass(items)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([("punch" in it) for it in items], [True, True, False, False])

    def test_reserve_zero_disables_threshold(self):
        app._chat = self._chat_once
        app.ENRICH_QUOTA_RESERVE = 0
        # 只测本底线开关：关掉 PR #16 的分层预算，否则剩 1 次会被核验预留（15 次）先拦下
        app.ZHIDA_ENRICH_BUDGET = 0
        app.ZHIDA_CROSSCHECK_BUDGET = 0
        app.QUOTA_LIMITS.update({"zhida": 5})
        for _ in range(4):
            app._QUOTA.attempt("zhida")
        item = consensus_item()
        app._run_enrichment_pass([item])
        self.assertEqual(item["punch"], "一句足够锋利的锐评")

    def test_reserve_ignored_when_quota_guard_disabled(self):
        app._chat = self._chat_once
        app.ENRICH_QUOTA_RESERVE = 20
        app.QUOTA_GUARD_DISABLED = True
        app.QUOTA_LIMITS.update({"zhida": 0})
        item = consensus_item()
        app._run_enrichment_pass([item])
        self.assertEqual(item["punch"], "一句足够锋利的锐评")

    def test_reserve_keeps_all_item_types_eligible(self):
        app._chat = self._chat_once
        app.ENRICH_QUOTA_RESERVE = 20
        app.QUOTA_LIMITS.update({"zhida": 80})
        verify = dict(consensus_item(), rank=3, type="verify")
        items = [dispute_item(), consensus_item(), verify]
        app._run_enrichment_pass(items)
        self.assertTrue(all(it.get("punch") for it in items))

if __name__ == "__main__":
    unittest.main()
