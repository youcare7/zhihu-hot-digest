import io
import json
import unittest
import pathlib
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from backend.kimi_audit import (
    KimiAuditClient, KimiAuditError, extract_json_object, validate_analysis,
)


CONTEXT = {
    "topic": {"topic_key": "topic-a", "title": "合成主题"},
    "events": [{
        "event_key": "event-a", "title": "合成事件", "occurred_on": None,
        "sources": [{"raw_item_id": 11, "content_text": "材料明确写着 2026 年 1 月 2 日。"}],
    }],
}


def output():
    return {
        "summary": "总结", "main_claim": "主论点", "secondary_claim": "副论点",
        "events": [{"event_key": "event-a", "title": "", "summary": "事件摘要",
                    "occurred_on": "2026-01-02"}],
        "viewpoints": [{"label": "甲派", "claim": "主张", "stance": "a",
                        "source_item_ids": [11], "excerpt": "材料"}],
        "discussion": {"prompt": "你怎么看", "url": ""},
    }


class KimiAuditTests(unittest.TestCase):
    def test_mocked_chat_completion_and_provenance(self):
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["body"] = json.loads(request.data.decode("utf-8"))
            payload = {
                "choices": [{"message": {"content": json.dumps(output(), ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30,
                          "internal": "not-copied"},
            }
            return io.BytesIO(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

        analysis, provenance = KimiAuditClient("test-key", opener=opener).audit(CONTEXT)
        self.assertEqual(analysis["summary"], "总结")
        self.assertEqual(seen["url"], "https://api.moonshot.cn/v1/chat/completions")
        self.assertEqual(seen["body"]["stream"], False)
        self.assertEqual(seen["body"]["thinking"], {"type": "disabled"})
        self.assertIn("source_item_ids", seen["body"]["messages"][0]["content"])
        self.assertEqual(provenance["provider"], "moonshot-ai")
        self.assertEqual(provenance["usage"], {
            "prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30,
        })
        self.assertEqual(len(provenance["input_sha256"]), 64)
        self.assertNotIn("test-key", json.dumps(provenance))

    def test_code_fence_json_is_accepted(self):
        self.assertEqual(extract_json_object('```json\n{"ok":true}\n```'), {"ok": True})

    def test_missing_key_does_not_call_network(self):
        calls = []
        client = KimiAuditClient("", opener=lambda *a, **k: calls.append(a))
        with self.assertRaisesRegex(KimiAuditError, "MOONSHOT_API_KEY"):
            client.audit(CONTEXT)
        self.assertEqual(calls, [])

    def test_fabricated_event_source_and_time_are_rejected(self):
        bad_event = output()
        bad_event["events"][0]["event_key"] = "invented"
        with self.assertRaisesRegex(KimiAuditError, "event_key"):
            validate_analysis(bad_event, CONTEXT)
        bad_source = output()
        bad_source["viewpoints"][0]["source_item_ids"] = [999]
        with self.assertRaisesRegex(KimiAuditError, "source ID"):
            validate_analysis(bad_source, CONTEXT)
        bad_time = output()
        bad_time["events"][0]["occurred_on"] = "not-a-date"
        with self.assertRaisesRegex(KimiAuditError, "occurrence time"):
            validate_analysis(bad_time, CONTEXT)

    def test_viewpoint_without_evidence_is_rejected(self):
        value = output()
        value["viewpoints"][0]["source_item_ids"] = []
        with self.assertRaisesRegex(KimiAuditError, "supporting source"):
            validate_analysis(value, CONTEXT)

    def test_audit_and_store_writes_only_after_validation(self):
        class Archive:
            calls = []
            def apply_ai_analysis(self, key, analysis, *, provenance):
                self.calls.append((key, analysis, provenance))

        archive = Archive()
        client = KimiAuditClient("key")
        client.audit = lambda context: (output(), {"provider": "mock"})
        returned = client.audit_and_store(archive, "topic-a", CONTEXT)
        self.assertEqual(returned["summary"], "总结")
        self.assertEqual(len(archive.calls), 1)

    def test_invalid_assistant_shapes_fail_closed(self):
        for content in ("not json", "[]", "null"):
            with self.subTest(content=content):
                with self.assertRaises(KimiAuditError):
                    extract_json_object(content)


if __name__ == "__main__":
    unittest.main(verbosity=2)
