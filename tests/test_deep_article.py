# -*- coding: utf-8 -*-
"""深度文章功能单测：F1-F7 清洗、两阶段兜底、引用校验、三层字数状态机、
调度器门控/排序/预算、写回三件套、Kimi 写文配额归属与云函数字段接线。

运行：python -m unittest tests.test_deep_article -v
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import deep_article as da  # noqa: E402

GAP_AFTER = re.compile(r"施行后|正式实施|生效后|落地后|出台后")
GAP_DRAFT = re.compile(r"征求意见稿|草案|拟修订|拟出台|拟施行")
TITLE_CORE = "测试话题"
BASE_TEXT = "测试话题引发广泛讨论，各方观点不一，有人认为应该谨慎看待，也有人觉得不必过度解读，整体氛围比较理性。"
# 47 字：>=40 过 F3，<80 且无强线索时会被 F5 低赞拦截，用于打捞/放宽用例。
SHORT_TEXT = "测试话题的简短评论，观点不够展开，信息量有限，先占个位置，后续再看看有没有新的材料补充进来吧。"


def make_result(url="https://www.zhihu.com/question/123/answer/456",
                text=BASE_TEXT, votes=100, title="测试话题的回答", **extra):
    row = {"Url": url, "ContentText": text, "VoteUpCount": votes,
           "Title": title, "AuthorName": "答主", "EditTime": 1764000000}
    row.update(extra)
    return row


def good_article():
    return {
        "title": "测试话题深读",
        "lead": "测试话题的导语：把争议拆成可核对的事实与表达，再给出双方各自的依据，同时标明哪些结论仍缺一手材料，哪些只是推断。",
        "sections": [
            {"heading": "谨慎一派",
             "body": "测试话题的第一派观点认为应当谨慎看待[1]，理由是现有材料尚不足以支撑乐观结论，需要补充一手数据，并且强调在事实核验完成之前不宜过早下结论，以免误导围观者。",
             "refs": [1]},
            {"heading": "乐观一派",
             "body": "测试话题的第二派观点则更乐观[2]，认为趋势已经明朗，双方分歧集中在事实认定而非价值判断，只要补齐关键数据就能形成共识，因此主张尽快推进后续核验工作。",
             "refs": [2]},
        ],
        "boundary": "核心分歧在于事实认定，仍缺一手数据与可复现的核验材料。",
    }


class FakeLedger:
    def __init__(self, limit=60, used=0, deep_attempts=0):
        self.limits = {"kimi": limit}
        self._used = used
        self._deep = deep_attempts
        self._current = "main"
        self.stages_entered = []

    def remaining(self, kind):
        return max(0, self.limits.get(kind, 0) - self._used)

    def used(self, kind):
        return self._used

    def snapshot(self):
        return {"resources": {"kimi": {
            "used": self._used, "limit": self.limits["kimi"],
            "stages": {"deep": {"attempts": self._deep}}}}}

    @contextlib.contextmanager
    def stage(self, name):
        self.stages_entered.append(name)
        prev, self._current = self._current, name
        try:
            yield
        finally:
            self._current = prev

    def attempt(self, kind, n=1, stage=None):
        if self.remaining(kind) <= 0:
            return False
        self._used += n
        if (stage or self._current) == "deep":
            self._deep += n
        return True


class FakeApp:
    def __init__(self, tmp, items=None, search_results=None, chat_response=None,
                 search_delay=0.0):
        self.DATA_DIR = pathlib.Path(tmp)
        self.logs = []
        self.search_calls = []
        self.chat_calls = []
        self.search_delay = search_delay
        self.chat_response = chat_response if chat_response is not None else json.dumps(good_article(), ensure_ascii=False)
        self.chat_error = None
        self.chat_script = None
        self.search_results = search_results if search_results is not None else [
            make_result(), make_result(url="https://www.zhihu.com/question/123/answer/457"),
            make_result(url="https://www.zhihu.com/question/123/answer/458"),
        ]
        self._QUOTA = FakeLedger()
        self.QUOTA_LIMITS = {"kimi": 60, "zhida": 80}
        self.ZHIHU_BASE = "https://developer.zhihu.com"
        self.ZHIDA_MODEL = "zhida-fast-1p5"
        self.MOONSHOT_API_KEY = "test-key"
        self.MOONSHOT_BASE_URL = "https://api.moonshot.cn/v1"
        self.MOONSHOT_MODEL = "kimi-k3.1-pro"
        self._STATE_LOCK = threading.Lock()
        self._BRIEF_CACHE_KEY = "sentinel"
        self._BRIEF_CACHE_DATA = {"sentinel": True}
        self._GAP_STAGE_AFTER_RE = GAP_AFTER
        self._GAP_STAGE_DRAFT_RE = GAP_DRAFT
        self._items = items if items is not None else [
            {"rank": 1, "title": "测试话题甲", "type": "dispute",
             "question_url": "https://www.zhihu.com/question/123"},
        ]
        self._write_cache({"date": self.today_str(), "items": self._items})

    def _log(self, msg):
        self.logs.append(str(msg))

    def today_str(self):
        return "2026-12-06"

    def now_str(self):
        return "2026-12-06T12:00:00+08:00"

    def zhihu_headers(self):
        return {"Authorization": "Bearer test"}

    def _title_core(self, title):
        return re.sub(r"^(如何看待|为什么|怎样评价)", "", str(title))

    def api_search(self, query, count=10, *, archive=True, anchor_question_id=None):
        self.search_calls.append((query, archive))
        if self.search_delay:
            time.sleep(self.search_delay)
        return list(self.search_results)

    def _chat(self, url, headers, payload, label, timeout=None):
        # 配额计数由 deep_article._kimi_chat 在每次 HTTP 前 attempt("kimi") 完成，
        # 这里只模拟单次 HTTP：记录 payload、按 chat_error 抛错或返回内容。
        self.chat_calls.append(payload)
        self.last_chat_url = url
        if self.chat_error:
            raise RuntimeError(self.chat_error)
        if self.chat_script:
            return self.chat_script.pop(0)
        return self.chat_response

    def extract_json(self, text):
        return json.loads(text)

    def cache_path(self):
        return self.DATA_DIR / "brief_test.json"

    def _write_cache(self, data):
        self.cache_path().write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def load_today_cache(self):
        try:
            return json.loads(self.cache_path().read_text(encoding="utf-8"))
        except Exception:
            return None

    def atomic_write_json(self, path, data):
        pathlib.Path(path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class FilterRulesTest(unittest.TestCase):
    def run_filter(self, rows, **kw):
        return da.filter_candidates(rows, TITLE_CORE, GAP_AFTER, GAP_DRAFT, **kw)

    def test_f1_url_whitelist(self):
        rows = [
            make_result(url="https://www.zhihu.com/question/1/answer/2?utm_medium=x"),
            make_result(url="https://zhuanlan.zhihu.com/p/12345"),
            make_result(url="http://www.zhihu.com/question/1/answer/3"),
            make_result(url="https://www.zhihu.com/question/1"),          # 根页
            make_result(url="https://www.zhihu.com/zvideo/123"),          # 视频
            make_result(url="https://example.com/question/1/answer/2"),   # 站外
        ]
        cands, stats = self.run_filter(rows)
        self.assertEqual(len(cands), 3)
        self.assertEqual(stats["invalid_url"], 3)
        self.assertTrue(all(c.url.startswith("https://") for c in cands))
        self.assertTrue(all("?" not in c.url for c in cands))

    def test_f2_dedupe_keeps_richer(self):
        rows = [make_result(text=BASE_TEXT),
                make_result(text=BASE_TEXT + "补充更多细节内容。")]
        cands, stats = self.run_filter(rows)
        self.assertEqual(len(cands), 1)
        self.assertEqual(stats["deduped"], 1)
        self.assertIn("补充更多细节", cands[0].text)

    def test_f3_short_garbage_filler(self):
        rows = [
            make_result(text="太短了"),
            make_result(text=BASE_TEXT + "\ufffd"),
            make_result(text="谢邀，关注，蹲后续，已收藏，占个楼，mark一下，" * 3),
        ]
        cands, stats = self.run_filter(rows)
        self.assertEqual(len(cands), 0)
        self.assertEqual(stats["short_or_spam"], 3)

    def test_f4_off_topic(self):
        rows = [make_result(text="completely unrelated english content about something else entirely different and long enough")]
        cands, stats = self.run_filter(rows)
        self.assertEqual(len(cands), 0)
        self.assertEqual(stats["off_topic"], 1)

    def test_f5_low_vote_and_rescue(self):
        self.assertGreaterEqual(len(re.sub(r"\s+", "", SHORT_TEXT)), 40)
        self.assertLess(len(re.sub(r"\s+", "", SHORT_TEXT)), 80)
        rows = [
            make_result(url="https://www.zhihu.com/question/1/answer/501", text=SHORT_TEXT, votes=5),
            make_result(url="https://www.zhihu.com/question/1/answer/502", text=SHORT_TEXT + "再补充一些背景与细节。" * 7, votes=5),
            make_result(url="https://www.zhihu.com/question/1/answer/503", text=SHORT_TEXT + "占比30%。", votes=5),
            make_result(url="https://www.zhihu.com/question/1/answer/504", text=SHORT_TEXT, votes=5, AuthorityLevel="verified"),
            make_result(url="https://www.zhihu.com/question/1/answer/505", text=SHORT_TEXT, votes=10),
        ]
        cands, stats = self.run_filter(rows)
        self.assertEqual(stats["low_vote"], 1)
        self.assertEqual(len(cands), 4)

    def test_f6_marketing_and_spam(self):
        rows = [
            make_result(text=BASE_TEXT + "加微信领资料"),
            make_result(text=BASE_TEXT + "！！！！"),
            make_result(text=BASE_TEXT + "哈哈哈哈"),
        ]
        cands, stats = self.run_filter(rows)
        self.assertEqual(len(cands), 0)
        self.assertEqual(stats["marketing"], 3)

    def test_f6_digit_repeat_exempt(self):
        cands, _ = self.run_filter([make_result(text=BASE_TEXT + "数量达到10000以上。")])
        self.assertEqual(len(cands), 1)

    def test_f7_edit_time_formats(self):
        self.assertAlmostEqual(da._parse_edit_time(1764000000), 1764000000.0)
        self.assertAlmostEqual(da._parse_edit_time(1764000000000), 1764000000.0)
        self.assertIsNotNone(da._parse_edit_time("2026-12-01"))
        self.assertIsNone(da._parse_edit_time(None))
        self.assertIsNone(da._parse_edit_time("不是时间"))

    def test_f7_year_anchor_demotes_stale(self):
        fresh = make_result(url="https://www.zhihu.com/question/1/answer/1", EditTime=1767225600)   # 2026-01-01
        stale = make_result(url="https://www.zhihu.com/question/1/answer/2", EditTime=1577836800)   # 2020-01-01
        cands, _ = self.run_filter([stale, fresh], title_year="2026")
        self.assertEqual(cands[0].url, fresh["Url"])

    def test_f7_stage_mismatch_demotes(self):
        draft = make_result(url="https://www.zhihu.com/question/1/answer/1",
                            text=BASE_TEXT + "正式实施后仍需观察，目前只是征求意见稿。")
        plain = make_result(url="https://www.zhihu.com/question/1/answer/2")
        cands, _ = self.run_filter([draft, plain])
        self.assertEqual(cands[0].url, plain["Url"])

    def test_relax_skips_f5_f7(self):
        rows = [make_result(url="https://www.zhihu.com/question/1/answer/601",
                            text=SHORT_TEXT, votes=1, EditTime=None)]
        strict, _ = self.run_filter(rows)
        relaxed, _ = self.run_filter(rows, relax=True)
        self.assertEqual(len(strict), 0)
        self.assertEqual(len(relaxed), 1)


class ValidateTest(unittest.TestCase):
    def test_out_of_range_refs_dropped(self):
        art = good_article()
        art["sections"][0]["refs"] = [1, 99, True]
        out = da.validate_and_renumber(art, 3)
        self.assertIsNotNone(out)
        self.assertEqual(out["_dropped"]["refs"], 2)
        self.assertEqual(out["sections"][0]["refs"], [1])

    def test_empty_ref_section_dropped(self):
        art = good_article()
        art["sections"].append({"heading": "补充视角",
                                "body": "测试话题的补充视角认为还需观察后续进展[3]，目前材料有限，不宜过早下定论，保持审慎态度更为稳妥。",
                                "refs": [3]})
        art["sections"][1]["refs"] = [99]   # 整节引用越界 → 丢弃，但余下两节仍 >=200 字
        out = da.validate_and_renumber(art, 3)
        self.assertIsNotNone(out)
        self.assertEqual(len(out["sections"]), 2)
        self.assertEqual(out["_dropped"]["sections"], 1)

    def test_all_invalid_rejects(self):
        art = good_article()
        for s in art["sections"]:
            s["refs"] = [99]
        self.assertIsNone(da.validate_and_renumber(art, 3))

    def test_missing_fields_rejects(self):
        self.assertIsNone(da.validate_and_renumber({}, 3))
        art = good_article()
        art["boundary"] = ""
        self.assertIsNone(da.validate_and_renumber(art, 3))

    def test_too_short_rejects(self):
        art = {"title": "短", "lead": "短导语", "sections": [
            {"heading": "一", "body": "观点[1]", "refs": [1]}], "boundary": "缺"}
        self.assertIsNone(da.validate_and_renumber(art, 3))

    def test_renumber_by_appearance_and_boundary(self):
        art = good_article()
        art["sections"][0]["refs"] = [3]
        art["sections"][0]["body"] = "第一派引用了第三条素材[3]，并提到 stray[99] 编号，其余论据与前面保持一致，整体论述仍然围绕测试话题展开，强调核验优先。"
        art["sections"][1]["refs"] = [1]
        art["sections"][1]["body"] = "第二派引用第一条素材[1]，认为关键事实已经清楚，双方分歧主要集中在事实认定层面，而非价值判断，主张尽快补齐数据。"
        art["boundary"] = "核心分歧在于事实认定[3]，仍缺一手数据与可复现的核验材料，需要更多来源交叉验证后才能形成可靠结论。"
        out = da.validate_and_renumber(art, 3)
        self.assertIsNotNone(out)
        self.assertEqual(out["sections"][0]["refs"], [1])   # 旧3→新1
        self.assertEqual(out["sections"][1]["refs"], [2])   # 旧1→新2
        self.assertIn("[1]", out["sections"][0]["body"])
        self.assertNotIn("[99]", out["sections"][0]["body"])
        self.assertEqual(out["_remap"], {3: 1, 1: 2})
        self.assertNotIn("[1]", out["boundary"])  # 导语/结语剥除悬空 [n]，前端按纯文本渲染
        self.assertNotIn("[3]", out["boundary"])


class LengthBudgetTest(unittest.TestCase):
    def sized_article(self, body_chars):
        art = good_article()
        art["sections"][0]["body"] = "观" * body_chars + "[1]"
        art["sections"][1]["body"] = "点" * 60 + "[2]"
        return da.validate_and_renumber(art, 3)

    def test_under_hard_passes_and_adds_period(self):
        art = self.sized_article(300)
        art["boundary"] = art["boundary"].rstrip("。")
        out = da.enforce_length_budget(art, None, time.monotonic() + 100, lambda: True)
        self.assertLessEqual(da._body_len(out), 1000)
        self.assertTrue(out["boundary"].endswith("。"))

    def test_soft_overflow_clipped(self):
        art = self.sized_article(900)
        self.assertGreater(da._body_len(art), 1000)
        self.assertLessEqual(da._body_len(art), 1150)
        out = da.enforce_length_budget(art, None, time.monotonic() + 100, lambda: True)
        self.assertLessEqual(da._body_len(out), 1000)

    def test_hard_overflow_no_resynth_fallback(self):
        art = self.sized_article(1400)
        out = da.enforce_length_budget(art, lambda a: None, time.monotonic() + 100, lambda: True)
        self.assertLessEqual(da._body_len(out), 1000)

    def test_resynth_used_when_valid(self):
        art = self.sized_article(1400)
        shorter = self.sized_article(300)
        out = da.enforce_length_budget(art, lambda a: shorter, time.monotonic() + 100, lambda: True)
        self.assertIs(out, shorter)

    def test_resynth_skipped_when_no_quota_or_time(self):
        called = []
        out = da.enforce_length_budget(self.sized_article(1400), lambda a: called.append(1),
                                       time.monotonic() + 100, lambda: False)
        self.assertEqual(called, [])
        self.assertLessEqual(da._body_len(out), 1000)
        out2 = da.enforce_length_budget(self.sized_article(1400), lambda a: called.append(1),
                                        time.monotonic() + 5, lambda: True)
        self.assertEqual(called, [])
        self.assertLessEqual(da._body_len(out2), 1000)

    def test_guarantee_across_sizes(self):
        for size in (200, 500, 800, 950, 1000, 1050, 1150, 1300, 2000, 3000):
            art = self.sized_article(size)
            self.assertIsNotNone(art, f"size={size} 夹具不应被校验拒绝")
            out = da.enforce_length_budget(art, None, time.monotonic() + 100, lambda: True)
            self.assertIsNotNone(out, f"size={size}")
            self.assertLessEqual(da._body_len(out), 1000, f"size={size} 超硬上限")


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def make_scheduler(self, app=None, **cfg_kw):
        app = app or FakeApp(self.tmp)
        cfg_kw.setdefault("budget_seconds", 300)
        cfg = da.DeepArticleConfig(enabled=True, **cfg_kw)
        return app, da.DeepArticleScheduler(app, cfg, pathlib.Path(self.tmp), app._log)

    def test_disabled_and_no_cache_and_curated(self):
        app, sched = self.make_scheduler()
        sched.config.enabled = False
        self.assertEqual(sched.run_once().stop_reason, "disabled")
        sched.config.enabled = True
        app.cache_path().unlink()
        self.assertEqual(sched.run_once().stop_reason, "no_cache")
        app._write_cache({"date": app.today_str(), "provenance": "curated",
                          "items": [{"rank": 1, "title": "测试话题甲", "type": "dispute"}]})
        self.assertEqual(sched.run_once().stop_reason, "curated")

    def test_no_kimi_key_clean_skip(self):
        app = FakeApp(self.tmp)
        app.MOONSHOT_API_KEY = ""
        _, sched = self.make_scheduler(app)
        report = sched.run_once()
        self.assertEqual(report.stop_reason, "no_kimi_key")
        self.assertEqual(app.chat_calls, [])
        self.assertEqual(app.search_calls, [])

    def test_provider_suspension_fail_fast(self):
        # 组织级停用/欠费＝重试必败：只发 1 次 HTTP 即熔断整轮，不烧重试预算。
        app = FakeApp(self.tmp)
        app.chat_error = ("429 organization org-x suspended due to insufficient balance")
        app._write_cache({"date": app.today_str(), "items": [
            {"rank": 1, "type": "dispute", "title": "测试话题甲",
             "question_url": "https://www.zhihu.com/question/1"},
            {"rank": 2, "type": "dispute", "title": "测试话题乙",
             "question_url": "https://www.zhihu.com/question/2"}]})
        _, sched = self.make_scheduler(app, retry_times=3)
        report = sched.run_once()
        self.assertEqual(report.stop_reason, "provider_suspended")
        self.assertEqual(len(app.chat_calls), 1)  # 无重试、第二题直接跳过
        self.assertEqual(report.published, 0)
        # 新一轮重置标志：允许再探一次活
        app.chat_error = ""
        app.chat_script = [json.dumps(good_article(), ensure_ascii=False)]
        report2 = sched.run_once()
        self.assertNotEqual(report2.stop_reason, "provider_suspended")

    def test_validation_failure_resynthesizes(self):
        app = FakeApp(self.tmp)
        bad = good_article()
        bad["sections"] = [{"heading": "无依据", "body": "凭空论断[99]", "refs": [99]}]
        app.chat_script = [json.dumps(bad, ensure_ascii=False),
                           json.dumps(good_article(), ensure_ascii=False)]
        _, sched = self.make_scheduler(app)
        report = sched.run_once()
        self.assertEqual(report.published, 1)
        self.assertEqual(len(app.chat_calls), 2)

    def test_number_heavy_title_publishes_via_given_text(self):
        # 端到端回归：数字密集标题（摘要无该数字）应能过地面校验发表，而非两轮耗尽退避。
        app = FakeApp(self.tmp)
        app._write_cache({"date": app.today_str(), "items": [
            {"rank": 1, "type": "dispute", "title": "测试话题增长率高达37.5%引关注"}]})
        art = good_article()
        art["sections"][0]["body"] = ("测试话题的第一派认为应当谨慎看待[1]，因为增长率高达37.5%，"
                                      "远超预期，需要补充一手数据核验，不宜过早下结论以免误导围观者。")
        app.chat_script = [json.dumps(art, ensure_ascii=False)]
        _, sched = self.make_scheduler(app)
        report = sched.run_once()
        self.assertEqual(report.published, 1)
        self.assertEqual(len(app.chat_calls), 1)  # 一轮过，不烧重试

    def test_kimi_payload_disables_thinking(self):
        app, sched = self.make_scheduler()
        sched.run_once()
        self.assertTrue(app.chat_calls)
        payload = app.chat_calls[0]
        self.assertEqual(payload["model"], "kimi-k3.1-pro")
        self.assertEqual(payload["thinking"]["type"], "disabled")
        self.assertIn("moonshot", app.last_chat_url)

    def test_dispute_first_rank_ascending(self):
        items = [
            {"rank": 1, "title": "共识话题", "type": "consensus", "question_url": "https://www.zhihu.com/question/9"},
            {"rank": 5, "title": "分歧话题乙", "type": "dispute", "question_url": "https://www.zhihu.com/question/8"},
            {"rank": 2, "title": "分歧话题甲", "type": "dispute", "question_url": "https://www.zhihu.com/question/7"},
        ]
        app = FakeApp(self.tmp, items=items)
        _, sched = self.make_scheduler(app)
        report = sched.run_once()
        self.assertEqual(report.published, 3)
        first_queries = [q for q, _ in app.search_calls][::2]
        self.assertEqual(first_queries, ["分歧话题甲", "分歧话题乙", "共识话题"])

    def test_existing_deep_article_skipped(self):
        items = [{"rank": 1, "title": "测试话题甲", "type": "dispute",
                  "question_url": "https://www.zhihu.com/question/123",
                  "deep_article": {"sections": [{"heading": "旧", "body": "旧文", "refs": [1]}]}}]
        app = FakeApp(self.tmp, items=items)
        _, sched = self.make_scheduler(app)
        report = sched.run_once()
        self.assertEqual(report.published, 0)
        self.assertEqual(app.chat_calls, [])

    def test_stage_budget_exhausted_stops(self):
        app = FakeApp(self.tmp)
        app._QUOTA = FakeLedger(deep_attempts=25)
        _, sched = self.make_scheduler(app)
        report = sched.run_once()
        self.assertEqual(report.stop_reason, "quota_exhausted")
        self.assertEqual(app.chat_calls, [])

    def test_hard_limit_exhausted_stops(self):
        app = FakeApp(self.tmp)
        app._QUOTA = FakeLedger(limit=105, used=105)
        _, sched = self.make_scheduler(app)
        sched.run_once()
        self.assertEqual(app.chat_calls, [])

    def test_deadline_stops(self):
        items = [
            {"rank": 1, "title": "测试话题甲", "type": "dispute", "question_url": "https://www.zhihu.com/question/1"},
            {"rank": 2, "title": "测试话题乙", "type": "dispute", "question_url": "https://www.zhihu.com/question/2"},
        ]
        app = FakeApp(self.tmp, items=items, search_delay=0.04)
        _, sched = self.make_scheduler(app, budget_seconds=0.05)
        report = sched.run_once()
        self.assertEqual(report.stop_reason, "deadline")
        self.assertLessEqual(len(app.chat_calls), 1)

    def test_honest_skip_when_pool_too_small(self):
        app = FakeApp(self.tmp, search_results=[make_result()])
        _, sched = self.make_scheduler(app)
        report = sched.run_once()
        self.assertEqual(report.published, 0)
        self.assertEqual(app.chat_calls, [])  # 严禁凑字

    def test_two_phase_refill_recalls_low_vote(self):
        rows = [make_result(),
                make_result(url="https://www.zhihu.com/question/123/answer/900", text=SHORT_TEXT, votes=1),
                make_result(url="https://www.zhihu.com/question/123/answer/901", text=SHORT_TEXT + "再补充一些背景。", votes=1)]
        app = FakeApp(self.tmp, search_results=rows)
        _, sched = self.make_scheduler(app)
        report = sched.run_once()
        self.assertEqual(report.published, 1)
        self.assertEqual(len(app.chat_calls), 1)

    def test_search_always_archive_false(self):
        """硬断言：素材检索一律 archive=False，绝不污染生产 PostgreSQL 证据池。"""
        app, sched = self.make_scheduler()
        sched.run_once()
        self.assertTrue(app.search_calls)
        for query, archive in app.search_calls:
            self.assertIs(archive, False, f"查询 {query!r} 未传 archive=False")

    def test_stage_context_entered(self):
        app, sched = self.make_scheduler()
        sched.run_once()
        self.assertIn("deep", app._QUOTA.stages_entered)
        self.assertGreaterEqual(app._QUOTA._deep, 1)

    def test_write_back_three_pieces(self):
        app, sched = self.make_scheduler()
        path = app.cache_path()
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns - 5_000_000_000))
        stamp_before = path.stat().st_mtime_ns
        report = sched.run_once()
        self.assertEqual(report.published, 1)
        data = json.loads(path.read_text(encoding="utf-8"))
        deep = data["items"][0]["deep_article"]
        self.assertEqual(deep["source_mode"], "search")
        self.assertEqual(deep["engine"], "kimi")
        self.assertEqual(deep["model"], "kimi-k3.1-pro")
        self.assertIn("moonshot", app.last_chat_url)
        self.assertTrue(deep["sources"])
        self.assertTrue(all(s["url"].startswith("https://www.zhihu.com/") or
                            s["url"].startswith("https://zhuanlan.zhihu.com/") for s in deep["sources"]))
        self.assertEqual(path.stat().st_mtime_ns, stamp_before)
        self.assertIsNone(app._BRIEF_CACHE_KEY)
        self.assertIsNone(app._BRIEF_CACHE_DATA)

    def test_anti_degradation_keeps_richer_old(self):
        old = {"sections": [{"heading": f"旧{i}", "body": "旧文内容", "refs": [1]} for i in range(3)],
               "sources": [{"n": 1, "url": "https://www.zhihu.com/question/123/answer/456"}]}
        items = [{"rank": 1, "title": "测试话题甲", "type": "dispute",
                  "question_url": "https://www.zhihu.com/question/123", "deep_article": old}]
        app = FakeApp(self.tmp, items=items)
        _, sched = self.make_scheduler(app)
        validated = da.validate_and_renumber(good_article(), 3)
        sched._write_back(app, items[0], {"sections": validated["sections"][:2], "sources": []})
        data = json.loads(app.cache_path().read_text(encoding="utf-8"))
        self.assertEqual(len(data["items"][0]["deep_article"]["sections"]), 3)

    def test_failure_backoff_then_skip(self):
        app = FakeApp(self.tmp)
        app.chat_error = "模拟上游故障"
        _, sched = self.make_scheduler(app)
        r1 = sched.run_once()
        self.assertEqual(r1.failed, 1)
        r2 = sched.run_once()
        self.assertEqual(r2.skipped, 1)
        self.assertEqual(r2.failed, 0)

    def test_report_and_health_shape(self):
        app, sched = self.make_scheduler()
        sched.run_once()
        h = sched.health()
        for key in ("enabled", "published", "skipped", "failed", "refs_dropped",
                    "calls_today", "filter_stats", "budget", "stage_left"):
            self.assertIn(key, h)
        self.assertEqual(h["calls_today"], app._QUOTA._deep)


class InstallTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self._saved_env = {k: os.environ.get(k) for k in
                           ("DEEP_ARTICLE_ENABLED", "READ_ONLY_WEB", "DEEP_INTERVAL_SECONDS")}
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_disabled_install_is_readonly(self):
        os.environ["DEEP_ARTICLE_ENABLED"] = "0"
        app = FakeApp(self.tmp)
        integration = da.install(app)
        self.assertIsNone(integration.run_once())
        self.assertEqual(integration.health()["stop_reason"], "disabled")

    def test_read_only_still_allows_offline_run(self):
        os.environ["DEEP_ARTICLE_ENABLED"] = "1"
        os.environ["READ_ONLY_WEB"] = "1"
        app = FakeApp(self.tmp)
        integration = da.install(app)
        self.assertIsNone(integration._thread)
        report = integration.run_once()
        self.assertIsNotNone(report)
        self.assertEqual(report.published, 1)

    def test_background_thread_starts_when_writable(self):
        os.environ["DEEP_ARTICLE_ENABLED"] = "1"
        os.environ["READ_ONLY_WEB"] = "0"
        os.environ["DEEP_INTERVAL_SECONDS"] = "3600"
        app = FakeApp(self.tmp)
        integration = da.install(app)
        self.assertIsNotNone(integration._thread)
        integration.stop()


class AuditFixTest(unittest.TestCase):
    """审计修复回归：F4 分词、引用锚定闭环、确定性地面校验、_clip 残标保护、
    配额 fail-closed、旁路 JSONL 审计档案。"""

    def _tmp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        return t.name

    def test_f4_cjk_alnum_boundary(self):
        self.assertEqual(da._bigram_tokens("AI时代"), {"ai", "时代"})
        self.assertFalse(da._f4_is_off_topic("AI时代", "人工智能时代真的来了吗大家怎么看"))

    def test_anchor_ref_must_appear_in_body(self):
        art = good_article()
        art["sections"][0]["refs"] = [1, 2]  # body 只含 [1]，[2] 未锚定 → 丢弃
        out = da.validate_and_renumber(art, 3)
        self.assertIsNotNone(out)
        self.assertEqual(out["sections"][0]["refs"], [1])
        self.assertGreaterEqual(out["_dropped"]["refs"], 1)

    def test_grounding_rejects_fabricated_number(self):
        cands, _ = da.filter_candidates(
            [make_result(), make_result(url="https://www.zhihu.com/question/123/answer/457")],
            TITLE_CORE, GAP_AFTER, GAP_DRAFT)
        art = good_article()
        art["sections"][0]["body"] = ("测试话题的第一派认为应当谨慎看待[1]，因为数据显示增长率高达37.5%，"
                                      "远超预期，需要补充一手数据核验，不宜过早下结论以免误导围观者。")
        v = da.validate_and_renumber(art, len(cands))
        self.assertIsNotNone(v)
        self.assertFalse(da.grounding_ok(v, cands))  # 37.5% 不在所引摘要内 → 疑似编造

    def test_grounding_passes_when_number_in_source(self):
        rows = [make_result(text=BASE_TEXT + "增长率达到37.5%。"),
                make_result(url="https://www.zhihu.com/question/123/answer/457")]
        cands, _ = da.filter_candidates(rows, TITLE_CORE, GAP_AFTER, GAP_DRAFT)
        art = good_article()
        art["sections"][0]["body"] = ("测试话题的第一派认为应当谨慎看待[1]，因为增长率达到37.5%，"
                                      "需要补充一手数据核验，不宜过早下结论，整体仍应围绕事实展开讨论。")
        v = da.validate_and_renumber(art, len(cands))
        self.assertIsNotNone(v)
        self.assertTrue(da.grounding_ok(v, cands))

    def test_grounding_accepts_title_given_number(self):
        # 回归：标题给定数字（不在搜索摘要内）不应被判编造（比特币条挂红根因）。
        cands, _ = da.filter_candidates(
            [make_result(), make_result(url="https://www.zhihu.com/question/123/answer/457")],
            TITLE_CORE, GAP_AFTER, GAP_DRAFT)
        art = good_article()
        art["sections"][0]["body"] = ("测试话题的第一派认为应当谨慎看待[1]，因为增长率高达37.5%，"
                                      "远超预期，需要补充一手数据核验，不宜过早下结论以免误导围观者。")
        v = da.validate_and_renumber(art, len(cands))
        self.assertIsNotNone(v)
        self.assertFalse(da.grounding_ok(v, cands))  # 默认旧语义仍拒
        self.assertTrue(da.grounding_ok(v, cands, given_text="测试话题增长率高达37.5%引关注"))

    def test_grounding_still_rejects_number_outside_title_and_source(self):
        cands, _ = da.filter_candidates(
            [make_result(), make_result(url="https://www.zhihu.com/question/123/answer/457")],
            TITLE_CORE, GAP_AFTER, GAP_DRAFT)
        art = good_article()
        art["sections"][0]["body"] = ("测试话题的第一派认为应当谨慎看待[1]，因为增长率高达37.5%，"
                                      "远超预期，需要补充一手数据核验，不宜过早下结论以免误导围观者。")
        v = da.validate_and_renumber(art, len(cands))
        self.assertIsNotNone(v)
        self.assertFalse(da.grounding_ok(v, cands, given_text="测试话题引发关注"))

    def test_clip_keeps_ref_marker_intact(self):
        out = da._clip("这是一段没有任何标点的长文字[10]结尾在这里啊", 16)
        self.assertNotRegex(out, r"\[\d*$")  # 不留残标 [1

    def test_fail_closed_without_snapshot(self):
        tmp = self._tmp()
        app = FakeApp(tmp)

        class NoSnap:
            def remaining(self, k): return 60
            def used(self, k): return 0
            def attempt(self, k, n=1, stage=None): return True

        app._QUOTA = NoSnap()
        cfg = da.DeepArticleConfig(enabled=True, budget_seconds=300)
        sched = da.DeepArticleScheduler(app, cfg, pathlib.Path(tmp), app._log)
        self.assertEqual(sched._stage_left(), 0)  # 无完整账本接口 → fail-closed
        rep = sched.run_once()
        self.assertEqual(rep.stop_reason, "quota_exhausted")
        self.assertEqual(app.chat_calls, [])

    def test_audit_log_written(self):
        tmp = self._tmp()
        app = FakeApp(tmp)
        cfg = da.DeepArticleConfig(enabled=True, budget_seconds=300)
        sched = da.DeepArticleScheduler(app, cfg, pathlib.Path(tmp), app._log)
        rep = sched.run_once()
        self.assertEqual(rep.published, 1)
        p = pathlib.Path(tmp) / "deep_article_audit" / "2026-12-06.jsonl"
        self.assertTrue(p.exists())
        rec = json.loads(p.read_text(encoding="utf-8").splitlines()[0])
        self.assertIn("candidates_300", rec)
        self.assertTrue(rec["candidates_300"])
        self.assertIn("queries", rec)
        self.assertIn("remap", rec)


class WiringAndQuotaDefaultTest(unittest.TestCase):
    """裁决 1 + 云函数字段接线：子进程导入真实 app.py 验证，避免污染本进程全局。"""

    def run_import(self, extra_env):
        env = dict(os.environ)
        env.update({"MOCK_MODE": "1", "ENRICH_ENABLED": "0", "READ_ONLY_WEB": "1",
                    "PYTHONIOENCODING": "utf-8"})
        env.pop("QUOTA_ZHIDA_DAILY", None)
        env.pop("QUOTA_KIMI_DAILY", None)
        env.pop("KIMI_DEEP_BUDGET", None)
        env.pop("DEEP_ARTICLE_ENABLED", None)
        env.update(extra_env)
        code = ("import app,json;print(json.dumps({"
                "'zhida':app.QUOTA_LIMITS['zhida'],'kimi':app.QUOTA_LIMITS['kimi'],"
                "'deep':app.KIMI_DEEP_BUDGET,"
                "'kimi_deep_stage':app._QUOTA.stage_budgets.get('kimi',{}).get('deep'),"
                "'zhida_has_deep':'deep' in app._QUOTA.stage_budgets.get('zhida',{}),"
                "'enabled':app.DEEP_ARTICLE_ENABLED,"
                "'reuse_has_deep':'deep_article' in app._REUSE_ENRICH_FIELDS,"
                "'archive_has_deep':'deep_article' in app.ARCHIVE_FIELDS}))")
        proc = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env,
                              capture_output=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[-800:])
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_off_default_80(self):
        self.assertEqual(self.run_import({"DEEP_ARTICLE_ENABLED": "0"})["zhida"], 80)

    def test_on_zhida_decoupled_80(self):
        out = self.run_import({"DEEP_ARTICLE_ENABLED": "1"})
        self.assertEqual(out["zhida"], 80)   # 深读改走 Kimi，zhida 不再随开关抬升
        self.assertEqual(out["kimi"], 60)
        self.assertEqual(out["deep"], 25)

    def test_kimi_deep_stage_wired(self):
        out = self.run_import({"DEEP_ARTICLE_ENABLED": "1"})
        self.assertEqual(out["kimi_deep_stage"], 25)
        self.assertFalse(out["zhida_has_deep"], "deep 阶段不应再挂在 zhida 资源下")

    def test_explicit_env_wins(self):
        out = self.run_import({"DEEP_ARTICLE_ENABLED": "1", "QUOTA_ZHIDA_DAILY": "120"})
        self.assertEqual(out["zhida"], 120)

    def test_cloud_chain_fields_wired(self):
        out = self.run_import({"DEEP_ARTICLE_ENABLED": "1"})
        self.assertTrue(out["reuse_has_deep"], "enrichOnly 复用字段必须含 deep_article")
        self.assertTrue(out["archive_has_deep"], "归档字段必须含 deep_article")


if __name__ == "__main__":
    unittest.main(verbosity=2)