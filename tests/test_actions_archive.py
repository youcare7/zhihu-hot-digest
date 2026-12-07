# -*- coding: utf-8 -*-
"""P0：Actions 只拉取线上当日简报归档，绝不自行生成或消耗上游配额。"""
import io
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import app  # noqa: E402
import daily_archive  # noqa: E402
from tests._app_state import AppStateTestCase  # noqa: E402

DATE = "2026-12-05"
BASE = "https://zhihu-hot-digest-348140-5-1533039364.sh.run.tcloudbase.com"


def healthy_brief(**changes):
    brief = {
        "date": DATE,
        "source": "cache",
        "items": [{
            "rank": rank,
            "title": f"热点 {rank}",
            "question_url": f"https://www.zhihu.com/question/{rank}",
            "type": "verify",
            "background": "完整背景",
            "focus": "焦点",
            "gap": "证据缺口",
            "reading": [],
        } for rank in range(1, 6)],
    }
    brief.update(changes)
    return brief


def data_js(brief):
    return ("window.BRIEF_DATA = " + json.dumps(brief, ensure_ascii=False) + ";").encode("utf-8")


class TestActionsArchive(AppStateTestCase):
    def setUp(self):
        super().setUp()
        app.DATA_DIR = self.tmp_path

    def test_remote_archive_needs_no_secret_and_never_generates(self):
        with mock.patch.dict(os.environ, {"ZHIHU_ACCESS_SECRET": ""}, clear=False), \
                mock.patch("urllib.request.urlopen", return_value=io.BytesIO(data_js(healthy_brief()))) as opened, \
                mock.patch.object(app, "build_brief", side_effect=AssertionError("Actions 不得自行生成")):
            code = daily_archive.main(["--date", DATE, "--from-url", BASE])
        self.assertEqual(code, 0)
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, BASE + "/data.js")
        self.assertEqual(opened.call_args.kwargs["timeout"], 30)
        archived = json.loads((self.tmp_path / "archive" / f"{DATE}.json").read_text(encoding="utf-8"))
        self.assertEqual(archived["date"], DATE)
        self.assertEqual(archived["source"], "cache")
        self.assertEqual(len(archived["items"]), 5)
        self.assertEqual(archived["items"][0]["question_url"], "https://www.zhihu.com/question/1")

    def test_invalid_remote_brief_preserves_existing_archive(self):
        archive = self.tmp_path / "archive" / f"{DATE}.json"
        archive.parent.mkdir()
        before = json.dumps({"date": DATE, "items": [{"title": "既有健康归档"}]}, ensure_ascii=False)
        archive.write_text(before, encoding="utf-8")
        cases = [
            healthy_brief(source="fallback"),
            healthy_brief(source="demo"),
            healthy_brief(date="2026-12-04"),
            healthy_brief(items=healthy_brief()["items"][:4]),
        ]
        for brief in cases:
            with self.subTest(source=brief["source"], date=brief["date"], items=len(brief["items"])), \
                    mock.patch("urllib.request.urlopen", return_value=io.BytesIO(data_js(brief))), \
                    mock.patch.object(app, "build_brief", side_effect=AssertionError("失败时不得回退生成")):
                self.assertEqual(daily_archive.main(["--date", DATE, "--from-url", BASE]), 1)
            self.assertEqual(archive.read_text(encoding="utf-8"), before)

    def test_remote_rejects_non_https_and_malformed_javascript(self):
        with mock.patch("urllib.request.urlopen") as opened:
            with self.assertRaises(ValueError):
                daily_archive.fetch_remote_brief("file:///etc/passwd", DATE)
        opened.assert_not_called()
        with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(b"not javascript")):
            with self.assertRaises(ValueError):
                daily_archive.fetch_remote_brief(BASE, DATE)

    def test_shared_json_archive_needs_no_secret_and_never_generates(self):
        json_url = f"{BASE}/digest/brief_{DATE}.json"
        with mock.patch.dict(os.environ, {"ZHIHU_ACCESS_SECRET": ""}, clear=False), \
                mock.patch("urllib.request.urlopen", return_value=io.BytesIO(
                    json.dumps(healthy_brief(), ensure_ascii=False).encode("utf-8"))) as opened, \
                mock.patch.object(app, "build_brief", side_effect=AssertionError("Actions 不得自行生成")):
            code = daily_archive.main(["--date", DATE, "--from-json-url", json_url])
        self.assertEqual(code, 0)
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, json_url)
        archived = json.loads((self.tmp_path / "archive" / f"{DATE}.json").read_text(encoding="utf-8"))
        self.assertEqual(archived["date"], DATE)
        self.assertEqual(archived["source"], "cache")

    def test_invalid_shared_json_preserves_existing_archive(self):
        archive = self.tmp_path / "archive" / f"{DATE}.json"
        archive.parent.mkdir()
        before = json.dumps({"date": DATE, "items": [{"title": "既有健康归档"}]}, ensure_ascii=False)
        archive.write_text(before, encoding="utf-8")
        offsite_question = healthy_brief()
        offsite_question["items"][0]["question_url"] = "https://example.com/offsite"
        offsite_reading = healthy_brief()
        offsite_reading["items"][0]["reading"] = [{
            "title": "站外材料", "url": "https://example.com/evidence",
        }]
        cases = [
            healthy_brief(source="fallback"),
            healthy_brief(date="2026-12-04"),
            healthy_brief(items=healthy_brief()["items"][:4]),
            healthy_brief(provenance="curated"),
            offsite_question,
            offsite_reading,
        ]
        json_url = f"{BASE}/digest/brief_{DATE}.json"
        for brief in cases:
            with self.subTest(source=brief.get("source"), date=brief.get("date")), \
                    mock.patch("urllib.request.urlopen", return_value=io.BytesIO(
                        json.dumps(brief, ensure_ascii=False).encode("utf-8"))), \
                    mock.patch.object(app, "build_brief", side_effect=AssertionError("失败时不得回退生成")):
                self.assertEqual(daily_archive.main(["--date", DATE, "--from-json-url", json_url]), 1)
            self.assertEqual(archive.read_text(encoding="utf-8"), before)

    def test_workflow_reads_shared_json_without_generation_secrets(self):
        workflow = (ROOT / ".github" / "workflows" / "daily_archive.yml").read_text(encoding="utf-8")
        self.assertIn("python scripts/daily_archive.py --date \"${TODAY}\"", workflow)
        self.assertIn('--from-json-url "${DIGEST_REMOTE_BASE_URL}/digest/brief_${TODAY}.json"', workflow)
        self.assertIn("DIGEST_REMOTE_BASE_URL", workflow)
        for cron in ("- cron: '37 1 * * *'", "- cron: '23 14 * * *'"):
            self.assertIn(cron, workflow)
        self.assertIn("REQUESTED_DATE: ${{ inputs.date }}", workflow)
        self.assertIn("grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'", workflow)
        self.assertIn('[ "$(date -d "${REQUESTED_DATE}" +%F 2>/dev/null)" != "${REQUESTED_DATE}" ]', workflow)
        self.assertIn('echo "ARCHIVE_DATE=${TODAY}" >> "$GITHUB_ENV"', workflow)
        self.assertIn('git commit -m "chore(archive): daily hot digest archive ${ARCHIVE_DATE}"', workflow)
        self.assertIn("group: daily-hot-topic-archive", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("timeout-minutes: 15", workflow)
        for forbidden in ("secrets.", "QUOTA_WEB_SEARCH_DAILY", "INCREMENTAL_REFRESH", "GEN_BUDGET_SECONDS"):
            self.assertNotIn(forbidden, workflow)


if __name__ == "__main__":
    unittest.main()
