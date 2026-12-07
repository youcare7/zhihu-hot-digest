# -*- coding: utf-8 -*-
"""验收脚本的冷启动契约：有界等待恢复，兜底不得误判为内容全绿。

运行：python tests/test_verification_scripts.py（在仓库根目录下）
"""
import json
import pathlib
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]


def make_items(count):
    return [{
        "rank": i,
        "title": f"热点{i}",
        "question_url": f"https://www.zhihu.com/question/{i}",
        "type": "verify",
        "claim_type": "",
        "background": "有效背景",
        "focus": "聚焦问题",
        "consensus": "已确认部分",
        "sides": [],
        "gap": "可核验材料",
        "deep_article": {
            "sections": [{"heading": "事实进展", "body": "来自原始材料的深读章节。"}],
        },
        "reading": [{
            "title": "真实候选",
            "url": f"https://www.zhihu.com/question/{i}/answer/1",
            "reason": "提供一手材料",
        }],
    } for i in range(1, count + 1)]


HEALTHY = {
    "date": "2026-11-18",
    "source": "cache",
    "generated_at": "2026-11-18 20:19",
    "notice": "",
    "digest": {
        "total": 10,
        "dispute": 0,
        "consensus": 0,
        "verify": 10,
        "claim_counts": {"fact": 0, "inference": 0, "impression": 0, "value": 0},
        "headline": "本次 10 条热榜的检索样本中，模型判为真分歧 0 条、已形成共识 0 条、待验证 10 条。",
        "insights": ["10 条待验证：需要结合原始材料继续核验。"],
    },
    "items": make_items(10),
}
TIMELINE = {
    "schema_version": "deep_read_timeline.v1",
    "topic_count": 1,
    "topics": [{
        "schema_version": "deep_read.v1",
        "topic_key": "topic-1",
        "topic": {"topic_key": "topic-1"},
        "index_only": True,
        "provenance": {
            "final_review": {
                "decision": "pass",
                "issues": [],
                "reviewed_at": "2026-11-18T12:19:00+00:00",
            },
            "search_ingests": [{"acceptance_only": False}],
        },
    }],
}
FALLBACK = dict(HEALTHY, source="fallback", items=make_items(4), refreshing=True, retry_after=0)
SIMULATED_ITEMS = make_items(10)
for item in SIMULATED_ITEMS:
    item["question_url"] = f"https://www.zhihu.com/question/mock-{item['rank']}"
    item["reading"][0]["url"] = f"https://www.zhihu.com/question/mock-{item['rank']}/answer/mock-100"
SIMULATED = dict(
    HEALTHY,
    source="cache",
    generated_at="2026-11-18 20:49（模拟）",
    notice="【模拟数据】当前为 mock 模式：全部内容来自本地示例，并非知乎 API 真实返回，链接不可点击。",
    items=SIMULATED_ITEMS,
)


class TestVerificationScripts(unittest.TestCase):
    def test_smoke_check_and_verify_live_contracts(self):
        state = {"mode": "recover", "data_hits": 0}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status = 200
                if self.path.startswith("/data.js"):
                    state["data_hits"] += 1
                    if state["mode"] == "fallback":
                        data = FALLBACK
                    elif state["mode"] == "simulated":
                        data = SIMULATED
                    elif state["mode"] == "deep_missing":
                        data = dict(HEALTHY, items=make_items(10))
                        for item in data["items"]:
                            item["deep_article"]["sections"] = []
                    elif state["mode"] == "recover" and state["data_hits"] == 1:
                        data = FALLBACK
                    else:
                        data = HEALTHY
                    raw = ("window.BRIEF_DATA = " + json.dumps(data, ensure_ascii=False) + ";").encode("utf-8")
                    content_type = "application/javascript; charset=utf-8"
                elif self.path.startswith("/deep-read/timeline.json"):
                    timeline = dict(TIMELINE, topic_count=0, topics=[]) if state["mode"] == "timeline_empty" else TIMELINE
                    raw = json.dumps(timeline, ensure_ascii=False).encode("utf-8")
                    content_type = "application/json; charset=utf-8"
                    if state["mode"] == "timeline_error":
                        status = 503
                else:
                    html = ('<html><body><div id="brief"></div><div id="headline"></div>'
                            '<div id="stage"></div><div id="stage-status"></div>unslop TYPE_LABEL'
                            '<script>function v2Timeline(story, highlights, original) {}'
                            'function renderDeepArticle(story) {} fold.open = true; creator.open = true;</script>'
                            '<div class="deep-article-fold"></div>'
                            '<script src="data.js"></script></body></html>')
                    if state["mode"] == "standalone_timeline_entry":
                        html = html.replace('<script src="data.js">',
                                            '<a href="#timeline">时间轴</a><section id="timeline"></section>'
                                            '<script src="data.js">')
                    elif state["mode"] == "standalone_timeline_loader":
                        html = html.replace('function v2Timeline(story, highlights, original) {}',
                                            'function v2TimelinePage() {}')
                    raw = html.encode("utf-8")
                    content_type = "text/html; charset=utf-8"
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                return

        def run_script(name, *args):
            return subprocess.run(
                [sys.executable, str(ROOT / "scripts" / name), *args],
                cwd=ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            result = run_script(
                "smoke_check.py", "--url", base, "--timeout", "1",
                "--wait", "3", "--poll-interval", "0.05",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("结果：PASS", result.stdout)
            self.assertGreaterEqual(state["data_hits"], 2)

            state["mode"] = "healthy"
            result = run_script("verify_live.py", base)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("合计 19/19 项通过", result.stdout)

            state["mode"] = "fallback"
            state["data_hits"] = 0
            started = time.monotonic()
            result = run_script("verify_live.py", base)
            elapsed = time.monotonic() - started
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("内容未就绪", result.stdout)
            self.assertLess(elapsed, 5)

            state["mode"] = "simulated"
            state["data_hits"] = 0
            result = run_script("smoke_check.py", "--url", base, "--timeout", "1")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("模拟数据", result.stdout)

            state["data_hits"] = 0
            result = run_script("verify_live.py", base)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("模拟数据", result.stdout)

            for mode, marker in (
                ("deep_missing", "每条热点均有完整深读章节"),
                ("timeline_empty", "时间轴含可展示的终审主题"),
                ("standalone_timeline_entry", "独立时间轴页面与导航入口已移除"),
                ("standalone_timeline_loader", "深读内时间轴保留且独立加载器已移除"),
            ):
                state["mode"] = mode
                result = run_script("verify_live.py", base)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("[FAIL] " + marker, result.stdout)

            state["mode"] = "timeline_error"
            result = run_script("verify_live.py", base)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("时间轴请求失败", result.stdout)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_markdown_local_links_exist(self):
        """公开文档不得链接已经移出仓库的历史资料。"""
        import re
        from urllib.parse import unquote

        pattern = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
        broken = []
        for doc in ROOT.rglob("*.md"):
            for line_number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
                for match in pattern.finditer(line):
                    target = match.group(1).strip()
                    if target.startswith("<") and ">" in target:
                        target = target[1:target.index(">")]
                    else:
                        target = target.split()[0]
                    if not target or target.startswith(("#", "http://", "https://", "mailto:")):
                        continue
                    target = unquote(target.split("#", 1)[0])
                    resolved = (doc.parent / target).resolve()
                    try:
                        resolved.relative_to(ROOT)
                    except ValueError:
                        exists = False
                    else:
                        exists = resolved.exists()
                    if not exists:
                        broken.append(f"{doc.relative_to(ROOT)}:{line_number} -> {target}")
        self.assertEqual([], broken, "失效的 Markdown 本地链接：\n" + "\n".join(broken))


if __name__ == "__main__":
    unittest.main()
