# -*- coding: utf-8 -*-
"""Phase 1 状态双写：候选、上传、镜像与故障隔离，全部使用内存后端。"""
import copy
import json
import unittest
import pathlib
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from unittest import mock

import app
from backend.run_state import (
    InMemoryStateStore, PostgresStateStore, RefreshOutcome,
    ShadowStateStore, build_state_store, sha256_json,
)
from tests._app_state import AppStateTestCase

DATE = "2026-12-05"
MD5 = "0123456789abcdef0123456789abcdef"


def make_brief(*, background="完整背景", punch="锐评", title="热点"):
    return {
        "date": DATE,
        "source": "live",
        "generated_at": "2026-12-05 18:57:00",
        "items": [{
            "rank": 1, "title": title,
            "question_url": "https://www.zhihu.com/question/123",
            "background": background, "punch": punch,
        }],
    }


def start_run(store, run_id="run-1"):
    store.start_run({
        "run_id": run_id, "trigger_source": "scheduled", "mode": "daily",
        "brief_date": DATE, "scheduled_for": "2026-12-05T12:00:00+00:00",
        "started_at": "2026-12-05T12:00:01+00:00", "quota_before": {},
    })


def accepted_candidate(store, brief, run_id="run-1"):
    outcome = RefreshOutcome(
        decision="accepted", reason_detail="测试候选", candidate=brief,
        old_candidate=None, new_coverage=2, new_ok_count=1,
        new_hot_signature=["123"],
    )
    return store.record_candidate(run_id, outcome.candidate_record())


class RunStateTests(unittest.TestCase):
    def setUp(self):
        self.store = InMemoryStateStore()
        start_run(self.store)

    def test_rejected_candidate_preserves_payload_metrics_and_reason(self):
        old = make_brief()
        new = make_brief(punch="")
        outcome = RefreshOutcome(
            decision="rejected", reason_code="coverage_regression",
            reason_detail="覆盖分下降", candidate=new, old_candidate=old,
            old_coverage=2, new_coverage=0, old_ok_count=1, new_ok_count=1,
            old_hot_signature=["123"], new_hot_signature=["123"], cooldown_seconds=900,
        )
        candidate_id = self.store.record_candidate("run-1", outcome.candidate_record())
        row = self.store.candidates[0]
        self.assertEqual(row["id"], candidate_id)
        self.assertEqual(row["decision"], "rejected")
        self.assertEqual(row["skip_reason_code"], "coverage_regression")
        self.assertEqual(row["old_coverage"], 2)
        self.assertEqual(row["new_coverage"], 0)
        self.assertEqual(row["payload"], new)
        self.assertEqual(row["old_payload_sha256"], sha256_json(old))

    def test_generation_is_pending_until_actual_upload_report(self):
        brief = make_brief()
        accepted_candidate(self.store, brief)
        self.store.finish_run("run-1", {
            "status": "succeeded", "final_outcome": "pending", "quota_after": {},
        })
        self.assertEqual(self.store.runs["run-1"]["final_outcome"], "pending")
        base = {
            "runId": "run-1", "briefDate": DATE,
            "generatedAt": brief["generated_at"], "contentSha256": sha256_json(brief),
        }
        started = self.store.record_publication({**base, "status": "uploading"})
        self.assertTrue(started["reported"])
        self.assertEqual(self.store.runs["run-1"]["final_outcome"], "pending")
        uploaded = [{"key": "digest/current.json", "fileId": "cos://current"}]
        self.store.record_publication({
            **base, "status": "uploading", "uploaded": uploaded, "file": uploaded[0],
        })
        self.store.record_publication({**base, "status": "uploaded", "uploaded": uploaded})
        snapshot = self.store.snapshots[0]
        self.assertEqual(snapshot["candidate_id"], self.store.candidates[0]["id"])
        self.assertEqual(snapshot["status"], "uploaded")
        self.assertFalse(snapshot["is_current"])
        self.assertEqual(self.store.runs["run-1"]["final_outcome"], "published")
        self.assertEqual(snapshot["manifest"]["uploaded"], uploaded)

    def test_upload_failure_keeps_partial_manifest_and_failure_reason(self):
        brief = make_brief()
        accepted_candidate(self.store, brief)
        base = {
            "runId": "run-1", "briefDate": DATE,
            "generatedAt": brief["generated_at"], "contentSha256": sha256_json(brief),
        }
        partial = [{"key": "digest/brief_2026-12-05.json", "fileId": "cos://brief"}]
        result = self.store.record_publication({
            **base, "status": "failed", "uploaded": partial,
            "file": {"key": "digest/current.json"}, "error": "COS denied",
        })
        self.assertTrue(result["reported"])
        self.assertEqual(self.store.snapshots[0]["status"], "failed")
        self.assertEqual(self.store.snapshots[0]["manifest"]["uploaded"], partial)
        self.assertEqual(self.store.runs["run-1"]["final_outcome"], "failed")
        self.assertEqual(self.store.runs["run-1"]["skip_reason_code"], "upload_failed")
        self.assertEqual(self.store.events[-1]["details"]["file"]["key"], "digest/current.json")

    def test_unchanged_mirror_is_verified_with_observed_hashes_and_schedule(self):
        brief = make_brief()
        accepted_candidate(self.store, brief)
        base = {
            "runId": "run-1", "briefDate": DATE,
            "generatedAt": brief["generated_at"], "contentSha256": sha256_json(brief),
        }
        self.store.record_publication({**base, "status": "uploaded", "uploaded": []})
        checked = [{
            "path": "data.js", "status": "verified", "http_status": 200,
            "expected_md5": MD5, "actual_md5": MD5,
            "expected_sha256": "a" * 64, "actual_sha256": "a" * 64,
        }]
        mirror_report = {
            "status": "verified", "briefDate": DATE,
            "generatedAt": brief["generated_at"], "dataMd5": MD5,
            "targetUrl": "https://mirror.example.com", "triggerSource": "scheduled",
            "scheduledFor": "2026-12-05T12:20:00+00:00", "checkedFiles": checked,
        }
        result = self.store.record_mirror(mirror_report)
        self.assertTrue(result["associated"])
        row = self.store.mirrors[0]
        self.assertEqual(row["status"], "verified")
        self.assertEqual(row["expected_md5"], row["actual_md5"])
        self.assertEqual(row["scheduled_for"], "2026-12-05T12:20:00+00:00")
        self.assertEqual(row["checked_files"], checked)
        self.assertTrue(self.store.snapshots[0]["is_current"])
        self.assertEqual(self.store.snapshots[0]["status"], "verified")
        self.store.record_mirror({**mirror_report, "scheduledFor": "2026-12-05T13:20:00+00:00"})
        self.assertEqual([item["attempt_no"] for item in self.store.mirrors], [1, 2])
        self.assertEqual(sum(item["is_current"] for item in self.store.snapshots), 1)

    def test_unmatched_mirror_failure_is_diagnostic_not_fake_history(self):
        result = self.store.record_mirror({
            "status": "failed", "briefDate": DATE, "generatedAt": "unknown",
            "targetUrl": "https://mirror.example.com", "error": "origin unavailable",
        })
        self.assertTrue(result["reported"])
        self.assertFalse(result["associated"])
        self.assertIsNone(self.store.mirrors[0]["snapshot_id"])
        self.assertEqual(self.store.mirrors[0]["details"]["association"]["status"], "unmatched")
        self.assertEqual(self.store.candidates, [])

    def test_shadow_store_is_disabled_by_default_and_never_raises(self):
        disabled = build_state_store({}, log=lambda message: None)
        self.assertFalse(disabled.enabled)
        self.assertFalse(disabled.record_publication({})["reported"])
        lazy = build_state_store({
            "DIGEST_STATE_ENABLED": "1", "DIGEST_DATABASE_URL": "postgresql://unused",
        })
        self.assertIsInstance(lazy.backend, PostgresStateStore)

        class Broken:
            backend_name = "broken"
            def start_run(self, payload):
                raise RuntimeError("database unavailable")
            def record_publication(self, report):
                raise RuntimeError("database unavailable")

        logs = []
        shadow = ShadowStateStore(Broken(), log=logs.append)
        self.assertIsNone(shadow.start_run({"run_id": "x"}))
        result = shadow.record_publication({})
        self.assertFalse(result["reported"])
        self.assertIn("database unavailable", result["error"])
        self.assertEqual(len(logs), 2)


class AppStateIntegrationTests(AppStateTestCase):
    def setUp(self):
        super().setUp()
        app.DATA_DIR = self.tmp_path
        app.JOB_TRIGGER_TOKEN = "state-test-token"
        app.ZHIHU_ACCESS_SECRET = "test-secret"
        self.memory = InMemoryStateStore()
        app._RUN_STATE = ShadowStateStore(self.memory, log=lambda message: None)
        app._ENRICH = mock.Mock()
        app._ENRICH.run_offline.return_value = {
            "enabled": True, "stop_reason": "nothing_to_do", "rounds": [],
            "attempted": 0, "succeeded": 0, "fields_added": 0, "written_back": False,
        }
        self.brief = make_brief()
        self.brief["date"] = app.today_str()
        app.atomic_write_json(app.cache_path(), self.brief)

    def auth(self):
        return {"Authorization": "Bearer state-test-token"}

    def test_job_records_enrichment_quota_skip_and_returns_run_id(self):
        app._ENRICH.run_offline.return_value = {
            "enabled": True, "stop_reason": "quota_exhausted", "rounds": [],
            "attempted": 0, "succeeded": 0, "fields_added": 0, "written_back": False,
            "coverage_before": 2, "coverage_after": 2,
        }
        with mock.patch("jobs.weekly_digest.build_weekly_digest", return_value={"dates": []}):
            app._scheduled_digest_job(enrich_only=True, trigger_source="scheduled")
        run_id = app._JOB_STATE["run_id"]
        self.assertTrue(run_id)
        self.assertTrue(app._JOB_STATE["ok"])
        run = self.memory.runs[run_id]
        self.assertEqual(run["details"]["enrichment"]["stop_reason"], "quota_exhausted")
        self.assertEqual(run["final_outcome"], "pending")
        self.assertEqual(self.memory.candidates[-1]["skip_reason_code"], "quota_exhausted")
        response = app.app.test_client().get("/jobs/daily/result", headers=self.auth())
        self.assertEqual(response.json["run_id"], run_id)
        self.assertEqual(response.json["generation"]["reason_code"], "quota_exhausted")

    def test_rejected_full_candidate_is_stored_and_old_cache_is_reused(self):
        old = copy.deepcopy(app.load_today_cache())
        degraded = copy.deepcopy(old)
        degraded["items"][0]["background"] = app.NO_BACKGROUND
        degraded["items"][0]["punch"] = ""
        app.build_brief = lambda: degraded

        class ImmediateThread:
            def __init__(self, target, daemon):
                self.target = target
            def start(self):
                self.target()

        with mock.patch.object(app.threading, "Thread", ImmediateThread), \
                mock.patch("jobs.weekly_digest.build_weekly_digest", return_value={"dates": []}):
            app._scheduled_digest_job(trigger_source="scheduled")
        self.assertTrue(app._JOB_STATE["ok"])
        candidates = self.memory.candidates
        self.assertTrue(any(row["decision"] == "rejected"
                            and row["skip_reason_code"] in ("zero_success", "quality_regression")
                            for row in candidates))
        self.assertEqual(app._JOB_STATE["brief"], old)

    def test_report_routes_require_token_and_return_no_store(self):
        client = app.app.test_client()
        self.assertEqual(client.post("/jobs/publication", json={}).status_code, 401)
        self.assertEqual(client.post("/jobs/mirror", json={}).status_code, 401)
        run_id = "api-run"
        start_run(self.memory, run_id)
        brief = make_brief()
        response = client.post("/jobs/publication", headers=self.auth(), json={
            "runId": run_id, "status": "uploaded", "briefDate": DATE,
            "generatedAt": brief["generated_at"], "contentSha256": sha256_json(brief),
            "uploaded": [],
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["state_reported"])
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    def test_database_failure_does_not_fail_offline_job(self):
        class Broken:
            backend_name = "broken"
            def __getattr__(self, name):
                raise RuntimeError("state offline")
        app._RUN_STATE = ShadowStateStore(Broken(), log=lambda message: None)
        with mock.patch("jobs.weekly_digest.build_weekly_digest", return_value={"dates": []}):
            app._scheduled_digest_job(enrich_only=True)
        self.assertTrue(app._JOB_STATE["ok"])
        self.assertEqual(app._JOB_STATE["brief"]["date"], app.today_str())


if __name__ == "__main__":
    unittest.main(verbosity=2)
