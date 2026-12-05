"""测试替身：实现 app.py 的最小契约，让胶水层能在离线环境端到端跑通。

刻意不 import 真实 app.py —— 它会启动 Flask、读密钥、可能触网。
本替身逐项复刻接入所需的行为，尤其是：
  * ``_chat_with_retry`` 内部调用 ``_QUOTA.attempt("zhida")``（真实计数点）；
  * ``load_today_cache`` 的 (path, day, mtime) 内存缓存；
  * ``atomic_write_json`` / ``_STATE_LOCK`` / ``_BRIEF_CACHE_*``。

真实缓存快照见 ``backend/fixtures/brief-2026-12-04.json``（取自线上 /data.js）。
"""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Callable

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "brief-2026-12-04.json"
UPSTREAM_SNAPSHOT = Path(__file__).resolve().parent.parent / "upstream" / "live-data.out"


def load_live_cache() -> dict[str, Any]:
    """优先读自包含 fixture，回退到本工作区抓取的线上产物。"""
    if FIXTURE.exists():
        return json.loads(FIXTURE.read_text(encoding="utf-8"))
    raw = UPSTREAM_SNAPSHOT.read_text(encoding="utf-8")
    payload = raw.split("window.BRIEF_DATA", 1)[1].lstrip(" =").rstrip().rstrip(";")
    return json.loads(payload)


def app_field_coverage(data: dict[str, Any]) -> int:
    """逐字复刻 app.py::_field_coverage / _COVERAGE_WEIGHTS，用于口径比对。"""
    weights = (("punch", 2), ("vote", 1), ("quotes", 1), ("lou", 1),
               ("crosscheck", 2), ("cross_platform", 1), ("kanshan", 1))
    score = 0
    for it in (data or {}).get("items", []) or []:
        if not isinstance(it, dict):
            continue
        for field, weight in weights:
            if it.get(field):
                score += weight
    return score


def default_chat_fn(prompt: str) -> str:
    """模拟直答：按 prompt 里的 rank 产出完整富化字段（坏 JSON / 异常由测试覆盖）。"""
    try:
        meta = json.loads(prompt)
    except Exception:
        meta = {}
    rank = meta.get("rank", 0)
    return json.dumps({
        "punch": f"第 {rank} 条锐评：把争议拆成可核对的事实与表达。",
        "lou": {
            "angle": f"第 {rank} 条楼上导读：按时间线核对双方说法。",
            "tips": ["列出已知事实", "标出未经证实的推断", "指出仍缺的材料"],
            "personas": {
                "学生": "画时间线",
                "上班族": "从切身影响切入",
                "业内人士": "核对专业口径",
            },
        },
        "vote": {"A": "甲方主责", "B": "乙方主责"},
        "quotes": [
            {"side": "A", "text": "甲方观点摘要"},
            {"side": "B", "text": "乙方观点摘要"},
        ],
    }, ensure_ascii=False)


class FakeApp:
    """app.py 契约替身。``chat_fn`` 可注入以模拟成功 / 空输出 / 异常。"""

    DAY = "2026-12-04"

    def __init__(self, root: str | Path, data: dict[str, Any] | None = None,
                 chat_fn: Callable[[str], str] | None = None,
                 limits: dict[str, int] | None = None) -> None:
        self.DATA_DIR = Path(root)
        self.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.QUOTA_LIMITS = limits or {
            "hot_list": 100, "search": 2000, "zhida": 80,
            "model_alt": 500, "web_search": 0,
        }
        self.QUOTA_GUARD_DISABLED = False
        self.ZHIDA_MAIN_BUDGET = 45
        self.ZHIDA_ENRICH_BUDGET = 25
        self.ZHIDA_CROSSCHECK_BUDGET = 15
        self.ZHIHU_BASE = "https://developer.zhihu.com"
        self.ZHIDA_MODEL = "zhida-fast-1p5"
        self._STATE_LOCK = threading.RLock()
        self._BRIEF_CACHE_KEY = None
        self._BRIEF_CACHE_DATA = None
        self._QUOTA: Any = None
        self.logs: list[str] = []
        self.calls: list[dict[str, Any]] = []
        self.chat_fn = chat_fn or default_chat_fn
        self.cache_file = self.DATA_DIR / "brief_2026-12-04.json"
        self.write_count = 0
        initial = data if data is not None else load_live_cache()
        self.atomic_write_json(self.cache_file, copy.deepcopy(initial))

    # ---------------------------------------------------------- 基础设施
    def today_str(self) -> str:
        return self.DAY

    def _log(self, msg: str) -> None:
        self.logs.append(str(msg))

    def cache_path(self) -> Path:
        return self.cache_file

    def atomic_write_json(self, path: Path, data: dict[str, Any]) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        self.write_count += 1

    def load_today_cache(self) -> dict[str, Any] | None:
        path = self.cache_path()
        try:
            st = path.stat()
        except OSError:
            return None
        key = (str(path), self.today_str(), st.st_mtime_ns)
        with self._STATE_LOCK:
            if self._BRIEF_CACHE_KEY == key and self._BRIEF_CACHE_DATA is not None:
                return copy.deepcopy(self._BRIEF_CACHE_DATA)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        data["source"] = "cache"
        with self._STATE_LOCK:
            self._BRIEF_CACHE_KEY = key
            self._BRIEF_CACHE_DATA = copy.deepcopy(data)
        return data

    def get_brief(self) -> dict[str, Any] | None:
        return self.load_today_cache()

    @staticmethod
    def _is_enriched(data: dict[str, Any]) -> bool:
        return isinstance(data, dict) and data.get("provenance") == "curated"

    # ---------------------------------------------------------- 直答链路
    def zhihu_headers(self) -> dict[str, str]:
        return {"Authorization": "fake"}

    @staticmethod
    def _build_enrich_prompt(item: dict[str, Any], want_vote: bool) -> str:
        return json.dumps({
            "rank": item.get("rank"), "title": item.get("title"),
            "type": item.get("type"), "want_vote": want_vote,
        }, ensure_ascii=False)

    @staticmethod
    def extract_json(text: str) -> dict[str, Any]:
        return json.loads(text)

    @staticmethod
    def _sanitize_enrichment(raw: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        allowed = ("punch", "lou", "vote", "quotes")
        return {k: v for k, v in (raw or {}).items() if k in allowed and v}

    def _chat_with_retry(self, url: str, headers: dict, payload: dict,
                         label: str) -> str:
        # 与 app.py 完全一致：发请求前先经配额守卫计一次，False 立即放弃。
        if not self._QUOTA.attempt("zhida"):
            raise RuntimeError(f"{label} 当日配额已达上限，停止调用（配额守卫）")
        self.calls.append(payload)
        return self.chat_fn(payload["messages"][0]["content"])
