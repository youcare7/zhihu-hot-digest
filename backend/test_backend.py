"""配额账本与自动富化调度器的自测（标准库 unittest）。

运行：在工作区根目录执行  python -m unittest backend.test_backend -v
"""
from __future__ import annotations

import copy
import tempfile
import threading
import unittest
from pathlib import Path

from backend.quota_ledger import QuotaLedger
from backend.enrichment_scheduler import (
    EnrichmentConfig, EnrichmentScheduler, coverage, merge_updates,
    missing_fields,
)


class Clock:
    def __init__(self, day="2026-12-04", t=1_700_000_000.0):
        self.day = day
        self.t = t

    def day_fn(self):
        return self.day

    def now(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def make_ledger(tmp: Path, *, limits=None, budgets=None, clock=None,
                borrow=True):
    clock = clock or Clock()
    return QuotaLedger(
        tmp / "quota_ledger.json",
        limits=limits or {"zhida": 10},
        stage_budgets=budgets if budgets is not None else {"zhida": {"main": 4, "enrich": 3}},
        day_fn=clock.day_fn,
        clock=clock.now,
        allow_borrow=borrow,
        lock_timeout=10.0,
        stale_lock_seconds=60.0,
    )


def make_item(rank=1, *, typ="verify", punch=None, lou=None,
              vote=None, quotes=None, background="有背景", sides=None):
    item = {
        "rank": rank,
        "title": f"测试问题 {rank}",
        "question_url": f"https://www.zhihu.com/question/{rank}",
        "type": typ,
        "background": background,
        "sides": sides if sides is not None else [],
    }
    if punch is not None:
        item["punch"] = punch
    if lou is not None:
        item["lou"] = lou
    if vote is not None:
        item["vote"] = vote
    if quotes is not None:
        item["quotes"] = quotes
    return item


def make_data(items):
    return {"date": "2026-12-04", "items": items, "source": "live",
            "generated_at": "2026-12-04 11:30"}


class TestQuotaLedger(unittest.TestCase):
    def test_hard_daily_limit_and_quota_guard_signature(self):
        with tempfile.TemporaryDirectory() as d:
            led = make_ledger(Path(d), limits={"zhida": 3})
            self.assertEqual([led.attempt("zhida") for _ in range(4)],
                             [True, True, True, False])
            self.assertEqual(led.used("zhida"), 3)
            self.assertTrue(led.exhausted("zhida"))
            self.assertEqual(led.remaining("zhida"), 0)
            self.assertTrue(led.attempt("unknown_kind"))  # 未知资源不拦截

    def test_day_rollover_resets_counts(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            led = make_ledger(Path(d), clock=clock)
            for _ in range(5):
                led.attempt("zhida")
            self.assertEqual(led.used("zhida"), 5)
            clock.day = "2026-12-05"
            self.assertEqual(led.used("zhida"), 0)
            self.assertEqual(led.attempt("zhida"), True)

    def test_reserve_release_returns_quota(self):
        with tempfile.TemporaryDirectory() as d:
            led = make_ledger(Path(d), limits={"zhida": 2})
            r1 = led.reserve("zhida", "enrich")
            self.assertIsNotNone(r1)
            self.assertEqual(led.used("zhida"), 1)
            r1.release()
            self.assertEqual(led.used("zhida"), 0)
            r2 = led.reserve("zhida", "enrich")
            r2.commit(delivered=True, ok=True, produced=2)
            self.assertEqual(led.used("zhida"), 1)
            snap = led.snapshot()
            self.assertEqual(snap["resources"]["zhida"]["stages"]["enrich"]["produced"], 2)
            self.assertEqual(snap["resources"]["zhida"]["stages"]["enrich"]["ok"], 1)

    def test_stage_budget_without_borrow(self):
        with tempfile.TemporaryDirectory() as d:
            led = make_ledger(Path(d), limits={"zhida": 10},
                              budgets={"zhida": {"enrich": 1}}, borrow=False)
            self.assertIsNotNone(led.reserve("zhida", "enrich"))
            self.assertIsNone(led.reserve("zhida", "enrich"))
            self.assertEqual(led.used("zhida"), 1)

    def test_stage_budget_can_borrow_from_common_pool(self):
        with tempfile.TemporaryDirectory() as d:
            led = make_ledger(Path(d), limits={"zhida": 10},
                              budgets={"zhida": {"enrich": 1}}, borrow=True)
            self.assertIsNotNone(led.reserve("zhida", "enrich"))
            r2 = led.reserve("zhida", "enrich")
            self.assertIsNotNone(r2)
            self.assertEqual(r2.granted, 1)

    def test_reserve_after_keeps_headroom(self):
        with tempfile.TemporaryDirectory() as d:
            led = make_ledger(Path(d), limits={"zhida": 5})
            self.assertEqual(led.plan("zhida", "enrich", desired=5, reserve_after=2), 3)
            got = 0
            while led.reserve("zhida", "enrich", reserve_after=2):
                got += 1
            self.assertEqual(got, 3)
            self.assertEqual(led.remaining("zhida"), 2)

    def test_contextvar_stage_assignment(self):
        with tempfile.TemporaryDirectory() as d:
            led = make_ledger(Path(d))
            with led.stage("crosscheck"):
                led.attempt("zhida")
                led.record_outcome("zhida", ok=True, produced=3)
            snap = led.snapshot()
            slot = snap["resources"]["zhida"]["stages"]["crosscheck"]
            self.assertEqual(slot["attempts"], 1)
            self.assertEqual(slot["ok"], 1)
            self.assertEqual(slot["produced"], 3)

    def test_concurrent_attempts_never_exceed_limit(self):
        with tempfile.TemporaryDirectory() as d:
            led = make_ledger(Path(d), limits={"zhida": 10})
            results = []
            barrier = threading.Barrier(20)

            def worker():
                barrier.wait()
                results.append(led.attempt("zhida"))

            threads = [threading.Thread(target=worker) for _ in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sum(1 for r in results if r), 10)
            self.assertEqual(led.used("zhida"), 10)

    def test_corrupted_counter_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "quota_ledger.json"
            p.write_text('{"date":"2026-12-04","counts":{"zhida":true}}',
                         encoding="utf-8")
            led = make_ledger(Path(d))
            self.assertEqual(led.used("zhida"), 0)
            self.assertTrue(led.attempt("zhida"))

    def test_backoff_set_clear_and_expire(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            led = make_ledger(Path(d), clock=clock)
            led.set_backoff("zhida", "enrich", 300, "429")
            self.assertAlmostEqual(led.backoff_remaining("zhida", "enrich"), 300, places=1)
            clock.advance(301)
            self.assertEqual(led.backoff_remaining("zhida", "enrich"), 0)
            led.set_backoff("zhida", "enrich", 100, "again")
            led.clear_backoff("zhida", "enrich")
            self.assertEqual(led.backoff_remaining("zhida", "enrich"), 0)


class TestEnrichmentHelpers(unittest.TestCase):
    def test_missing_fields_basic_and_vote(self):
        item = make_item()
        missing, want_vote = missing_fields(item)
        self.assertEqual(set(missing), {"punch", "lou"})
        self.assertFalse(want_vote)
        dispute = make_item(typ="dispute", sides=[{"label": "A"}, {"label": "B"}])
        missing, want_vote = missing_fields(dispute)
        self.assertTrue(want_vote)
        self.assertEqual(set(missing), {"punch", "lou", "vote", "quotes"})

    def test_merge_only_fills_missing_fields(self):
        data = make_data([make_item(punch="已有锐评")])
        updates = {data["items"][0]["question_url"]: {"punch": "新锐评", "lou": "新导读"}}
        added = merge_updates(data, updates)
        self.assertEqual(added, 1)
        self.assertEqual(data["items"][0]["punch"], "已有锐评")
        self.assertEqual(data["items"][0]["lou"], "新导读")

    def test_coverage_weight_matches_app_py(self):
        data = make_data([make_item(punch="p", lou="l", vote="v", quotes=["a", "b"])])
        self.assertEqual(coverage(data), 2 + 1 + 1 + 1)
        data["items"][0]["crosscheck"] = {"fact": "x"}
        data["items"][0]["cross_platform"] = {"platforms": ["知乎"]}
        data["items"][0]["kanshan"] = {"line": "看山说"}
        self.assertEqual(coverage(data), 5 + 2 + 1 + 1)


class TestEnrichmentScheduler(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.clock = Clock()
        self.writes = []

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, data, call_fn, *, limits=None, config=None):
        led = QuotaLedger(
            self.root / "quota.json",
            limits=limits or {"zhida": 20},
            stage_budgets={"zhida": {"enrich": 20}},
            day_fn=self.clock.day_fn,
            clock=self.clock.now,
            lock_timeout=10.0,
        )
        sched = EnrichmentScheduler(
            ledger=led,
            state_path=self.root / "enrich_state.json",
            call_fn=call_fn,
            reader=lambda: copy.deepcopy(data),
            writer=lambda d: self.writes.append(copy.deepcopy(d)),
            config=config or EnrichmentConfig(reserve_after=0),
            now_fn=self.clock.now,
            day_fn=self.clock.day_fn,
        )
        return led, sched

    def test_successful_enrichment_writes_back_and_improves_coverage(self):
        data = make_data([make_item(rank=1), make_item(rank=2, punch="已有")])
        calls = []

        def call(item, want_vote, missing):
            calls.append((item["rank"], list(missing)))
            return {"punch": "锐评", "lou": {"angle": "角度", "tips": []}}

        _, sched = self.build(data, call)
        report = sched.run_once()
        self.assertEqual(report.stop_reason, "completed")
        self.assertEqual(report.attempted, 2)
        self.assertEqual(report.succeeded, 2)
        self.assertEqual(report.fields_added, 3)  # r1: punch+lou, r2: lou
        self.assertTrue(report.written_back)
        self.assertGreater(report.coverage_after, report.coverage_before)
        written = self.writes[-1]
        self.assertEqual(written["items"][1]["punch"], "已有")  # 未被覆盖
        self.assertEqual(written["generated_at"], "2026-12-04 11:30")  # 不伪装新生成
        self.assertEqual(len(calls), 2)

    def test_priority_puts_two_sided_dispute_first(self):
        data = make_data([
            make_item(rank=1, typ="verify"),
            make_item(rank=9, typ="dispute", sides=[{"label": "A"}, {"label": "B"}]),
        ])
        seen = []

        def call(item, want_vote, missing):
            seen.append(item["rank"])
            return {"punch": "p", "lou": "l", "vote": "v", "quotes": ["a", "b"]}

        config = EnrichmentConfig(max_items_per_run=1, reserve_after=0)
        _, sched = self.build(data, call, config=config)
        report = sched.run_once()
        self.assertEqual(seen, [9])
        self.assertEqual(report.stop_reason, "item_limit")

    def test_failure_applies_exponential_backoff(self):
        data = make_data([make_item(rank=1)])

        def call(item, want_vote, missing):
            raise RuntimeError("upstream 429")

        config = EnrichmentConfig(base_backoff_seconds=300,
                                  max_attempts_per_item=3, reserve_after=0)
        led, sched = self.build(data, call, config=config)
        r1 = sched.run_once()
        self.assertEqual(r1.attempted, 1)
        self.assertEqual(r1.succeeded, 0)
        self.assertFalse(r1.written_back)
        self.assertEqual(r1.next_run_at, self.clock.t + 300)
        self.assertFalse(sched.pending_summary()["runnable"] == 1)
        # 退避期内再跑一轮：不产生新调用
        r2 = sched.run_once()
        self.assertEqual(r2.stop_reason, "nothing_to_do")
        self.assertEqual(r2.attempted, 0)
        # 时间推进后恢复
        self.clock.advance(301)
        r3 = sched.run_once()
        self.assertEqual(r3.attempted, 1)
        self.assertEqual(r3.next_run_at, self.clock.t + 600)  # 2^1 * 300

    def test_quota_exhaustion_stops_cleanly(self):
        data = make_data([make_item(rank=i) for i in range(1, 6)])

        def call(item, want_vote, missing):
            return {"punch": "p", "lou": "l"}

        led, sched = self.build(data, call, limits={"zhida": 2})
        report = sched.run_once()
        self.assertEqual(report.stop_reason, "quota_exhausted")
        self.assertEqual(report.attempted, 2)
        self.assertEqual(led.used("zhida"), 2)
        self.assertTrue(report.written_back)

    def test_global_backoff_short_circuits_round(self):
        data = make_data([make_item(rank=1)])
        led, sched = self.build(data, lambda *a: {"punch": "p"})
        led.set_backoff("zhida", "enrich", 600, "429 storm")
        report = sched.run_once()
        self.assertEqual(report.stop_reason, "quota_backoff")
        self.assertEqual(report.attempted, 0)
        self.assertEqual(report.next_run_at, self.clock.t + 600)

    def test_no_cache_and_nothing_to_do(self):
        _, sched = self.build(None, lambda *a: {})
        self.assertEqual(sched.run_once().stop_reason, "no_cache")
        data = make_data([make_item(punch="p", lou="l")])
        _, sched2 = self.build(data, lambda *a: {})
        self.assertEqual(sched2.run_once().stop_reason, "nothing_to_do")

    def test_state_day_rollover_resets_attempts(self):
        data = make_data([make_item(rank=1)])
        state_file = self.root / "enrich_state.json"
        state_file.write_text(
            '{"date":"2026-12-03","items":{"old":{"attempts":9,"done":true}}}',
            encoding="utf-8",
        )
        _, sched = self.build(data, lambda *a: {"punch": "p", "lou": "l"})
        # 手动换成前一天状态目录后跑（state_path 相同，日期由 clock 决定）
        report = sched.run_once()
        self.assertEqual(report.attempted, 1)
        self.assertEqual(report.succeeded, 1)

    def test_pending_summary_is_read_only(self):
        data = make_data([make_item(rank=1), make_item(rank=2, punch="p", lou="l")])
        led, sched = self.build(data, lambda *a: {"punch": "p", "lou": "l"})
        summary = sched.pending_summary()
        self.assertEqual(summary["scanned"], 2)
        self.assertEqual(summary["needed"], 1)
        self.assertEqual(summary["runnable"], 1)
        self.assertEqual(led.used("zhida"), 0)
    def test_degraded_items_are_not_sent_to_model(self):
        data = make_data([
            make_item(rank=1, background="暂无解读。"),
            make_item(rank=2, background="有效背景"),
        ])
        _, sched = self.build(data, lambda *a: {"punch": "p", "lou": "l"})
        report = sched.run_once()
        self.assertEqual(report.scanned, 2)
        self.assertEqual(report.needed, 1)
        self.assertEqual(report.attempted, 1)
        self.assertEqual(len(report.items), 1)
        self.assertNotIn("rank:1", report.items[0]["key"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
