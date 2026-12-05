# -*- coding: utf-8 -*-
"""离线任务补富化：生成/缓存 → 字段级补全 → 云函数上传。"""
import copy
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import app  # noqa: E402
from tests._app_state import AppStateTestCase  # noqa: E402


def make_brief():
    return {
        "date": app.today_str(),
        "source": "live",
        "generated_at": "2026-12-05 18:57:00",
        "notice": "保留公告",
        "digest": {"total": 1},
        "items": [{
            "rank": 1,
            "title": "测试热点",
            "question_url": "https://www.zhihu.com/question/123",
            "background": "完整背景",
            "crosscheck": {"fact": "已有核验"},
        }],
    }


class OfflineEnrichmentTests(AppStateTestCase):
    def setUp(self):
        super().setUp()
        app.DATA_DIR = self.tmp_path
        app.JOB_TRIGGER_TOKEN = "job-test-token"
        app.ZHIHU_ACCESS_SECRET = "test-secret"
        self.old_enrich = getattr(app, "_ENRICH", None)
        self.addCleanup(self._restore_enrich)
        self.addCleanup(self._clear_job)

    def _restore_enrich(self):
        app._ENRICH = self.old_enrich

    def _clear_job(self):
        with app._STATE_LOCK:
            app._JOB_STATE.clear()
            app._JOB_STATE.update({
                "running": False, "finished_at": "", "ok": False,
                "error": "", "date": "", "brief": None, "weekly": None,
            })

    @staticmethod
    def enrich_report(**changes):
        report = {
            "enabled": True,
            "stop_reason": "nothing_to_do",
            "rounds": [],
            "attempted": 1,
            "succeeded": 1,
            "fields_added": 2,
            "written_back": True,
        }
        report.update(changes)
        return report

    def run_job(self, cached, *, enrich_only):
        original = copy.deepcopy(cached)

        def enrich(**kwargs):
            self.assertEqual(kwargs, {})
            cached["items"][0]["punch"] = "新增锐评"
            cached["items"][0]["lou"] = {"items": [{"text": "新增导读"}]}
            return self.enrich_report()

        app._ENRICH = mock.Mock()
        app._ENRICH.run_offline.side_effect = enrich
        with mock.patch.object(app, "_start_background_refresh", return_value=True) as started, \
                mock.patch.object(app, "_refresh_active", return_value=False), \
                mock.patch.object(app, "load_today_cache", return_value=cached), \
                mock.patch("jobs.weekly_digest.build_weekly_digest", return_value={"dates": []}):
            app._scheduled_digest_job(enrich_only=enrich_only)
        self.assertTrue(app._JOB_STATE["ok"], app._JOB_STATE.get("error"))
        self.assertEqual(app._JOB_STATE["brief"]["items"][0]["punch"], "新增锐评")
        self.assertEqual(app._JOB_STATE["brief"]["items"][0]["lou"]["items"][0]["text"], "新增导读")
        self.assertEqual(app._JOB_STATE["brief"]["items"][0]["crosscheck"], original["items"][0]["crosscheck"])
        self.assertEqual(app._JOB_STATE["brief"]["generated_at"], original["generated_at"])
        self.assertEqual(app._JOB_STATE["brief"]["notice"], original["notice"])
        self.assertEqual(app._JOB_STATE["brief"]["digest"], original["digest"])
        self.assertTrue(app._JOB_STATE["enrichment"]["written_back"])
        return started

    def test_daily_job_enriches_before_returning_upload_payload(self):
        started = self.run_job(make_brief(), enrich_only=False)
        started.assert_called_once_with(force=True)
        self.assertEqual(app._JOB_STATE["mode"], "daily")

    def test_enrich_only_reuses_cache_without_regeneration(self):
        with mock.patch.object(app, "build_brief", side_effect=AssertionError("不得重新生成")):
            started = self.run_job(make_brief(), enrich_only=True)
        started.assert_not_called()
        self.assertEqual(app._JOB_STATE["mode"], "enrichOnly")

    def test_enrich_only_route_forwards_boolean_without_waiting(self):
        targets = []

        class FakeThread:
            def __init__(self, target, daemon):
                self.target = target
                self.daemon = daemon

            def start(self):
                targets.append(self.target)

        app._ENRICH = mock.Mock()
        app._ENRICH.run_offline.return_value = self.enrich_report()
        cached = make_brief()
        with mock.patch.object(app.threading, "Thread", FakeThread), \
                mock.patch.object(app, "_start_background_refresh", side_effect=AssertionError("不得触发生成")), \
                mock.patch.object(app, "load_today_cache", return_value=cached), \
                mock.patch("jobs.weekly_digest.build_weekly_digest", return_value={"dates": []}):
            response = app.app.test_client().post(
                "/jobs/daily",
                headers={"Authorization": "Bearer job-test-token"},
                json={"manual": True, "enrichOnly": True},
            )
            self.assertEqual(response.status_code, 202)
            targets[0]()
        self.assertTrue(app._JOB_STATE["ok"], app._JOB_STATE.get("error"))
        self.assertEqual(app._JOB_STATE["mode"], "enrichOnly")

    def test_enrich_only_restores_shared_brief_on_cold_start(self):
        cached = make_brief()
        app._ENRICH = mock.Mock()
        app._ENRICH.run_offline.return_value = self.enrich_report(
            attempted=0, succeeded=0, fields_added=0, written_back=False,
        )
        with mock.patch.object(app, "_start_background_refresh", side_effect=AssertionError("不得触发生成")), \
                mock.patch.object(app, "_fetch_remote_data", return_value=cached) as remote, \
                mock.patch("jobs.weekly_digest.build_weekly_digest", return_value={"dates": []}):
            app._scheduled_digest_job(enrich_only=True)
        self.assertTrue(app._JOB_STATE["ok"], app._JOB_STATE.get("error"))
        self.assertEqual(app._JOB_STATE["brief"]["generated_at"], cached["generated_at"])
        self.assertEqual(app.load_today_cache()["items"], cached["items"])
        remote.assert_called_once()
        self.assertEqual(remote.call_args.args[:2], ("brief", app.today_str()))

    def test_read_only_visitor_request_never_runs_offline_enrichment(self):
        app._ENRICH = mock.Mock()
        cached = make_brief()
        with mock.patch.dict(os.environ, {"READ_ONLY_WEB": "1"}, clear=False), \
                mock.patch.object(app, "load_today_cache", return_value=cached), \
                mock.patch.object(app, "_start_background_refresh", side_effect=AssertionError("不得触发生成")):
            self.assertIs(app.get_brief(), cached)
        app._ENRICH.run_offline.assert_not_called()
        app._ENRICH.run_once.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
