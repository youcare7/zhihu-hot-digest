# -*- coding: utf-8 -*-
"""定时任务必须发布深读关联后的简报，而不是关联前旧变量。"""
import copy
import json
import pathlib
import sys
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import app
from backend.run_state import InMemoryStateStore, ShadowStateStore
from tests._app_state import AppStateTestCase


class ScheduledTopicLinkTests(AppStateTestCase):
    def test_final_candidate_and_archive_use_backfilled_brief(self):
        app.DATA_DIR = self.tmp_path
        app.ZHIHU_ACCESS_SECRET = "test-secret"
        memory = InMemoryStateStore()
        app._RUN_STATE = ShadowStateStore(memory, log=lambda message: None)
        brief = {
            "date": app.today_str(), "source": "live",
            "generated_at": "2026-12-06 18:57:00",
            "items": [{
                "rank": rank, "title": f"真实热点 {rank}",
                "question_url": f"https://www.zhihu.com/question/{122 + rank}/answer/456",
                "background": "完整背景", "punch": "锐评",
            } for rank in range(1, 6)],
        }
        app.atomic_write_json(app.cache_path(), brief)
        app._ENRICH = mock.Mock()
        app._ENRICH.run_offline.return_value = {
            "enabled": True, "stop_reason": "nothing_to_do", "rounds": [],
            "attempted": 0, "succeeded": 0, "fields_added": 0, "written_back": False,
        }
        topic = {
            "schema_version": "deep_read.v1", "topic_key": "topic-1",
            "topic": {"topic_key": "topic-1", "title": "真实热点", "question_ids": ["123"]},
            "question_ids": ["123"], "occurrences": [], "viewpoints": [],
            "events": [{"event_key": "event-1", "title": "真实事件", "sources": []}],
            "provenance": {"final_review": {
                "decision": "pass", "issues": [], "reviewed_at": "2026-12-06T00:00:00Z",
            }},
        }
        timeline = {
            "schema_version": "deep_read_timeline.v1", "generated_at": "", "topic_count": 1,
            "topics": [topic],
        }
        events = []

        def reviewed_run(api):
            self.assertIs(api, app)
            events.append("deep_read")
            (app.DATA_DIR / "deep_read").mkdir(parents=True)
            (app.DATA_DIR / "deep_read" / "timeline.json").write_text(
                json.dumps(timeline, ensure_ascii=False), encoding="utf-8")
            return {"enabled": False, "published": 0}

        original_candidate = app._record_run_candidate
        original_archive = app._build_job_archive

        def record_candidate(run_id, outcome, mode):
            self.assertIn("deep_read", events, "最终候选必须排在深读之后")
            events.append("candidate")
            self.assertEqual(outcome.candidate["items"][0].get("topic_key"), "topic-1")
            return original_candidate(run_id, outcome, mode)

        def build_archive(candidate):
            self.assertIn("candidate", events, "归档必须排在最终候选之后")
            events.append("archive")
            self.assertEqual(candidate["items"][0].get("topic_key"), "topic-1")
            return original_archive(candidate)

        with mock.patch("backend.deep_read_pipeline.run_safely", side_effect=reviewed_run), \
                mock.patch.object(app, "_record_run_candidate", side_effect=record_candidate), \
                mock.patch.object(app, "_build_job_archive", side_effect=build_archive), \
                mock.patch.object(app, "_fetch_remote_data", side_effect=AssertionError("离线关联不得读取旧云端索引")), \
                mock.patch("jobs.weekly_digest.build_weekly_digest", return_value={"dates": []}):
            app._scheduled_digest_job(enrich_only=True, trigger_source="scheduled")

        self.assertEqual(events, ["deep_read", "candidate", "archive"])
        self.assertEqual(app._JOB_STATE["brief"]["items"][0]["topic_key"], "topic-1")
        self.assertEqual(memory.candidates[-1]["payload"]["items"][0]["topic_key"], "topic-1")
        archived = json.loads((app.DATA_DIR / "archive" / f"{app.today_str()}.json").read_text(encoding="utf-8"))
        self.assertEqual(archived["items"][0]["topic_key"], "topic-1")


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)
