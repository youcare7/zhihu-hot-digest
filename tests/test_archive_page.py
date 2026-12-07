# -*- coding: utf-8 -*-
"""站内历史归档路由：真实快照可读，缺失或非法日期不得回落到今日数据。"""
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app  # noqa: E402
from tests._app_state import AppStateTestCase  # noqa: E402


def archive_brief(date="2026-12-01", title="归档热点"):
    return {
        "date": date,
        "source": "live",
        "archived_at": date + " 12:00",
        "items": [{
            "rank": 1,
            "title": title,
            "question_url": "https://www.zhihu.com/question/1001",
            "type": app.TYPE_VERIFY,
            "claim_type": "",
            "background": "归档背景",
            "focus": "归档焦点",
            "consensus": "已确认部分",
            "sides": [],
            "gap": "待补材料",
            "reading": [],
        }],
    }


def parse_js(text):
    return json.loads(text[len("window.BRIEF_DATA = "):].rstrip().rstrip(";"))


class TestArchivePage(AppStateTestCase):
    def setUp(self):
        super().setUp()
        app.DATA_DIR = self.tmp_path
        app.MOCK_MODE = False
        app._log = lambda msg: None
        self.archive_dir = self.tmp_path / "archive"
        self.archive_dir.mkdir()
        self.client = app.app.test_client()

    def write_archive(self, data, filename="2026-12-01.json"):
        (self.archive_dir / filename).write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_archive_reuses_readable_page_and_scoped_static_routes(self):
        self.write_archive(archive_brief())
        resp = self.client.get("/archive/2026-12-01/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('<script src="data.js?v=', html)
        self.assertIn('<script src="timeline.js?v=', html)
        resp.close()

        resp = self.client.get("/archive/2026-12-01/data.js")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store, max-age=0")
        data = parse_js(resp.get_data(as_text=True))
        self.assertEqual(data["date"], "2026-12-01")
        self.assertEqual(data["source"], "live")
        self.assertEqual(data["items"][0]["title"], "归档热点")
        self.assertNotIn("refreshing", data)

        resp = self.client.get("/archive/2026-12-01/timeline.js")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_data(as_text=True).startswith("window.TIMELINE_DATA = "))
        resp.close()
        resp = self.client.get("/archive/2026-12-01/assets/ks-idle.webp")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers.get("Content-Type", "").startswith("image/webp"))
        resp.close()

    def test_external_font_assets_have_real_bytes_and_mime(self):
        self.write_archive(archive_brief())
        for filename in ("inter.woff2", "brief-han-sans-sc.woff2"):
            expected = app.DEMO_DIR / "assets" / "fonts" / filename
            self.assertTrue(expected.is_file())
            for prefix in ("", "/archive/2026-12-01"):
                with self.subTest(filename=filename, prefix=prefix):
                    with self.client.get(f"{prefix}/assets/fonts/{filename}") as resp:
                        self.assertEqual(resp.status_code, 200)
                        self.assertEqual(resp.mimetype, "font/woff2")
                        self.assertEqual(resp.data, expected.read_bytes())

    def test_missing_invalid_and_mismatched_archives_return_404_without_fallback(self):
        app.get_brief = lambda: self.fail("归档路由不得调用今日简报或兜底数据")
        paths = [
            "/archive/2026-12-03/",
            "/archive/2026-12-03/data.js",
            "/archive/not-a-date/",
            "/archive/2026-13-01/data.js",
            "/archive/2026-02-30/data.js",
        ]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

        self.write_archive(archive_brief(date="2026-11-30"))
        self.assertEqual(self.client.get("/archive/2026-12-01/data.js").status_code, 404)
        (self.archive_dir / "2026-12-02.json").write_text("not json", encoding="utf-8")
        self.assertEqual(self.client.get("/archive/2026-12-02/data.js").status_code, 404)

    def test_archive_javascript_is_safely_escaped(self):
        title = "</script><script>alert(1)</script>\u2028"
        self.write_archive(archive_brief(title=title))
        resp = self.client.get("/archive/2026-12-01/data.js")
        text = resp.get_data(as_text=True)
        self.assertNotIn("</script><script>", text)
        self.assertIn(r"\u003c/script\u003e", text)
        self.assertIn(r"\u2028", text)
        self.assertEqual(parse_js(text)["items"][0]["title"], title)

    def test_archive_without_slash_redirects_to_readable_page(self):
        self.write_archive(archive_brief())
        resp = self.client.get("/archive/2026-12-01")
        self.assertIn(resp.status_code, (301, 302, 308))
        self.assertTrue(resp.headers["Location"].endswith("/archive/2026-12-01/"))


if __name__ == "__main__":
    unittest.main()
