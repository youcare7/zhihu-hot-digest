"""Kimi (Moonshot AI) chat-completions adapter for evidence-bound deep-read audits."""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from .run_state import canonical_bytes
from .topic_archive import parse_source_time

DEFAULT_KIMI_BASE_URL = "https://api.moonshot.cn/v1"
DEFAULT_KIMI_MODEL = "kimi-k3.1-pro"
PROMPT_VERSION = "deep_read_audit.v1"

SYSTEM_PROMPT = """你是中文热点资料审计器。只能依据输入 JSON 中已有的事件键、来源 ID 和原文工作。
不得编造事实、日期、URL、来源 ID 或观点。知乎来源的 EditTime/source_updated_at 是编辑时间，
不能当作事件发生时间；只有原文明确给出事件时间时才填写 occurred_at 或 occurred_on。
无法确定的字段使用空字符串、空数组或省略时间。每个观点必须至少引用一个输入中存在的
source_item_ids。只输出一个 JSON 对象，不要 Markdown，不要解释。
输出结构：
{"summary":"","main_claim":"","secondary_claim":"",
 "events":[{"event_key":"输入中已有键","title":"","summary":"",
            "occurred_on":"YYYY-MM-DD 或省略","occurred_at":"ISO 时间或省略"}],
 "viewpoints":[{"label":"","claim":"","stance":"main|secondary|a|b|other",
                "source_item_ids":[整数],"excerpt":""}],
 "discussion":{"prompt":"","url":""}}
"""


class KimiAuditError(RuntimeError):
    pass


def extract_json_object(content: str) -> dict:
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        value = None
        for index, char in enumerate(text):
            if char != "{":
                continue
            try:
                candidate, _ = decoder.raw_decode(text[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict):
                value = candidate
                break
    if not isinstance(value, dict):
        raise KimiAuditError("Kimi response does not contain a JSON object")
    return value


def validate_analysis(analysis: dict, context: dict) -> dict:
    """Reject fabricated relational references before anything reaches SQL."""
    if not isinstance(analysis, dict):
        raise KimiAuditError("audit output must be an object")
    known_events = {
        str(event.get("event_key")) for event in context.get("events", [])
        if isinstance(event, dict)
    }
    known_sources = {
        int(source["raw_item_id"])
        for event in context.get("events", []) if isinstance(event, dict)
        for source in event.get("sources", [])
        if isinstance(source, dict) and isinstance(source.get("raw_item_id"), int)
    }
    events = analysis.get("events") or []
    viewpoints = analysis.get("viewpoints") or []
    if not isinstance(events, list) or not isinstance(viewpoints, list):
        raise KimiAuditError("audit events/viewpoints must be arrays")
    for event in events:
        if not isinstance(event, dict) or str(event.get("event_key")) not in known_events:
            raise KimiAuditError("audit returned an unknown event_key")
        if "occurred_at" in event or "occurred_on" in event:
            parsed = parse_source_time(event.get("occurred_at") or event.get("occurred_on"))
            if parsed["precision"] == "unknown":
                raise KimiAuditError("audit returned an invalid occurrence time")
    for viewpoint in viewpoints:
        if not isinstance(viewpoint, dict):
            raise KimiAuditError("viewpoint must be an object")
        ids = viewpoint.get("source_item_ids")
        if not isinstance(ids, list) or not ids:
            raise KimiAuditError("every AI viewpoint requires supporting source IDs")
        if any(isinstance(value, bool) or not isinstance(value, int) for value in ids):
            raise KimiAuditError("source_item_ids must be integers")
        if not set(ids).issubset(known_sources):
            raise KimiAuditError("audit returned a fabricated or cross-topic source ID")
    return analysis


REVIEW_PROMPT_VERSION = "deep_read_final_review.v1"
REVIEW_SYSTEM_PROMPT = """你是独立的中文内容终审员，不是作者，也不能修改候选 JSON。
逐项检查：总结和主/副论点是否有来源支持；事件时间是否有原文依据且没有混用编辑时间；
观点是否真有对应来源；不同观点是否被误写为共识；是否出现无证据的数量、人物、机构或结论；
来源 URL 是否仅为 HTTP/HTTPS；未知字段是否被编造。不要要求凑够事件数或观点数。
只输出一个 JSON 对象：{"decision":"pass|revise|reject",
"issues":[{"field":"JSON 字段路径","reason":"具体阻断原因","source_item_ids":[可选整数]}]}。
只有不存在任何阻断问题时才能 pass，且 pass 时 issues 必须为空；revise/reject 时至少列一个问题。
"""


TOPIC_LINK_PROMPT_VERSION = "topic_link_review.v1"
TOPIC_LINK_SYSTEM_PROMPT = """你是知乎搜索证据的跨问题归并审核员。判断 source 与 candidate_topic 是否确实讨论同一具体事件或问题。
向量相似只是候选，不是事实。只有原文证据明确指向同一事件、主体与核心问题，才能 accept；
仅同领域、同人物、同标题措辞或观点相似都必须 reject。不得依据 URL 之外想象的信息。
只输出一个 JSON 对象：{"decision":"accept|reject","reason":"不超过 300 字的具体证据理由"}。
"""


def validate_topic_link_decision(review: dict) -> dict:
    if not isinstance(review, dict) or review.get("decision") not in ("accept", "reject"):
        raise KimiAuditError("topic-link review must explicitly accept or reject")
    reason = review.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 300:
        raise KimiAuditError("topic-link review requires a bounded reason")
    return {"decision": review["decision"], "reason": reason.strip()}


def validate_review(review: dict, candidate: dict) -> dict:
    if not isinstance(review, dict) or review.get("decision") not in ("pass", "revise", "reject"):
        raise KimiAuditError("final review decision must be pass, revise, or reject")
    issues = review.get("issues")
    if not isinstance(issues, list):
        raise KimiAuditError("final review issues must be an array")
    known_sources = {
        int(source["raw_item_id"])
        for event in candidate.get("events", []) if isinstance(event, dict)
        for source in event.get("sources", []) if isinstance(source, dict)
        and isinstance(source.get("raw_item_id"), int)
    }
    for issue in issues:
        if not isinstance(issue, dict) or not str(issue.get("field") or "").strip() or not str(issue.get("reason") or "").strip():
            raise KimiAuditError("each final review issue requires a field and reason")
        ids = issue.get("source_item_ids", [])
        if not isinstance(ids, list) or any(isinstance(value, bool) or not isinstance(value, int) for value in ids):
            raise KimiAuditError("final review source_item_ids must be integers")
        if not set(ids).issubset(known_sources):
            raise KimiAuditError("final review returned an unknown source ID")
    if review["decision"] == "pass" and issues:
        raise KimiAuditError("a passing final review cannot contain blocking issues")
    if review["decision"] != "pass" and not issues:
        raise KimiAuditError("a rejected final review must explain its blocking issues")
    return review


class KimiAuditClient:
    def __init__(self, api_key: str | None = None, *,
                 base_url: str | None = None,
                 model: str | None = None, timeout: float | None = None,
                 opener: Callable | None = None,
                 quota=None, max_attempts: int | None = None) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("MOONSHOT_API_KEY", "")
        self.base_url = (base_url or os.environ.get("MOONSHOT_BASE_URL", DEFAULT_KIMI_BASE_URL)).rstrip("/")
        self.model = model or os.environ.get("MOONSHOT_MODEL", DEFAULT_KIMI_MODEL)
        if timeout is None:
            try:
                timeout = float(os.environ.get("MOONSHOT_TIMEOUT", "180"))
            except (TypeError, ValueError):
                timeout = 180.0
        self.timeout = float(timeout)
        if max_attempts is None:
            try:
                max_attempts = int(os.environ.get("MOONSHOT_MAX_ATTEMPTS", "2"))
            except (TypeError, ValueError):
                max_attempts = 2
        self.max_attempts = max(1, min(5, int(max_attempts)))
        self.disable_thinking = str(os.environ.get(
            "MOONSHOT_DISABLE_THINKING", "1")).strip().lower() in ("1", "true", "yes", "on")
        self.quota = quota
        self._opener = opener or urllib.request.urlopen

    @staticmethod
    def _transient(exc: Exception) -> bool:
        """可重试的瞬时故障：HTTP 429/5xx、网络层 URLError、读超时。"""
        if isinstance(exc, urllib.error.HTTPError):
            return exc.code == 429 or exc.code >= 500
        if isinstance(exc, urllib.error.URLError):
            return True
        if isinstance(exc, TimeoutError):
            return True
        return False

    def _request(self, system_prompt: str, context: dict, label: str) -> dict:
        if not self.api_key.strip():
            raise KimiAuditError("MOONSHOT_API_KEY is not configured")
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
            "stream": False,
        }
        # 结构化抽取和终审不需要展示思考链；与深度文章共用同一提速参数。
        if self.disable_thinking:
            body["thinking"] = {"type": "disabled"}
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key.strip()}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        last_error: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            # 配额守卫：每次 HTTP 尝试前计数；日限额耗尽则 fail-closed，
            # 防止补跑/重试连带超支（计数故障保持 fail-open，与全仓一致）。
            if self.quota is not None and not self.quota.attempt():
                raise KimiAuditError(
                    f"Kimi {label} request blocked: daily quota exhausted")
            try:
                with self._opener(request, timeout=self.timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except Exception as exc:
                last_error = exc
                if not self._transient(exc) or attempt >= self.max_attempts:
                    break
                time.sleep(min(30.0, 5.0 * attempt))
        raise KimiAuditError(
            f"Kimi {label} request failed: {type(last_error).__name__}: {last_error}"
        ) from last_error

    @staticmethod
    def _content(payload: dict) -> str:
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise KimiAuditError("Kimi response has no assistant message") from exc
        if not isinstance(content, str):
            raise KimiAuditError("Kimi assistant content is not text")
        return content

    def _provenance(self, payload: dict, input_hash: str, prompt_version: str) -> dict:
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        return {
            "provider": "moonshot-ai",
            "model": self.model,
            "prompt_version": prompt_version,
            "input_sha256": input_hash,
            "usage": {
                key: value for key, value in usage.items()
                if key in ("prompt_tokens", "completion_tokens", "total_tokens")
                and isinstance(value, int) and not isinstance(value, bool)
            },
        }

    def audit(self, context: dict) -> tuple[dict, dict]:
        input_hash = hashlib.sha256(canonical_bytes(context)).hexdigest()
        payload = self._request(SYSTEM_PROMPT, context, "audit")
        analysis = validate_analysis(extract_json_object(self._content(payload)), context)
        return analysis, self._provenance(payload, input_hash, PROMPT_VERSION)

    def audit_and_store(self, archive: Any, topic_key: str, context: dict) -> dict:
        analysis, provenance = self.audit(context)
        archive.apply_ai_analysis(topic_key, analysis, provenance=provenance)
        return analysis

    def persist_analysis(self, archive: Any, topic_key: str,
                         analysis: dict, provenance: dict) -> None:
        """终审通过后才允许写主表：深读流水线的"先审后写"写端。"""
        archive.apply_ai_analysis(topic_key, analysis, provenance=provenance)

    def review(self, candidate: dict) -> tuple[dict, dict]:
        """Review the exact final candidate; never edit it or auto-publish here."""
        input_hash = hashlib.sha256(canonical_bytes(candidate)).hexdigest()
        payload = self._request(REVIEW_SYSTEM_PROMPT, candidate, "final review")
        review = validate_review(extract_json_object(self._content(payload)), candidate)
        return review, self._provenance(payload, input_hash, REVIEW_PROMPT_VERSION)

    def review_topic_link(self, context: dict) -> tuple[dict, dict]:
        """Independently accept/reject one bounded cross-question candidate."""
        input_hash = hashlib.sha256(canonical_bytes(context)).hexdigest()
        payload = self._request(TOPIC_LINK_SYSTEM_PROMPT, context, "topic-link review")
        review = validate_topic_link_decision(extract_json_object(self._content(payload)))
        return review, self._provenance(payload, input_hash, TOPIC_LINK_PROMPT_VERSION)
