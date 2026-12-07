# -*- coding: utf-8 -*-
"""离线任务、只读 Web、每周聚合与共享存储的回归测试。"""
import contextlib
import datetime
import io
import json
import os
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
from jobs import run_digest, weekly_digest  # noqa: E402
from storage.store import LocalFileStore  # noqa: E402
from tests._app_state import AppStateTestCase  # noqa: E402


class TestWeeklyDigest(AppStateTestCase):
    def setUp(self):
        super().setUp()
        self.archive = self.tmp_path / "archive"
        self.archive.mkdir()
        self.old_archive = weekly_digest.ARCHIVE_DIR
        weekly_digest.ARCHIVE_DIR = self.archive

    def tearDown(self):
        weekly_digest.ARCHIVE_DIR = self.old_archive
        super().tearDown()

    def write(self, name, data):
        (self.archive / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_recent_seven_days_counts_urls_and_bad_files(self):
        self.write("2026-12-04.json", {"items": [
            {"type": "dispute", "title": "新分歧", "question_url": "https://www.zhihu.com/question/42"},
            {"type": "consensus"}, {"type": "verify"}, {"type": "unknown"}, "bad-item",
        ]})
        self.write("2026-11-29.json", {"items": [{"type": "dispute", "title": "边界日期"}]})
        self.write("2026-11-28.json", {"items": [{"type": "dispute", "title": "超出窗口"}]})
        self.write("2026-12-02.json", {"items": [{
            "type": "dispute", "title": "未标注的站外归档",
            "question_url": "https://example.com/offsite",
        }]})
        self.write("2026-12-01.json", {"provenance": "curated", "items": [{
            "type": "dispute", "title": "人工整理归档",
        }]})
        (self.archive / "2026-12-03.json").write_text("bad json", encoding="utf-8")
        self.write("notes.json", {"items": [{"type": "dispute"}]})

        result = weekly_digest.build_weekly_digest(today=datetime.date(2026, 12, 5))
        self.assertEqual(result["dates"], ["2026-12-04", "2026-11-29"])
        self.assertEqual(result["days_count"], 2)
        self.assertEqual(result["type_counts"], {"dispute": 2, "consensus": 1, "verify": 2})
        self.assertEqual([d["title"] for d in result["top_disputes"]], ["新分歧", "边界日期"])
        self.assertEqual(result["top_disputes"][0]["url"], "https://www.zhihu.com/question/42")
        self.assertNotIn("超出窗口", json.dumps(result, ensure_ascii=False))

    def test_weekly_javascript_is_validated_escaped_and_nosniff(self):
        app.DATA_DIR = self.tmp_path
        title = "</script><script>alert(1)</script>\u2028"
        (self.tmp_path / "weekly_latest.json").write_text(json.dumps({
            "dates": ["2026-12-04"], "days_count": 1,
            "type_counts": {"dispute": 1, "consensus": 0, "verify": 0},
            "top_disputes": [{"date": "2026-12-04", "title": title, "url": ""}],
        }), encoding="utf-8")
        response = app.app.test_client().get("/weekly/data.js")
        text = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertTrue(text.startswith("window.WEEKLY_DATA = "))
        self.assertNotIn("</script><script>", text)
        self.assertIn(r"\u003c/script\u003e", text)
        self.assertIn(r"\u2028", text)
        payload = json.loads(text[len("window.WEEKLY_DATA = "):].rstrip().rstrip(";"))
        self.assertEqual(payload["top_disputes"][0]["title"], title)

    def test_local_store_pool_preserves_date_and_round_trip(self):
        store = LocalFileStore(self.tmp_path)
        store.put_pool("2026-12-05", [{"title": "条目"}])
        raw = json.loads(store.pool_path("2026-12-05").read_text(encoding="utf-8"))
        self.assertEqual(raw["date"], "2026-12-05")
        self.assertEqual(store.get_pool("2026-12-05"), [{"title": "条目"}])
        self.assertEqual(store.get_pool("2026-12-04"), [])


class TestReadOnlyAndJobs(AppStateTestCase):
    def setUp(self):
        super().setUp()
        self.old_read_only = os.environ.get("READ_ONLY_WEB")
        app.MOCK_MODE = False
        app._log = lambda message: None

    def tearDown(self):
        if self.old_read_only is None:
            os.environ.pop("READ_ONLY_WEB", None)
        else:
            os.environ["READ_ONLY_WEB"] = self.old_read_only
        super().tearDown()

    def test_read_only_cold_cache_never_starts_generation(self):
        os.environ["READ_ONLY_WEB"] = "1"
        app.load_today_cache = lambda: None
        app._fallback_with_refresh_state = lambda refreshing=False: {"source": "fallback", "refreshing": refreshing}
        app._start_background_refresh = lambda: self.fail("只读 Web 不得启动后台生成")
        self.assertEqual(app.get_brief(), {"source": "fallback", "refreshing": False})

    def test_read_only_cache_hit_never_schedules_refresh(self):
        os.environ["READ_ONLY_WEB"] = "true"
        app.load_today_cache = lambda: {"source": "live", "items": []}
        with mock.patch.object(app, "_maybe_background_refresh", side_effect=AssertionError("只读缓存命中不得刷新")):
            self.assertEqual(app.get_brief()["source"], "live")

    def test_read_only_install_starts_no_enrichment_threads(self):
        os.environ["READ_ONLY_WEB"] = "1"
        from backend.app_integration import Integration, install
        original = app.get_brief
        with mock.patch.object(Integration, "start_background", side_effect=AssertionError("只读模式不得启动富化线程")):
            integration = install(app, data_dir=self.tmp_path)
        self.assertIs(app.get_brief, original)
        integration.stop()

    def run_job(self, mode, brief):
        output = io.StringIO()
        with mock.patch.object(app, "generate_and_cache", return_value=brief):
            with contextlib.redirect_stdout(output):
                code = run_digest.main(["--mode", mode])
        return code, json.loads(output.getvalue())

    def test_offline_job_counts_health_and_preserves_mode(self):
        brief = {"date": "2026-12-05", "items": [
            {"background": "完整背景"}, {"background": app.NO_BACKGROUND},
        ]}
        code, result = self.run_job("evening", brief)
        self.assertEqual(code, 0)
        self.assertEqual(result["mode"], "evening")
        self.assertEqual(result["ok_items"], 1)
        self.assertTrue(result["ok"])

    def test_offline_job_rejects_zero_healthy_items(self):
        code, result = self.run_job("full", {"items": [{"background": app.NO_BACKGROUND}]})
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["ok_items"], 0)

    def test_offline_job_uses_shared_health_counter(self):
        brief = {"date": "2026-12-05", "items": []}
        output = io.StringIO()
        with mock.patch.object(app, "generate_and_cache", return_value=brief), \
                mock.patch.object(app, "_count_ok", return_value=3) as counter, \
                contextlib.redirect_stdout(output):
            code = run_digest.main(["--mode", "morning"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["ok_items"], 3)
        counter.assert_called_once_with(brief)

    def test_enrich_reports_failure_without_written_result(self):
        app._ENRICH = SimpleNamespace(run_once=lambda: None)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = run_digest.main(["--mode", "enrich"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
