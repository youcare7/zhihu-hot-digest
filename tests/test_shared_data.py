# -*- coding: utf-8 -*-
"""共享 JSON 存储、Web 只读与受保护离线任务入口的回归测试。"""
import copy
import io
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
from tests._app_state import AppStateTestCase  # noqa: E402

DATE = app.today_str()
REMOTE_BASE = "https://storage.example.com/public"


def brief():
    return {
        "date": DATE,
        "source": "cache",
        "items": [{
            "rank": 1,
            "title": "共享简报",
            "background": "完整背景",
        }],
    }


class TestSharedData(AppStateTestCase):
    def setUp(self):
        super().setUp()
        app.DATA_DIR = self.tmp_path
        app.DATA_REMOTE_BASE_URL = REMOTE_BASE
        app.DATA_REMOTE_TTL_SECONDS = 60
        app.JOB_TRIGGER_TOKEN = "job-test-token"
        app._REMOTE_DATA_CACHE.clear()

    def tearDown(self):
        app._REMOTE_DATA_CACHE.clear()
        with app._STATE_LOCK:
            app._JOB_STATE.update({
                "running": False,
                "finished_at": "",
                "ok": False,
                "error": "",
                "date": "",
                "brief": None,
                "weekly": None,
            })
        super().tearDown()

    def test_remote_brief_url_is_https_and_date_scoped(self):
        self.assertEqual(
            app._remote_data_url("brief", DATE),
            f"{REMOTE_BASE}/digest/brief_{DATE}.json",
        )
        app.DATA_REMOTE_BASE_URL = "http://storage.example.com/public"
        self.assertEqual(app._remote_data_url("brief", DATE), "")

    def test_load_remote_today_brief_atomically_caches_local_copy(self):
        remote = brief()
        with mock.patch.object(app, "today_str", return_value=DATE), \
                mock.patch.object(app, "_fetch_remote_data", return_value=remote) as fetched, \
                mock.patch.object(app, "atomic_write_json") as written:
            self.assertIs(app._load_remote_today_brief(), remote)
        fetched.assert_called_once()
        self.assertEqual(written.call_args.args[0], app.cache_path())
        self.assertIs(written.call_args.args[1], remote)

    def test_remote_brief_rebuilds_stale_digest_before_caching(self):
        remote = brief()
        remote["items"][0].update({
            "type": "dispute",
            "claim_type": "inference",
            "sides": [{"label": "甲", "claim": "A"}, {"label": "乙", "claim": "B"}],
        })
        remote["digest"] = {"total": 99, "insights": ["观感对观感"]}
        with mock.patch.object(app, "today_str", return_value=DATE), \
                mock.patch.object(app, "_fetch_remote_data", return_value=remote), \
                mock.patch.object(app, "atomic_write_json") as written:
            result = app._load_remote_today_brief()
        self.assertEqual(result["digest"]["total"], 1)
        self.assertEqual(result["digest"]["claim_counts"]["impression"], 0)
        self.assertNotIn("观感", "\n".join(result["digest"]["insights"]))
        self.assertIs(written.call_args.args[1], result)

    def test_read_only_web_prefers_shared_brief_and_never_starts_generation(self):
        with mock.patch.dict(os.environ, {"READ_ONLY_WEB": "1"}, clear=False), \
                mock.patch.object(app, "MOCK_MODE", False), \
                mock.patch.object(app, "load_today_cache", return_value=None), \
                mock.patch.object(app, "_load_remote_today_brief", return_value=brief()), \
                mock.patch.object(app, "_start_background_refresh", side_effect=AssertionError("只读 Web 不得触发生成")):
            self.assertEqual(app.get_brief(), brief())

    def test_read_only_web_uses_recent_shared_brief_across_midnight(self):
        previous = brief()
        previous["date"] = "2026-12-05"
        with mock.patch.dict(os.environ, {"READ_ONLY_WEB": "1"}, clear=False), \
                mock.patch.object(app, "MOCK_MODE", False), \
                mock.patch.object(app, "load_today_cache", return_value=None), \
                mock.patch.object(app, "_load_remote_today_brief", return_value=None), \
                mock.patch.object(app, "_load_remote_recent_brief", return_value=previous), \
                mock.patch.object(app, "_start_background_refresh", side_effect=AssertionError("只读 Web 不得触发生成")):
            result = app.get_brief()
        self.assertIs(result, previous)
        self.assertEqual(result["date"], "2026-12-05")

    def test_recent_shared_brief_keeps_real_date_and_never_writes_today_cache(self):
        app.FALLBACK_PREV_MAX_DAYS = 2
        previous = brief()
        previous["date"] = "2026-12-05"
        with mock.patch.object(app, "today_str", return_value="2026-12-06"), \
                mock.patch.object(app, "_fetch_remote_data", return_value=previous) as fetched, \
                mock.patch.object(app, "atomic_write_json") as written:
            result = app._load_remote_recent_brief()
        self.assertEqual(result["date"], "2026-12-05")
        self.assertEqual(result["source"], "cache")
        self.assertEqual(result["reused_on"], "2026-12-06")
        self.assertIn("今日简报尚未发布", result["notice"])
        self.assertEqual(fetched.call_args.args, ("current",))
        with mock.patch.object(app, "today_str", return_value="2026-12-06"):
            # 校验器必须与构造结果使用同一个模拟日期，避免真实日期跨天后误报。
            self.assertTrue(fetched.call_args.kwargs["validator"](previous))
        written.assert_not_called()

    def test_recent_shared_brief_rebuilds_stale_digest_without_touching_deep_articles(self):
        app.FALLBACK_PREV_MAX_DAYS = 2
        previous = brief()
        previous["date"] = "2026-12-05"
        previous["items"][0].update({
            "type": "dispute",
            "claim_type": "inference",
            "sides": [{"label": "甲", "claim": "A"}, {"label": "乙", "claim": "B"}],
            "deep_article": {"sections": [{"heading": "背景", "paragraphs": ["保留深读正文"]}]},
        })
        previous["digest"] = {"total": 99, "insights": ["其余 1 条属于观感对观感"]}
        deep_before = copy.deepcopy(previous["items"][0]["deep_article"])
        with mock.patch.object(app, "today_str", return_value="2026-12-06"), \
                mock.patch.object(app, "_fetch_remote_data", return_value=previous), \
                mock.patch.object(app, "atomic_write_json") as written:
            result = app._load_remote_recent_brief()
        self.assertEqual(result["digest"]["total"], 1)
        self.assertEqual(result["digest"]["claim_counts"]["impression"], 0)
        self.assertNotIn("观感", "\n".join(result["digest"]["insights"]))
        self.assertEqual(result["items"][0]["deep_article"], deep_before)
        self.assertEqual(result["date"], "2026-12-05")
        self.assertEqual(result["reused_on"], "2026-12-06")
        written.assert_not_called()

    def test_recent_shared_brief_rejects_stale_future_and_simulated_data(self):
        app.FALLBACK_PREV_MAX_DAYS = 2
        previous = brief()
        with mock.patch.object(app, "today_str", return_value="2026-12-06"):
            for date in ("2026-12-03", "2026-12-06", "2026-12-07", "invalid"):
                with self.subTest(date=date):
                    previous["date"] = date
                    self.assertFalse(app._valid_remote_recent_brief(previous))
            previous["date"] = "2026-12-05"
            previous["provenance"] = "curated"
            self.assertFalse(app._valid_remote_recent_brief(previous))

    def test_read_only_web_without_shared_data_returns_fallback(self):
        sentinel = {"date": DATE, "source": "fallback", "items": []}
        with mock.patch.dict(os.environ, {"READ_ONLY_WEB": "1"}, clear=False), \
                mock.patch.object(app, "MOCK_MODE", False), \
                mock.patch.object(app, "load_today_cache", return_value=None), \
                mock.patch.object(app, "_load_remote_today_brief", return_value=None), \
                mock.patch.object(app, "_load_remote_recent_brief", return_value=None), \
                mock.patch.object(app, "_fallback_with_refresh_state", return_value=sentinel), \
                mock.patch.object(app, "_start_background_refresh", side_effect=AssertionError("只读 Web 不得触发生成")):
            self.assertIs(app.get_brief(), sentinel)

    def test_archive_falls_back_to_shared_json(self):
        archived = {"date": "2026-12-04", "items": [{"title": "历史归档"}]}
        with mock.patch.object(app, "_fetch_remote_data", return_value=archived), \
                mock.patch.object(app, "atomic_write_json") as written:
            self.assertEqual(app.load_archive("2026-12-04"), archived)
        self.assertEqual(written.call_args.args[0], app.DATA_DIR / "archive" / "2026-12-04.json")

    def test_weekly_route_uses_shared_json_first(self):
        weekly = {
            "dates": [DATE],
            "type_counts": {"dispute": 1, "consensus": 0, "verify": 0},
            "top_disputes": [],
        }
        with mock.patch.object(app, "_fetch_remote_data", return_value=weekly):
            response = app.app.test_client().get("/weekly/data.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("window.WEEKLY_DATA", response.get_data(as_text=True))
        self.assertEqual(json.loads(response.get_data(as_text=True).split("=", 1)[1].rstrip(";\n"))["dates"], [DATE])

    def test_job_routes_require_internal_token(self):
        client = app.app.test_client()
        self.assertEqual(client.post("/jobs/daily").status_code, 401)
        self.assertEqual(client.get("/jobs/daily/result").status_code, 401)

    def test_job_trigger_returns_accepted_without_waiting_for_generation(self):
        class FakeThread:
            def __init__(self, target, daemon):
                self.target = target
                self.daemon = daemon

            def start(self):
                return None

        client = app.app.test_client()
        with mock.patch.object(app, "ZHIHU_ACCESS_SECRET", "test-secret"), \
                mock.patch.object(app.threading, "Thread", FakeThread):
            response = client.post(
                "/jobs/daily",
                headers={"Authorization": "Bearer job-test-token"},
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json, {"ok": True, "running": True, "started": True})

    def test_scheduled_force_refresh_bypasses_fresh_cache_ttl(self):
        """定时任务必须真正生成，不能把刚同步的新鲜缓存误当作完成。"""
        cached = brief()
        refreshed = brief()
        refreshed["generated_at"] = "2026-12-05 09:12:00"
        refreshed["source"] = "scheduled-test"

        class ImmediateThread:
            def __init__(self, target, daemon):
                self.target = target
                self.daemon = daemon

            def start(self):
                self.target()

        app.CACHE_TTL_SECONDS = 6 * 3600
        with mock.patch.object(app, "cache_age_seconds", return_value=60), \
                mock.patch.object(app, "load_today_cache", return_value=cached), \
                mock.patch.object(app, "build_brief", return_value=refreshed) as built, \
                mock.patch.object(app.threading, "Thread", ImmediateThread):
            self.assertTrue(app._start_background_refresh(force=True))
        built.assert_called_once_with()
        self.assertEqual(
            json.loads(app.cache_path().read_text(encoding="utf-8"))["source"],
            "scheduled-test",
        )
        self.assertFalse(app._refresh_active())

    def test_job_archive_rejects_curated_and_any_offsite_links(self):
        base = brief()
        base["items"] = [
            dict(base["items"][0], rank=rank,
                 question_url=f"https://www.zhihu.com/question/{rank}")
            for rank in range(1, 6)
        ]

        def clone():
            return json.loads(json.dumps(base, ensure_ascii=False))

        curated = clone()
        curated["provenance"] = "curated"
        offsite_question = clone()
        offsite_question["items"][0]["question_url"] = "https://example.com/offsite"
        offsite_reading = clone()
        offsite_reading["items"][0]["reading"] = [{
            "title": "站外材料", "url": "https://example.com/evidence",
        }]
        archive_path = self.tmp_path / "archive" / f"{DATE}.json"
        archive_path.parent.mkdir()
        archive_path.write_text("既有健康归档", encoding="utf-8")
        for candidate in (curated, offsite_question, offsite_reading):
            with self.subTest(provenance=candidate.get("provenance"),
                              offsite=app._offsite_link_count(candidate)):
                self.assertIsNone(app._build_job_archive(candidate))
                self.assertEqual(archive_path.read_text(encoding="utf-8"), "既有健康归档")

    def test_job_result_returns_brief_and_weekly_only_after_success(self):
        weekly = {"dates": [DATE], "type_counts": {}, "top_disputes": []}
        archive = {"date": DATE, "source": "cache", "items": brief()["items"]}
        timeline = {"archive_files": 1, "topics": []}
        with app._STATE_LOCK:
            app._JOB_STATE.update({
                "running": False,
                "ok": True,
                "error": "",
                "date": DATE,
                "brief": brief(),
                "weekly": weekly,
                "archive": archive,
                "timeline": timeline,
                "finished_at": "2026-12-05 09:00:00",
            })
        response = app.app.test_client().get(
            "/jobs/daily/result",
            headers={"Authorization": "Bearer job-test-token"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["ok"])
        self.assertEqual(response.json["brief"]["date"], DATE)
        self.assertEqual(response.json["weekly"], weekly)
        self.assertEqual(response.json["archive"], archive)
        self.assertEqual(response.json["timeline"], timeline)


def quota_state_payload(**changes):
    payload = {
        "date": DATE,
        "counters": {
            "date": DATE,
            "counts": {"zhida": 10, "web_search": 5},
        },
        "ledger": {
            "date": DATE,
            "counts": {"zhida": 10},
            "resources": {"zhida": {"used": 10, "stages": {}}},
        },
    }
    payload.update(changes)
    return payload


class TestQuotaStatePersistence(AppStateTestCase):
    """配额计数持久化：容器重建后从共享存储恢复当日计数，防止重复烧配额。"""

    def setUp(self):
        super().setUp()
        app.DATA_DIR = self.tmp_path
        app.DATA_REMOTE_BASE_URL = REMOTE_BASE
        app.DATA_REMOTE_TTL_SECONDS = 60
        app._REMOTE_DATA_CACHE.clear()

    def tearDown(self):
        app._REMOTE_DATA_CACHE.clear()
        super().tearDown()

    def _sync(self, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(body)):
            app._sync_remote_quota_state()

    def test_quota_remote_url_is_dateless_json(self):
        self.assertEqual(
            app._remote_data_url("quota"),
            f"{REMOTE_BASE}/digest/quota_state.json",
        )

    def test_sync_merges_counters_taking_day_max(self):
        day = app.today_str()
        local = {"date": day, "counts": {"zhida": 30, "hot_list": 3}}
        (self.tmp_path / "quota_counters.json").write_text(
            json.dumps(local, ensure_ascii=False), encoding="utf-8")
        self._sync(quota_state_payload())
        merged = json.loads(
            (self.tmp_path / "quota_counters.json").read_text(encoding="utf-8"))
        self.assertEqual(merged["date"], day)
        self.assertEqual(merged["counts"]["zhida"], 30)      # 本地更大，保留
        self.assertEqual(merged["counts"]["web_search"], 5)  # 远端新增，恢复
        self.assertEqual(merged["counts"]["hot_list"], 3)

    def test_sync_takes_remote_when_local_missing(self):
        day = app.today_str()
        self._sync(quota_state_payload())
        counters = json.loads(
            (self.tmp_path / "quota_counters.json").read_text(encoding="utf-8"))
        self.assertEqual(counters["counts"]["zhida"], 10)
        ledger = json.loads(
            (self.tmp_path / "quota_ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(ledger["date"], day)

    def test_sync_converts_snapshot_to_raw_ledger_without_mixed_schema(self):
        day = app.today_str()
        self._sync(quota_state_payload(
            counters=None,
            ledger={
                "date": day,
                "resources": {"zhida": {"used": 14, "stages": {
                    "enrich": {"attempts": 3, "delivered": "bad", "ok": 2, "produced": 5},
                }}},
            },
        ))
        raw = json.loads((self.tmp_path / "quota_ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], 2)
        self.assertEqual(raw["counts"]["zhida"], 14)
        self.assertNotIn("resources", raw)
        self.assertEqual(raw["stages"]["zhida"]["enrich"]["delivered"], 0)
        self.assertEqual(raw["stages"]["zhida"]["enrich"]["produced"], 5)

    def test_sync_merges_each_resource_across_raw_ledger_and_counters(self):
        day = app.today_str()
        (self.tmp_path / "quota_ledger.json").write_text(json.dumps({
            "date": day, "counts": {"zhida": 8, "web_search": 9},
        }), encoding="utf-8")
        self._sync(quota_state_payload(
            counters={"date": day, "counts": {"zhida": 12, "web_search": 2}},
            ledger={"date": day, "counts": {"zhida": 10, "web_search": 4}},
        ))
        raw = json.loads((self.tmp_path / "quota_ledger.json").read_text(encoding="utf-8"))
        counters = json.loads((self.tmp_path / "quota_counters.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["counts"]["zhida"], 12)
        self.assertEqual(raw["counts"]["web_search"], 9)
        self.assertEqual(counters["counts"], raw["counts"])

    def test_sync_ignores_other_day_and_malformed_payload(self):
        day = app.today_str()
        local = {"date": day, "counts": {"zhida": 7}}
        (self.tmp_path / "quota_counters.json").write_text(
            json.dumps(local, ensure_ascii=False), encoding="utf-8")
        self._sync(quota_state_payload(
            counters={"date": "2026-12-01", "counts": {"zhida": 99}},
            ledger={"date": "2026-12-01", "resources": {}},
        ))
        after = json.loads(
            (self.tmp_path / "quota_counters.json").read_text(encoding="utf-8"))
        self.assertEqual(after["counts"]["zhida"], 7)  # 跨日状态不得覆盖今天
        self.assertFalse((self.tmp_path / "quota_ledger.json").exists())

        for bad in (None, [], {"counters": {"date": 123, "counts": {}}}, {"ledger": "x"}):
            with self.subTest(bad=bad):
                body = json.dumps(bad).encode("utf-8")
                with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(body)):
                    app._sync_remote_quota_state()  # 不得抛异常
                self.assertEqual(json.loads(
                    (self.tmp_path / "quota_counters.json").read_text(encoding="utf-8")
                )["counts"]["zhida"], 7)

    def test_collect_quota_state_packages_counters_and_ledger(self):
        day = app.today_str()
        (self.tmp_path / "quota_ledger.json").write_text(json.dumps(
            {"date": day, "counts": {"zhida": 12}, "resources": {}},
            ensure_ascii=False), encoding="utf-8")
        state = app._collect_quota_state()
        self.assertEqual(state["date"], day)
        self.assertEqual(state["counters"]["date"], day)
        self.assertIn("zhida", state["counters"]["counts"])
        self.assertEqual(state["ledger"]["counts"]["zhida"], 12)
        # 跨日账本不得打包（防止把昨天状态上传到今天的键下）
        (self.tmp_path / "quota_ledger.json").write_text(json.dumps(
            {"date": "2026-12-01", "counts": {}}, ensure_ascii=False), encoding="utf-8")
        state = app._collect_quota_state()
        self.assertIsNone(state["ledger"])

    def test_job_result_includes_quota_state(self):
        quota = quota_state_payload()
        with app._STATE_LOCK:
            app._JOB_STATE.update({
                "running": False, "ok": True, "error": "",
                "date": DATE, "brief": brief(), "weekly": None,
                "quota": quota, "finished_at": "2026-12-05 09:00:00",
            })
        app.JOB_TRIGGER_TOKEN = "job-test-token"
        try:
            response = app.app.test_client().get(
                "/jobs/daily/result",
                headers={"Authorization": "Bearer job-test-token"},
            )
        finally:
            app.JOB_TRIGGER_TOKEN = ""
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["quota"], quota)


if __name__ == "__main__":
    unittest.main()
