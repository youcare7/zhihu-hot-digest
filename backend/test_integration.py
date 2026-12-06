"""端到端验证：用线上 2026-12-04 真实缓存跑通「配额守卫 + 自动富化」全链路。

与 backend.test_backend（纯单元）不同，这里验证的是**接入之后**的行为：
  1. 覆盖分口径与 app.py::_field_coverage 完全一致（线上 /healthz 报告 24）；
  2. 真实缺字段的 10 条能被逐条补回并原子写回缓存；
  3. 一次调用只扣一次配额（passthrough 无双重计数）；
  4. reserve_after 硬底线、旧计数迁移、重启持久化、并发、失败退避、人工快照保护。
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from .app_integration import install, default_config
from .enrichment_scheduler import coverage, EnrichmentConfig
from .fake_app import FakeApp, app_field_coverage, load_live_cache, default_chat_fn
from .quota_ledger import QuotaLedger


def _write_legacy_counters(root: Path, used: int) -> None:
    (root / "quota_counters.json").write_text(
        json.dumps({"date": FakeApp.DAY, "counts": {"zhida": used}}),
        encoding="utf-8",
    )


def _make(tmp: str, *, data=None, chat_fn=None, legacy_used=None,
          config=None, **install_kw):
    root = Path(tmp)
    if legacy_used is not None:
        _write_legacy_counters(root, legacy_used)
    app = FakeApp(root, data=data, chat_fn=chat_fn)
    kw = dict(auto_start=False, attach_get_brief=False)
    kw.update(install_kw)
    integ = install(app, config=config, **kw)
    return app, integ


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    # ---------------------------------------------------------- 口径
    def test_coverage_matches_app_and_live_healthz(self):
        cache = load_live_cache()
        self.assertEqual(len(cache["items"]), 10)
        self.assertEqual(app_field_coverage(cache), 24)
        self.assertEqual(coverage(cache), app_field_coverage(cache))
        self.assertEqual(cache["date"], "2026-12-04")
        self.assertEqual(cache["generated_at"], "2026-12-04 22:47")

    # ---------------------------------------------------------- 主链路
    def test_end_to_end_real_data(self):
        app, integ = _make(self._tmp.name, legacy_used=42)
        before = app.load_today_cache()
        mtime_before = app.cache_path().stat().st_mtime_ns
        snap0 = {
            "punch": sum(1 for i in before["items"] if i.get("punch")),
            "lou": sum(1 for i in before["items"] if i.get("lou")),
            "crosscheck": sum(1 for i in before["items"] if i.get("crosscheck")),
            "kanshan": sum(1 for i in before["items"] if i.get("kanshan")),
            "generated_at": before["generated_at"],
            "notice": before["notice"],
            "digest": copy.deepcopy(before["digest"]),
        }
        self.assertEqual(snap0["punch"], 1)
        self.assertEqual(snap0["lou"], 1)
        self.assertEqual(snap0["crosscheck"], 3)
        self.assertEqual(snap0["kanshan"], 10)

        report = integ.run_once()
        self.assertEqual(report.scanned, 10)
        self.assertGreater(report.needed, 0)
        self.assertGreater(report.attempted, 0)
        self.assertGreater(report.succeeded, 0)
        self.assertGreater(report.fields_added, 0)
        self.assertGreater(report.coverage_after, report.coverage_before)
        self.assertTrue(report.written_back)

        after = app.load_today_cache()
        self.assertGreater(sum(1 for i in after["items"] if i.get("punch")),
                           snap0["punch"])
        self.assertGreater(sum(1 for i in after["items"] if i.get("lou")),
                           snap0["lou"])
        # 防劣化：原有富化/核验字段、时间戳、公告、digest 一律不动
        self.assertEqual(sum(1 for i in after["items"] if i.get("crosscheck")),
                         snap0["crosscheck"])
        self.assertEqual(sum(1 for i in after["items"] if i.get("kanshan")),
                         snap0["kanshan"])
        self.assertEqual(after["generated_at"], snap0["generated_at"])
        self.assertEqual(after["notice"], snap0["notice"])
        self.assertEqual(after["digest"], snap0["digest"])
        self.assertEqual(after["date"], "2026-12-04")
        # 写回不改变缓存年龄，避免打乱全量刷新节奏
        self.assertEqual(app.cache_path().stat().st_mtime_ns, mtime_before)
        # 内存缓存已失效，读到的就是补富化后的版本
        self.assertGreater(app_field_coverage(app.load_today_cache()), 24)

        # 无双重计数：used 增量 == 真实直答调用次数
        used_delta = integ.ledger.used("zhida") - 42
        self.assertEqual(used_delta, len(app.calls))
        stage = integ.ledger.snapshot()["resources"]["zhida"]["stages"]["enrich"]
        self.assertEqual(stage.get("delivered", 0), len(app.calls))
        self.assertEqual(stage.get("ok", 0), report.succeeded)
        self.assertEqual(stage.get("produced", 0), report.fields_added)

    def test_converges_within_quota_and_reserve_floor(self):
        app, integ = _make(self._tmp.name, legacy_used=42)
        rounds = []
        for _ in range(6):
            r = integ.run_once()
            rounds.append((r.stop_reason, r.attempted, r.coverage_after))
            if r.stop_reason == "nothing_to_do":
                break
        self.assertEqual(rounds[-1][0], "nothing_to_do")
        total_calls = sum(x[1] for x in rounds)
        self.assertLessEqual(total_calls, 10)          # 10 条各一次，不空转
        used = integ.ledger.used("zhida")
        self.assertEqual(used - 42, len(app.calls))
        self.assertLessEqual(used, 80 - default_config().reserve_after)
        final = app.load_today_cache()
        self.assertGreater(coverage(final), 24)
        for it in final["items"]:
            if it.get("type") == "dispute" and len(it.get("sides") or []) == 2:
                self.assertTrue(it.get("vote"))
                self.assertEqual(len(it.get("quotes") or []), 2)

    # ---------------------------------------------------------- 配额守卫
    def test_reserve_after_is_hard_floor(self):
        app, integ = _make(self._tmp.name, legacy_used=65)
        r = integ.run_once()
        self.assertEqual(r.stop_reason, "quota_exhausted")
        self.assertEqual(r.attempted, 0)
        self.assertEqual(len(app.calls), 0)
        self.assertEqual(integ.ledger.used("zhida"), 65)
        self.assertEqual(integ.ledger.remaining("zhida"), 15)

    def test_legacy_counter_migration_on_install(self):
        _write_legacy_counters(self.root, 42)
        app = FakeApp(self.root)
        integ = install(app, auto_start=False, attach_get_brief=False)
        self.assertEqual(integ.ledger.used("zhida"), 42)
        self.assertTrue((self.root / "quota_ledger.json").exists())

    def test_restart_persistence_and_no_rework(self):
        app, integ = _make(self._tmp.name, legacy_used=42)
        r1 = integ.run_once()
        used_after_r1 = integ.ledger.used("zhida")
        # 模拟进程重启：新账本读同一状态文件
        fresh_ledger = QuotaLedger(
            self.root / "quota_ledger.json",
            limits=dict(app.QUOTA_LIMITS),
            day_fn=app.today_str,
        )
        self.assertEqual(fresh_ledger.used("zhida"), used_after_r1)
        # 同一个 app 上重新 install，已完成的条目不应被重复调用
        app2 = FakeApp(self.root)
        # 用补富化后的缓存覆盖回去（重启后磁盘上就是这份）
        app2.atomic_write_json(app2.cache_path(), app.load_today_cache())
        integ2 = install(app2, auto_start=False, attach_get_brief=False)
        r2 = integ2.run_once()
        self.assertLessEqual(r2.needed, r1.needed)
        self.assertLessEqual(len(app2.calls), 10)

    def test_concurrent_runs_never_over_issue(self):
        app, integ = _make(self._tmp.name, legacy_used=60)
        errors = []

        def worker():
            try:
                integ.run_once()
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertLessEqual(integ.ledger.used("zhida"), 80)
        self.assertEqual(integ.ledger.used("zhida") - 60, len(app.calls))

    def test_windows_lock_permission_race_skips_without_raising(self):
        from .app_integration import _process_lock
        lock_path = self.root / "windows-lock-race.lock"
        with patch("backend.app_integration.os.open",
                   side_effect=PermissionError(13, "simulated Windows lock race")):
            with _process_lock(lock_path, timeout=0.01) as acquired:
                self.assertFalse(acquired)
        self.assertFalse(lock_path.exists())

    # ---------------------------------------------------------- 失败与保护
    def test_failure_backoff_and_global_fuse(self):
        def boom(_prompt: str) -> str:
            raise RuntimeError("429 upstream")

        app, integ = _make(self._tmp.name, legacy_used=42, chat_fn=boom)
        r1 = integ.run_once()
        self.assertGreater(r1.attempted, 0)
        self.assertEqual(r1.succeeded, 0)
        self.assertEqual(r1.fields_added, 0)
        self.assertFalse(r1.written_back)
        used_after_fail = integ.ledger.used("zhida")
        self.assertEqual(used_after_fail - 42, len(app.calls))

        integ.ledger.set_backoff("zhida", "enrich", 600, "test-fuse")
        r2 = integ.run_once()
        self.assertEqual(r2.stop_reason, "quota_backoff")
        self.assertEqual(r2.attempted, 0)
        self.assertEqual(integ.ledger.used("zhida"), used_after_fail)
        self.assertEqual(len(app.calls), used_after_fail - 42)

    def test_empty_output_does_not_write_back(self):
        app, integ = _make(
            self._tmp.name, legacy_used=42,
            chat_fn=lambda _p: json.dumps({}, ensure_ascii=False))
        before = app.load_today_cache()
        r = integ.run_once()
        self.assertEqual(r.succeeded, 0)
        self.assertEqual(r.fields_added, 0)
        self.assertFalse(r.written_back)
        self.assertEqual(app.load_today_cache(), before)

    def test_curated_snapshot_is_untouched(self):
        data = load_live_cache()
        data["provenance"] = "curated"
        app, integ = _make(self._tmp.name, legacy_used=42, data=data)
        r = integ.run_once()
        self.assertEqual(r.stop_reason, "no_cache")
        self.assertEqual(r.attempted, 0)
        self.assertEqual(len(app.calls), 0)
        self.assertEqual(app.load_today_cache()["provenance"], "curated")

    # ---------------------------------------------------------- 触发与观测
    def test_health_is_read_only(self):
        app, integ = _make(self._tmp.name, legacy_used=42)
        used = integ.ledger.used("zhida")
        h = integ.health()
        self.assertEqual(integ.ledger.used("zhida"), used)
        self.assertEqual(len(app.calls), 0)
        self.assertIn("quota_ledger", h)
        self.assertIn("enrichment", h)
        self.assertEqual(h["quota_ledger"]["zhida_used"], 42)
        self.assertEqual(h["enrichment"]["needed"] > 0, True)

    def test_kill_switch_disables_enrichment_but_keeps_ledger(self):
        with patch.dict(os.environ, {"ENRICH_ENABLED": "0"}):
            app, integ = _make(self._tmp.name, legacy_used=42,
                               attach_get_brief=True, auto_start=True)
        self.assertFalse(integ.enabled)
        self.assertEqual(integ.ledger.used("zhida"), 42)
        self.assertIsNone(integ.run_once())
        self.assertEqual(len(app.calls), 0)
        data = app.get_brief()
        self.assertIsInstance(data, dict)
        self.assertEqual(len(app.calls), 0)
        self.assertFalse(integ.health()["enrichment"]["enabled"])

    def test_attach_get_brief_triggers_non_blocking(self):
        app, integ = _make(
            self._tmp.name, legacy_used=42,
            attach_get_brief=True, interval_seconds=30)
        try:
            self.assertTrue(callable(app.get_brief))
            data = app.get_brief()          # 请求路径：不阻塞、不抛异常
            self.assertIsInstance(data, dict)
            # 确定性等待：join 真正的后台工作线程（enrichment-once），
            # 而非固定墙钟轮询。CI 共享 runner 上首轮（含懒加载导入）可能
            # 超过任意固定窗口，join 以实际完成为准，消除间歇性误报。
            deadline = time.monotonic() + 60
            for th in threading.enumerate():
                if th.name == "enrichment-once":
                    th.join(timeout=max(0.0, deadline - time.monotonic()))
            self.assertIsNotNone(integ._last_report)
        finally:
            integ.stop()
    def test_lazy_trigger_fires_on_fresh_monotonic_clock(self):
        # 回归：新启动 runner 的 time.monotonic() 基数可能 < interval_seconds，
        # 限频哨兵若为 0.0 会把首次惰性触发误吞（CI 间歇挂红根因）。
        app, integ = _make(
            self._tmp.name, legacy_used=42,
            attach_get_brief=True, interval_seconds=30)
        try:
            with patch("backend.app_integration.time.monotonic", return_value=5.0):
                self.assertTrue(integ.maybe_trigger())
            deadline = time.monotonic() + 60
            for th in threading.enumerate():
                if th.name == "enrichment-once":
                    th.join(timeout=max(0.0, deadline - time.monotonic()))
            self.assertIsNotNone(integ._last_report)
        finally:
            integ.stop()

    def test_run_offline_repeats_item_limited_rounds(self):
        app, integ = _make(self._tmp.name, legacy_used=42)
        with patch.object(integ, "run_once", wraps=integ.run_once) as run:
            report = integ.run_offline()
        self.assertEqual(report["attempted"], len(app.calls))
        self.assertGreater(report["fields_added"], 0)
        self.assertTrue(report["written_back"])
        self.assertGreaterEqual(run.call_count, 2)
        self.assertLessEqual(run.call_count, 3)
        self.assertIn(report["stop_reason"], ("completed", "nothing_to_do"))

    def test_run_offline_stops_on_backoff_without_polling(self):
        app, integ = _make(self._tmp.name, legacy_used=42)
        integ.ledger.set_backoff("zhida", "enrich", 600, "test-fuse")
        with patch.object(integ, "run_once", wraps=integ.run_once) as run:
            report = integ.run_offline()
        self.assertEqual(run.call_count, 1)
        self.assertEqual(report["stop_reason"], "quota_backoff")
        self.assertEqual(report["attempted"], 0)
        self.assertFalse(report["written_back"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
