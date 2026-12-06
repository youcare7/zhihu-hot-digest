"""历史脉络时间轴门禁：日期规范化/解耦校验/词边界/场景闸门/预算让步/配额fail-closed/写回防退化。"""
from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import history_timeline as ht


class _Ledger:
    def __init__(self, remaining=100):
        self._remaining = remaining
        self.stages = {}

    def remaining(self, resource):
        return self._remaining

    def attempt(self, resource):
        return True

    def snapshot(self):
        return {"resources": {"search": {"stages": self.stages}}}

    def stage(self, name):
        @contextlib.contextmanager
        def _ctx():
            self.stages.setdefault(name, {"attempts": 0})
            self.stages[name]["attempts"] += 1
            yield
        return _ctx()


class HistoryTimelineTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    # ---------------- 日期规范化 ----------------
    def test_extract_occurrence_day_month_year_and_zeropad(self):
        self.assertEqual(ht.extract_occurrence("2024年1月10日 比特币 ETF 获批"), ("2024-01-10", "2024-01-10", "day"))
        self.assertEqual(ht.extract_occurrence("2024年1月 现货 ETF"), ("2024-01-00", "2024年1月", "month"))
        self.assertEqual(ht.extract_occurrence("2017年 大牛市"), ("2017-00-00", "2017年", "year"))
        self.assertEqual(ht.extract_occurrence("1998年 早期讨论"), ("1998-00-00", "1998年", "year"))
        self.assertEqual(ht.extract_occurrence("2024-1-5 减半"), ("2024-01-05", "2024-01-05", "day"))

    def test_extract_occurrence_none_without_real_date(self):
        # 严禁 EditTime 兜底：无真实发生时间→None（调用方丢弃候选）
        self.assertIsNone(ht.extract_occurrence("比特币刚刚大涨"))
        self.assertIsNone(ht.extract_occurrence(""))

    def test_extract_occurrence_rejects_invalid_month(self):
        occ = ht.extract_occurrence("2024年13月")
        self.assertTrue(occ is None or occ[2] != "month")

    # ---------------- 词边界截断 ----------------
    def test_clip_words_word_boundary(self):
        s = "比特币在2024年1月10日获批现货ETF，价格突破69000美元关口"
        out = ht.clip_words(s, 20)
        self.assertLessEqual(len(out), 20)

    def test_clip_words_short_passthrough(self):
        self.assertEqual(ht.clip_words("短句", 60), "短句")

    # ---------------- 实体/场景闸门 ----------------
    def test_history_title_core_strips_lead_and_price_tail(self):
        core = ht.history_title_core("如何看待比特币跌破69000美元，日内跌超2%")
        self.assertIn("比特币", core)
        self.assertNotIn("69000", core)
        self.assertNotIn("美元", core)

    def test_scene_gate_skips_one_off_brain_teaser(self):
        ok2, _ = ht.scene_gate("如果给你一百万你会怎么花")
        self.assertFalse(ok2)

    def test_scene_gate_accepts_finance(self):
        ok, kind = ht.scene_gate("比特币跌破69000美元")
        self.assertTrue(ok)
        self.assertEqual(kind, "finance")

    # ---------------- 解耦地面校验 ----------------
    def _cands(self):
        return [{"title": "2024年1月10日 比特币现货ETF获批",
                 "text": "2024年1月10日 比特币现货ETF获批，价格69000美元"}]

    def test_grounding_ok_pass(self):
        ev = [{"text": "比特币现货ETF获批，价格69000美元", "source_index": 1, "display_date": "2024-01-10"}]
        self.assertTrue(ht.timeline_grounding_ok(ev, self._cands(), "比特币跌破69000美元"))

    def test_grounding_ok_rejects_fabricated_number(self):
        ev = [{"text": "比特币价格99999美元", "source_index": 1, "display_date": "2024-01-10"}]
        self.assertFalse(ht.timeline_grounding_ok(ev, self._cands(), "比特币跌破69000美元"))

    def test_grounding_ok_rejects_bad_index(self):
        ev = [{"text": "x", "source_index": 9, "display_date": "2024-01-10"}]
        self.assertFalse(ht.timeline_grounding_ok(ev, self._cands(), "t"))

    # ---------------- 调度/预算/配额 ----------------
    def _fake_app(self, items=None, ledger=None, api_search=None):
        cache = self.tmp / "brief.json"
        cache.write_text(json.dumps({"date": "2026-12-06", "items": items or []}, ensure_ascii=False), encoding="utf-8")
        calls = []

        def _api_search(q, count, *, archive=True):
            calls.append({"q": q, "archive": archive})
            return api_search(q, count) if api_search else []

        app = SimpleNamespace(
            DATA_DIR=self.tmp,
            load_today_cache=lambda: json.loads(cache.read_text(encoding="utf-8")),
            cache_path=lambda: str(cache),
            atomic_write_json=lambda p, obj: Path(p).write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8"),
            today_str=lambda: "2026-12-06",
            api_search=_api_search,
            _QUOTA=ledger,
            _STATE_LOCK=threading.Lock(),
            _BRIEF_CACHE_KEY="k",
            _BRIEF_CACHE_DATA={"x": 1},
            _log=lambda *a, **k: None,
            MOONSHOT_API_KEY="",
            MOONSHOT_BASE_URL="https://api.moonshot.cn/v1",
            MOONSHOT_MODEL="kimi-k3.1-pro",
            _chat=lambda *a, **k: "",
            extract_json=lambda t: json.loads(t),
        )
        return app, calls, cache

    def _cfg(self, **kw):
        c = ht.HistoryConfig(enabled=True, budget_seconds=75.0, p1_enabled=False)
        for k, v in kw.items():
            setattr(c, k, v)
        return c

    def test_run_once_disabled(self):
        app, _, _ = self._fake_app()
        sch = ht.HistoryScheduler(app, ht.HistoryConfig(enabled=False), self.tmp, lambda *a: None)
        rep = sch.run_once()
        self.assertEqual(rep.stop_reason, "disabled")
        self.assertEqual(rep.published, 0)

    def test_run_once_curated(self):
        app, _, cache = self._fake_app(items=[{"rank": 1, "title": "比特币", "type": "dispute"}])
        d = json.loads(cache.read_text(encoding="utf-8")); d["provenance"] = "curated"
        cache.write_text(json.dumps(d), encoding="utf-8")
        sch = ht.HistoryScheduler(app, self._cfg(), self.tmp, lambda *a: None)
        self.assertEqual(sch.run_once().stop_reason, "curated")

    def test_budget_yield_fast(self):
        app, _, _ = self._fake_app(items=[{"rank": 1, "title": "比特币跌破69000美元", "type": "dispute"}])
        sch = ht.HistoryScheduler(app, self._cfg(budget_seconds=0.0), self.tmp, lambda *a: None)
        rep = sch.run_once()
        self.assertEqual(rep.stop_reason, "deadline_yield")
        self.assertEqual(rep.published, 0)

    def test_stage_left_fail_closed(self):
        app, _, _ = self._fake_app(ledger=None)
        sch = ht.HistoryScheduler(app, self._cfg(), self.tmp, lambda *a: None)
        self.assertEqual(sch._stage_left(), 0)

    def test_api_search_archive_false_and_publish(self):
        def search(q, count):
            return [{"Url": "https://zhuanlan.zhihu.com/p/1", "Title": "2024年1月10日 比特币现货ETF获批",
                     "ContentText": "2024年1月10日 比特币现货ETF获批，价格69000美元", "VoteCount": 100},
                    {"Url": "https://zhuanlan.zhihu.com/p/2", "Title": "2017年12月 比特币大牛市",
                     "ContentText": "2017年12月 比特币大牛市 价格20000美元", "VoteCount": 50}]
        app, calls, cache = self._fake_app(items=[{"rank": 1, "title": "比特币跌破69000美元", "type": "dispute"}],
                                          ledger=_Ledger(), api_search=search)
        sch = ht.HistoryScheduler(app, self._cfg(), self.tmp, lambda *a: None)
        rep = sch.run_once()
        self.assertEqual(rep.published, 1)
        self.assertTrue(calls)
        self.assertTrue(all(c["archive"] is False for c in calls))  # 硬断言 archive=False
        saved = json.loads(cache.read_text(encoding="utf-8"))
        payload = saved["items"][0]["history_timeline"]
        self.assertTrue(payload["events"])
        self.assertLessEqual(payload["chars"], 360)
        self.assertIsNone(app._BRIEF_CACHE_KEY)  # 写回后失效内存镜像

    def test_write_back_anti_degrade(self):
        app, _, cache = self._fake_app(items=[{"rank": 1, "title": "t", "question_url": "u"}])
        sch = ht.HistoryScheduler(app, self._cfg(), self.tmp, lambda *a: None)
        item = {"rank": 1, "title": "t", "question_url": "u"}
        sch._write_back(app, item, {"events": [1, 2, 3], "chars": 100})
        sch._write_back(app, item, {"events": [1], "chars": 10})  # 更弱→保留强
        saved = json.loads(cache.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["items"][0]["history_timeline"]["events"]), 3)


    # ---------------- 定稿 D4 / P1 / kind ----------------
    def test_rule_kind_from_template_and_keyword(self):
        self.assertEqual(ht.rule_kind("随便", "policy"), "policy")
        self.assertEqual(ht.rule_kind("比特币暴跌闪崩", ""), "down")
        self.assertEqual(ht.rule_kind("比特币大涨新高", ""), "up")

    def test_same_question_id_dropped_at_structuring(self):
        def search(q, count):
            return [{"Url": "https://www.zhihu.com/question/123/answer/1", "Title": "2024年1月10日 比特币ETF",
                     "ContentText": "2024年1月10日 比特币ETF 价格69000美元", "VoteCount": 10},
                    {"Url": "https://www.zhihu.com/question/456/answer/2", "Title": "2017年12月 比特币大牛市",
                     "ContentText": "2017年12月 比特币大牛市 价格20000美元", "VoteCount": 50},
                    {"Url": "https://www.zhihu.com/question/789/answer/3", "Title": "2020年3月 比特币暴跌",
                     "ContentText": "2020年3月 比特币暴跌 价格4000美元", "VoteCount": 40}]
        app, calls, cache = self._fake_app(
            items=[{"rank": 1, "title": "比特币跌破69000美元", "type": "dispute",
                    "question_url": "https://www.zhihu.com/question/123/answer/9"}],
            ledger=_Ledger(), api_search=search)
        sch = ht.HistoryScheduler(app, self._cfg(), self.tmp, lambda *a: None)
        rep = sch.run_once()
        self.assertGreaterEqual(rep.skipped_same_question, 1)  # 同 question_id 结构化即丢
        self.assertEqual(rep.published, 1)
        saved = json.loads(cache.read_text(encoding="utf-8"))
        urls = [e["url"] for e in saved["items"][0]["history_timeline"]["events"]]
        self.assertTrue(all("/question/123/" not in u for u in urls))

    def test_p1_keep_contract_index_kind_only(self):
        def search(q, count):
            return [{"Url": "https://zhuanlan.zhihu.com/p/1", "Title": "2024年1月10日 比特币现货ETF获批",
                     "ContentText": "2024年1月10日 比特币现货ETF获批，价格69000美元", "VoteCount": 100},
                    {"Url": "https://zhuanlan.zhihu.com/p/2", "Title": "2017年12月 比特币大牛市",
                     "ContentText": "2017年12月 比特币大牛市 价格20000美元", "VoteCount": 50}]
        app, calls, cache = self._fake_app(items=[{"rank": 1, "title": "比特币跌破69000美元", "type": "dispute"}],
                                          ledger=_Ledger(), api_search=search)
        app.MOONSHOT_API_KEY = "test-key"
        # 模型只给 index+kind；第二条 kind 与规则不符→越权丢弃
        app._chat = lambda *a, **k: json.dumps({"keep": [{"index": 1, "kind": "up"},
                                                          {"index": 2, "kind": "WRONG"}]})
        sch = ht.HistoryScheduler(app, self._cfg(p1_enabled=True, min_candidates=1), self.tmp, lambda *a: None)
        rep = sch.run_once()
        self.assertEqual(rep.p1_calls, 1)
        self.assertEqual(rep.published, 1)
        saved = json.loads(cache.read_text(encoding="utf-8"))
        evs = saved["items"][0]["history_timeline"]["events"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(sch.last_model_raw, {"keep_indices": [1]})

    def test_p1_fail_closed_on_error(self):
        def search(q, count):
            return [{"Url": "https://zhuanlan.zhihu.com/p/1", "Title": "2024年1月10日 比特币现货ETF获批",
                     "ContentText": "2024年1月10日 比特币现货ETF获批，价格69000美元", "VoteCount": 100},
                    {"Url": "https://zhuanlan.zhihu.com/p/2", "Title": "2017年12月 比特币大牛市",
                     "ContentText": "2017年12月 比特币大牛市 价格20000美元", "VoteCount": 50}]
        app, calls, cache = self._fake_app(items=[{"rank": 1, "title": "比特币跌破69000美元", "type": "dispute"}],
                                          ledger=_Ledger(), api_search=search)
        app.MOONSHOT_API_KEY = "test-key"

        def boom(*a, **k):
            raise RuntimeError("500")
        app._chat = boom
        sch = ht.HistoryScheduler(app, self._cfg(p1_enabled=True), self.tmp, lambda *a: None)
        rep = sch.run_once()
        self.assertEqual(rep.published, 0)  # P1 失败 fail-closed，不发布未经终审结果


    # ---------------- 判定逻辑优化：core 提取 / 场景分流 / 空格归一 ----------------
    def test_core_strips_media_lead_opinion_and_ent_tail(self):
        c5 = ht.history_title_core("据路透社报道，试验33号卫星发射成功")
        self.assertIn("试验33号卫星", c5)
        self.assertNotIn("路透社", c5)
        self.assertEqual(ht.history_title_core("钟南山不认同未来医生会失业"), "钟南山")
        c2 = ht.history_title_core("《复仇者联盟 5》预售首日不及预期")
        self.assertIn("复仇者联盟", c2)
        self.assertNotIn("预售", c2)
        c6 = ht.history_title_core(" AI 剧里的人脸长得都很像")
        self.assertTrue(c6.startswith("AI"))
        self.assertNotIn("人脸", c6)

    def test_core_strips_time_and_harm_tail(self):
        c5 = ht.history_title_core("据路透社报道，试验33号卫星在今年十月完成发射")
        self.assertEqual(c5, "试验33号卫星")
        c10 = ht.history_title_core("小林制药保健品致数百人死亡")
        self.assertEqual(c10, "小林制药保健品")

    def test_scene_gate_covers_health_and_biz_entities(self):
        ok, kind = ht.scene_gate("小林制药保健品致数百人死亡")
        self.assertTrue(ok)
        self.assertEqual(kind, "health")
        ok2, kind2 = ht.scene_gate("张雪宣布新厂将开工，投资超百亿")
        self.assertTrue(ok2)
        self.assertEqual(kind2, "finance")

    def test_templates_per_scene_keep_rule_kind(self):
        self.assertEqual(ht.templates_for("finance")[0][1], "up")
        for scene in ("finance", "tech", "ent", "sports", "health"):
            tpls = ht.templates_for(scene)
            self.assertEqual(len(tpls), 6)  # 4 事件族 + 2 回顾族
            self.assertTrue(all(k in ("up", "down", "policy", "milestone") for _, k in tpls))
            self.assertEqual(tpls[-2:], ht._RETRO_TEMPLATES)
        self.assertEqual(ht.templates_for("unknown"), ht.templates_for("finance"))

    def test_structure_entity_match_ignores_spaces(self):
        app, _, _ = self._fake_app()
        sch = ht.HistoryScheduler(app, self._cfg(), self.tmp, lambda *a: None)
        raw = [({"Url": "https://zhuanlan.zhihu.com/p/9",
                 "Title": "2023年 AI剧 人脸回顾", "ContentText": "2023年 AI剧 人脸回顾",
                 "VoteCount": 5}, "milestone")]
        cand, same_q = sch._structure(raw, "AI 剧", "")
        self.assertEqual(same_q, 0)
        self.assertEqual(len(cand), 1)


if __name__ == "__main__":
    unittest.main()