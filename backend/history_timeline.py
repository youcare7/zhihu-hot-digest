"""历史脉络时间轴（单实体纵向历史事件）· 定稿版（D1-D6）。

与 deep_article / deep_read 完全隔离的只读富化模块：
- P0 确定性检索 + 规则相关性（零模型）；P1 Kimi 终审只判"留/弃"，
  输出契约 {keep:[{index,kind}]}，kind 由规则推出、模型不得生成（AI 零自由复述）。
- D4：不设固定天数窗口；候选 question_id 与当前 item 相同→结构化阶段即丢弃
  （同一事件本身不算历史）；不同 question_id 不再叠加日期下限。
- 日期只从候选 Title + ContentText 抽真实发生年/月/日（19xx/YYYY年，月份补零），
  抽不到即丢弃（不拿 EditTime 冒充发生时间）；统一 (sort_key, display_date, precision)。
- 独立 timeline_grounding_ok：数字/年份必须命中所引候选 Title+ContentText 或标题。
- 严格 budget_seconds（默认 75s）+ 独立 state + search/history 与 kimi/history 双阶段
  配额 fail-closed；时间不够快速让步，绝不拖死 zhihu-digest-sync 的 780s 红线。
- 失败隐藏自己：空池/全拒/P1 失败/异常一律不写字段，绝不阻断主简报与深读。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

STATE_NAME = "history_timeline_state.json"
AUDIT_DIR = "history_audit"
_NUM_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?%?")
_ZHIHU_HOST_RE = re.compile(r"^https://([a-z0-9-]+\.)*zhihu\.com/", re.I)
_QID_RE = re.compile(r"/question/(\d+)")

# 真实发生时间抽取：日 → 月 → 年 精度递减；月份统一补零。
_OCCURRENCE_RES: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"), "day"),
    (re.compile(r"((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})"), "day"),
    (re.compile(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月"), "month"),
    (re.compile(r"((?:19|20)\d{2})-(\d{1,2})(?!\d)"), "month"),
    (re.compile(r"((?:19|20)\d{2})\s*年"), "year"),
    (re.compile(r"\b((?:19|20)\d{2})\b"), "year"),
)

# 查询模板 → 规则 kind（D2/P1：kind 完全由规则推出，模型不生成）
_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("历史 大涨", "up"),
    ("历史 暴跌", "down"),
    ("政策 监管", "policy"),
    ("减半 里程碑", "milestone"),
)
_KIND_FALLBACK: tuple[tuple[str, re.Pattern], ...] = (
    ("up", re.compile(r"大涨|暴涨|新高|飙升")),
    ("down", re.compile(r"暴跌|大跌|崩盘|跌破|闪崩")),
    ("policy", re.compile(r"政策|监管|禁令|获批|立法|央行")),
    ("milestone", re.compile(r"减半|ETF|里程碑|暴雷|上线|诞生")),
)

# 查询模板按场景分流：财经保留涨跌/政策/减半；科技/文娱/体育/健康用各自的历史召回词。
# kind 仍完全由规则推出（模板词优先），模型不得生成。
_TEMPLATES_BY_SCENE: dict[str, tuple[tuple[str, str], ...]] = {
    "finance": _TEMPLATES,
    "tech": (("历史 突破", "up"), ("首次 发布", "milestone"),
             ("历代 回顾", "milestone"), ("事故 调查", "down")),
    "ent": (("前作 票房", "up"), ("系列 回顾", "milestone"),
            ("上映 历史", "milestone"), ("预售 纪录", "up")),
    "sports": (("历届 夺冠", "up"), ("生涯 回顾", "milestone"),
               ("历史 纪录", "up"), ("禁赛 处罚", "policy")),
    "health": (("历史 事件", "policy"), ("监管 处罚", "policy"),
               ("召回 下架", "down"), ("获批 上市", "milestone")),
}


def templates_for(scene: str) -> tuple[tuple[str, str], ...]:
    return _TEMPLATES_BY_SCENE.get(scene, _TEMPLATES) + _RETRO_TEMPLATES


# 实体回顾族（2 词）：命中「上次爆火/历年回顾」这类同实体历史复发事件。
# 代价控制：每场景 4+2=6 查询/条，单轮过闸 5 条＝30 attempt（日帽 50 够 1.6 轮）。
_RETRO_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("上次 爆火", "up"), ("历年 回顾", "milestone"),
)


def extract_occurrence(text: str) -> tuple[str, str, str] | None:
    """返回 (sort_key, display_date, precision)；抽不到真实发生时间→None（丢弃候选）。"""
    s = str(text or "")
    for rx, precision in _OCCURRENCE_RES:
        m = rx.search(s)
        if not m:
            continue
        y = m.group(1)
        mo = m.group(2) if m.lastindex and m.lastindex >= 2 else None
        d = m.group(3) if m.lastindex and m.lastindex >= 3 else None
        if precision == "day":
            mo_i, d_i = int(mo), int(d)
            if not (1 <= mo_i <= 12 and 1 <= d_i <= 31):
                continue
            return (f"{y}-{mo_i:02d}-{d_i:02d}", f"{y}-{mo_i:02d}-{d_i:02d}", "day")
        if precision == "month":
            mo_i = int(mo)
            if not 1 <= mo_i <= 12:
                continue
            return (f"{y}-{mo_i:02d}-00", f"{y}年{mo_i}月", "month")
        return (f"{y}-00-00", f"{y}年", "year")
    return None


def rule_kind(text: str, template_kind: str = "") -> str:
    """kind 完全由规则推出：优先命中查询模板词，其次文本关键词。"""
    if template_kind:
        return template_kind
    for name, rx in _KIND_FALLBACK:
        if rx.search(str(text or "")):
            return name
    return "other"


def clip_words(text: str, limit: int) -> str:
    """词边界截断：不斩断英文/数字词 run，不残留未闭合引用括号，优先句界。"""
    s = str(text or "").strip()
    if limit <= 0:
        return ""
    if len(s) <= limit:
        return s
    cut = s[:limit]
    if cut and cut[-1].isascii() and cut[-1].isalnum():
        j = len(cut)
        while j > 0 and cut[j - 1].isascii() and cut[j - 1].isalnum():
            j -= 1
        if j > 0 and j >= limit * 0.5:
            cut = cut[:j].rstrip()
    for punct in ("。", "！", "？", "；", "，"):
        idx = cut.rfind(punct)
        if idx >= limit * 0.6:
            cut = cut[: idx + 1]
            break
    open_br = cut.rfind("[")
    if open_br >= 0 and "]" not in cut[open_br:]:
        cut = cut[:open_br]
    return cut.rstrip()


_LEAD_RE = re.compile(
    r"^(如何看待|怎么看|怎样看待|如何评价|据报道|据悉|网友|媒体|曝|突发|最新|刚刚|热搜|为什么|为啥|是否|能不能|会不会"
    r"|据[^，。？！?,]{0,12}报道|路透社|美联社|新华社|央视|记者|获悉)+")
_PRICE_TAIL_RE = re.compile(r"(美元|元/|万元|亿元|跌破|涨破|报价|跌幅|涨幅|%|％|\d+\s*万|\d+\s*亿)")
_CLAUSE_SPLIT_RE = re.compile(r"[，。？！?!,：:；;「」“”]")
# 观点/表态尾句：只保留表态主体（人名/机构），不把整句观点当实体
_OPINION_RE = re.compile(r"(不认同|认同|认为|回应|宣布|表示|指出|谈及|谈到|质疑|反对|支持|否认|透露|预测|警告|称)")
# 文娱/影视尾句：预售/票房/定档等营销尾缀不是实体
_ENT_TAIL_RE = re.compile(r"(预售|票房|点映|定档|开播|上映|首日).*$")
_POSSESSIVE_RE = re.compile(r"[的里中]")
# 时间尾句（在今年十月完成…）与危害尾句（致数百人死亡…）不是实体
_TIME_TAIL_RE = re.compile(r"(在今年|在去年|在明年|于今年|于去年|今年|去年|明年|近日|日前|上周|本月|年内).*$")
_HARM_TAIL_RE = re.compile(r"(致|导致|造成|死亡|中毒|召回|下架).*$")


def history_title_core(title: str) -> str:
    """去媒介导语 + 去观点尾句 + 去价格/文娱尾句后的实体主干。"""
    t = str(title or "").strip().lstrip(" 「“\"'《【")
    t = _LEAD_RE.sub("", t)
    m = _OPINION_RE.search(t)
    if m and m.start() >= 2:
        t = t[: m.start()]  # 只留表态主体（钟南山/张雪…），观点整句不是实体
    clauses = [c for c in _CLAUSE_SPLIT_RE.split(t) if c.strip()]
    while len(clauses) > 1 and _PRICE_TAIL_RE.search(clauses[-1]):
        clauses.pop()
    core = "，".join(clauses[:2]) if clauses else t
    core = re.sub(r"(跌破|涨破|突破|报价|报|日内|跌超|涨超)?\s*\d+(?:\.\d+)?\s*(?:美元|元|万|亿|%|％).*$", "", core)
    core = _ENT_TAIL_RE.sub("", core)
    for rx in (_TIME_TAIL_RE, _HARM_TAIL_RE):
        m = rx.search(core)
        if m and m.start() >= 2:
            core = core[: m.start()]
    m = _POSSESSIVE_RE.search(core)
    if m and m.start() >= 2:
        core = core[: m.start()]  # 「AI 剧里的人脸…」→「AI 剧」
    core = core.rstrip("》」”\"'】")
    return core[:16].strip("， ")


_SCENE_KINDS: tuple[tuple[str, re.Pattern], ...] = (
    ("finance", re.compile(r"比特币|以太坊|币|股|基金|财报|利润|营收|央行|利率|关税|ETF|减半|黄金|汇率|上市|融资|投资|建厂|开工|工厂")),
    ("tech", re.compile(r"AI|模型|芯片|量子|加密|算法|开源|手机|系统|卫星|火箭|电池|算力|互联网|软件")),
    ("ent", re.compile(r"电影|剧|预售|票房|导演|演员|综艺|专辑|演唱会|动漫|游戏|复联|流浪地球")),
    ("sports", re.compile(r"足球|篮球|世界杯|奥运|联赛|球队|球员|教练|夺冠|电竞|斯诺克|乒乓")),
    ("health", re.compile(r"制药|保健品|红曲|疫苗|药企|药品")),
)
_BRAIN_TEASER_RE = re.compile(r"如果|假设|脑洞|穿越|你会|给你|重来|选择|还是")


def scene_gate(title: str) -> tuple[bool, str]:
    """类型分流 + 一次性社会脑洞跳过。返回 (是否可做历史轴, 场景 kind)。"""
    core = history_title_core(title)
    if len(core) < 2:
        return False, ""
    kind = ""
    for name, rx in _SCENE_KINDS:
        if rx.search(title):
            kind = name
            break
    if _BRAIN_TEASER_RE.search(title) and not kind:
        return False, ""
    if not kind:
        return False, ""
    return True, kind


def question_id_of(url: str) -> str:
    m = _QID_RE.search(str(url or ""))
    return m.group(1) if m else ""


def timeline_grounding_ok(events: list, candidates: list, title: str) -> bool:
    """解耦地面校验：事件文本数字/年份必须命中所引候选 Title+ContentText 或标题。"""
    given = str(title or "")
    for ev in events:
        idx = ev.get("source_index")
        if not isinstance(idx, int) or isinstance(idx, bool) or not (1 <= idx <= len(candidates)):
            return False
        cand = candidates[idx - 1]
        ref = str(cand.get("title") or "") + str(cand.get("text") or "")
        body = re.sub(r"\[\d+\]", "", str(ev.get("text") or ""))
        for tok in set(_NUM_TOKEN_RE.findall(body)):
            if tok.rstrip("%") not in ref and tok.rstrip("%") not in given:
                return False
        disp = str(ev.get("display_date") or "")
        if disp:
            ref_occ = extract_occurrence(ref)
            same = (disp in ref) or (ref_occ is not None and (
                ref_occ[1] == disp or ref_occ[0] == ev.get("sort_key")))
            if not same:
                return False
    return True


@dataclass
class HistoryConfig:
    enabled: bool = False
    p1_enabled: bool = True
    budget: int = 5
    budget_seconds: float = 75.0
    kimi_history_budget: int = 10
    max_topics: int = 10
    event_chars: int = 60
    total_chars: int = 360
    min_candidates: int = 2
    min_published: int = 1
    max_attempts_per_item: int = 3
    kimi_timeout: int = 60
    retry_times: int = 2
    read_only: bool = False


def default_config() -> HistoryConfig:
    return HistoryConfig(
        enabled=os.environ.get("HISTORY_TIMELINE_ENABLED", "0") == "1",
        p1_enabled=os.environ.get("HISTORY_P1_ENABLED", "1") == "1",
        budget=int(os.environ.get("HISTORY_EVENT_BUDGET", "5")),
        budget_seconds=float(os.environ.get("HISTORY_BUDGET_SECONDS", "75")),
        kimi_history_budget=int(os.environ.get("KIMI_HISTORY_BUDGET", "10")),
        max_topics=int(os.environ.get("HISTORY_MAX_TOPICS", "10")),
        kimi_timeout=int(os.environ.get("MOONSHOT_TIMEOUT", "60")),
        read_only=os.environ.get("READ_ONLY_WEB", "").strip().lower() in ("1", "true", "yes", "on"),
    )


@dataclass
class HistoryReport:
    scanned: int = 0
    published: int = 0
    skipped: int = 0
    skipped_scenes: int = 0
    skipped_same_question: int = 0
    failed: int = 0
    dropped_events: int = 0
    p0_hits: int = 0
    p1_calls: int = 0
    stop_reason: str = ""
    chars: int = 0

    def to_dict(self) -> dict:
        return {
            "scanned": self.scanned, "published": self.published, "skipped": self.skipped,
            "skipped_scenes": self.skipped_scenes,
            "skipped_same_question": self.skipped_same_question,
            "failed": self.failed, "dropped_events": self.dropped_events,
            "p0_hits": self.p0_hits, "p1_calls": self.p1_calls,
            "stop_reason": self.stop_reason, "chars": self.chars,
        }


class _ItemState:
    def __init__(self, path: Path, max_attempts: int):
        self.path = path
        self.max_attempts = max_attempts
        self._data: dict = {}
        try:
            self._data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            self._data = {}

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:
            pass

    def should_skip(self, key: str, today: str, now: float) -> bool:
        rec = self._data.get(key) or {}
        if rec.get("day") != today:
            return False
        if int(rec.get("attempts", 0)) >= self.max_attempts:
            return True
        return now < float(rec.get("next_try", 0))

    def record_failure(self, key: str, today: str, now: float, reason: str) -> None:
        rec = self._data.get(key) or {}
        attempts = int(rec.get("attempts", 0)) + 1 if rec.get("day") == today else 1
        backoff = min(3600.0, 300.0 * (2 ** (attempts - 1)))
        self._data[key] = {"day": today, "attempts": attempts,
                           "next_try": now + backoff, "reason": str(reason)[:120]}
        self._save()

    def record_success(self, key: str, today: str) -> None:
        self._data[key] = {"day": today, "attempts": 0, "next_try": 0}
        self._save()


class HistoryScheduler:
    def __init__(self, app: Any, config: HistoryConfig, data_dir: Path,
                 log: Callable[[str], None]):
        self.app = app
        self.config = config
        self.log = log
        self.data_dir = data_dir
        self.state = _ItemState(data_dir / STATE_NAME, config.max_attempts_per_item)
        self.last_report = HistoryReport()
        self.last_model_raw: dict = {}

    # ---------------------------------------------------- 配额（search/history + kimi/history）
    def _stage_left(self, resource: str = "search", stage: str = "history") -> int:
        ledger = getattr(self.app, "_QUOTA", None)
        if ledger is None:
            return 0
        try:
            if not hasattr(ledger, "snapshot") or not hasattr(ledger, "remaining"):
                return 0
            remaining = ledger.remaining(resource)
            if remaining <= 0:
                return 0
            snap = ledger.snapshot()
            stages = (snap.get("resources", {}).get(resource, {}) or {}).get("stages", {})
            used = int((stages.get(stage) or {}).get("attempts", 0))
            cap = (self.config.budget * self.config.max_topics if resource == "search"
                   else self.config.kimi_history_budget)
            return max(0, min(remaining, cap - used))
        except Exception:
            return 0  # fail-closed

    def _stage_ctx(self, resource: str = "search", stage: str = "history"):
        ledger = getattr(self.app, "_QUOTA", None)
        fn = getattr(ledger, "stage", None)
        if callable(fn):
            return fn(stage)
        return contextlib.nullcontext()

    def health(self) -> dict:
        out = self.last_report.to_dict()
        out["enabled"] = self.config.enabled
        out["p1_enabled"] = self.config.p1_enabled
        out["budget"] = self.config.budget
        out["budget_seconds"] = self.config.budget_seconds
        out["stage_left"] = self._stage_left() if self.config.enabled else 0
        out["kimi_stage_left"] = self._stage_left("kimi") if self.config.enabled else 0
        return out

    # ---------------------------------------------------- 执行
    def run_once(self) -> HistoryReport:
        report = HistoryReport()
        app = self.app
        if not self.config.enabled:
            report.stop_reason = "disabled"
            self.last_report = report
            return report
        try:
            data = app.load_today_cache()
        except Exception as exc:
            self.log(f"历史轴：读缓存失败 {exc}")
            report.stop_reason = "no_cache"
            self.last_report = report
            return report
        if not isinstance(data, dict) or not (data.get("items") or []):
            report.stop_reason = "no_cache"
            self.last_report = report
            return report
        if data.get("provenance") == "curated":
            report.stop_reason = "curated"
            self.last_report = report
            return report

        today = app.today_str()
        items = [it for it in data["items"] if isinstance(it, dict)]
        ordered = sorted(items, key=lambda it: (it.get("type") != "dispute", it.get("rank") or 999))
        ordered = ordered[: self.config.max_topics]
        deadline = time.monotonic() + self.config.budget_seconds

        for item in ordered:
            if time.monotonic() >= deadline:
                report.stop_reason = "deadline_yield"  # 快速让步，保 780s 同步红线
                break
            if self._stage_left() <= 0:
                report.stop_reason = "quota_exhausted"
                break
            if item.get("history_timeline"):
                continue
            ok_scene, kind = scene_gate(str(item.get("title") or ""))
            if not ok_scene:
                report.skipped_scenes += 1
                continue
            key = str(item.get("question_url") or item.get("title") or "")[:80]
            now = time.time()
            if self.state.should_skip(key, today, now):
                report.skipped += 1
                continue
            report.scanned += 1
            try:
                payload = self._process_item(app, item, kind, deadline, report)
                if payload:
                    self._write_back(app, item, payload)
                    self._audit(app, item, payload)
                    report.published += 1
                    report.chars += int(payload.get("chars", 0))
                    self.state.record_success(key, today)
                else:
                    report.skipped += 1
            except Exception as exc:
                report.failed += 1
                self.state.record_failure(key, today, now, str(exc))
                self.log(f"历史轴：第 {item.get('rank')} 条异常（已跳过）：{exc}")
        self.last_report = report
        return report

    def _process_item(self, app: Any, item: dict, kind: str, deadline: float,
                      report: HistoryReport) -> dict | None:
        title = str(item.get("title") or "")
        core = history_title_core(title)
        item_qid = question_id_of(item.get("question_url") or "")
        raw: list[tuple[dict, str]] = []
        for suffix, tkind in templates_for(kind):
            if time.monotonic() >= deadline:
                break
            try:
                with self._stage_ctx():
                    for r in app.api_search(f"{core} {suffix}", 6, archive=False):
                        raw.append((r, tkind))
            except Exception as exc:
                self.log(f"历史轴：搜索失败（{core} {suffix}）：{exc}")
        candidates, same_q = self._structure(raw, core, item_qid)
        report.skipped_same_question += same_q
        if len(candidates) < self.config.min_candidates:
            return None
        events = self._select(candidates)
        events = [ev for ev in events if timeline_grounding_ok([ev], candidates, title)]
        report.p0_hits += len(events)
        if len(events) < self.config.min_candidates:
            return None
        # P1 Kimi 终审：只判留/弃；失败 fail-closed 跳过（不发布未经终审结果）
        model_raw: dict = {}
        if self.config.p1_enabled:
            reviewed, calls, model_raw = self._p1_review(app, item, events, deadline)
            report.p1_calls += calls
            if reviewed is None:
                return None
            events = reviewed
            if len(events) < self.config.min_published:
                return None
        events.sort(key=lambda ev: ev["sort_key"])
        total = 0
        kept = []
        for ev in events:
            n = len(ev["text"])
            if total + n > self.config.total_chars:
                break
            kept.append(ev)
            total += n
        if len(kept) < self.config.min_published:
            return None
        self.last_model_raw = model_raw
        return {
            "schema_version": 1,
            "engine": "rules+kimi-review" if self.config.p1_enabled else "deterministic",
            "scene": kind,
            "generated_at": time.strftime("%Y-%m-%d %H:%M"),
            "events": kept,
            "gate": {"candidates": len(candidates), "kept": len(kept),
                     "same_question_dropped": same_q},
            "chars": total,
        }

    def _structure(self, raw: list[tuple[dict, str]], core: str,
                   item_qid: str) -> tuple[list[dict], int]:
        seen: set[str] = set()
        out: list[dict] = []
        same_q = 0
        for r, tkind in raw:
            if not isinstance(r, dict):
                continue
            url = str(r.get("Url") or r.get("url") or "").split("?")[0]
            if not _ZHIHU_HOST_RE.match(url + "/") and not _ZHIHU_HOST_RE.match(url):
                continue
            # D4：同一 question_id＝当前事件本身，不是历史→结构化阶段即丢弃
            qid = question_id_of(url)
            if item_qid and qid and qid == item_qid:
                same_q += 1
                continue
            if url in seen:
                continue
            seen.add(url)
            ctitle = str(r.get("Title") or r.get("title") or "")
            ctext = str(r.get("ContentText") or r.get("content") or r.get("Excerpt") or "")
            occ = extract_occurrence(ctitle + " " + ctext)
            if not occ:
                continue  # 抽不到真实发生时间即丢弃（不拿 EditTime 冒充）
            sort_key, display, precision = occ
            body = ctext or ctitle
            # 实体命中（零模型相关性）：忽略空格差异（「AI 剧」vs「AI剧」）
            core_ns = re.sub(r"\s+", "", core)
            if core_ns and core_ns not in re.sub(r"\s+", "", body) \
                    and core_ns not in re.sub(r"\s+", "", ctitle):
                continue
            out.append({
                "title": ctitle, "text": body, "url": url,
                "votes": int(r.get("VoteCount") or r.get("votes") or 0),
                "sort_key": sort_key, "display_date": display, "precision": precision,
                "kind": rule_kind(body + ctitle, tkind),
            })
        return out, same_q

    def _select(self, candidates: list[dict]) -> list[dict]:
        scored = sorted(candidates, key=lambda c: -c["votes"])
        picked: list[dict] = []
        for c in scored:
            if len(picked) >= self.config.budget:
                break
            picked.append({
                "sort_key": c["sort_key"], "display_date": c["display_date"],
                "precision": c["precision"], "kind": c["kind"],
                "text": clip_words(c["text"], self.config.event_chars),
                "url": c["url"], "author": "", "votes": c["votes"],
                "source_index": candidates.index(c) + 1,
            })
        return picked

    # ---------------------------------------------------- P1 Kimi 终审
    def _kimi_settings(self, app: Any) -> tuple[str, str, str]:
        base = (getattr(app, "MOONSHOT_BASE_URL", None)
                or os.environ.get("MOONSHOT_BASE_URL", "https://api.moonshot.cn/v1")).rstrip("/")
        model = (getattr(app, "MOONSHOT_MODEL", None)
                 or os.environ.get("MOONSHOT_MODEL", "kimi-k3.1-pro"))
        key = (getattr(app, "MOONSHOT_API_KEY", None)
               or os.environ.get("MOONSHOT_API_KEY", "")).strip()
        return base, model, key

    def _p1_review(self, app: Any, item: dict, events: list,
                   deadline: float) -> tuple[list | None, int, dict]:
        """模型只回答留/弃；kind 由规则给定、模型不得改。返回 (kept|None, calls, raw)。"""
        base, model, key = self._kimi_settings(app)
        if not key:
            self.log("历史轴：MOONSHOT_API_KEY 未配置，P1 终审 fail-closed 跳过")
            return None, 0, {}
        if self._stage_left("kimi") <= 0 or time.monotonic() >= deadline:
            return None, 0, {}
        lines = [f"{i}. [{ev['kind']}] {ev['display_date']} {ev['text']}"
                 for i, ev in enumerate(events, 1)]
        prompt = (
            "你是历史脉络相关性终审。下面是已编号的候选历史事件（kind 已由规则给定，不可修改）。\n"
            f"当前热搜实体：{history_title_core(str(item.get('title') or ''))}\n"
            + "\n".join(lines) + "\n"
            "只判断每条与当前实体是否相关（留/弃）。仅输出 JSON："
            '{"keep":[{"index":编号,"kind":"与给定完全一致"}]}，不要输出其它文字。'
        )
        url = base + "/chat/completions"
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        payload = {"model": model, "messages": [{"role": "user", "content": prompt}],
                   "stream": False, "thinking": {"type": "disabled"}}
        calls = 0
        for attempt in range(1, max(1, self.config.retry_times) + 1):
            if time.monotonic() >= deadline or self._stage_left("kimi") <= 0:
                return None, calls, {}
            with self._stage_ctx("kimi"):
                ledger = getattr(app, "_QUOTA", None)
                if ledger is not None and not ledger.attempt("kimi"):
                    return None, calls, {}
                calls += 1
                try:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None, calls, {}
                    timeout = max(10, min(self.config.kimi_timeout, int(remaining)))
                    text = app._chat(url, headers, payload, "历史轴P1终审(Kimi)", timeout=timeout)
                except Exception as exc:
                    msg = str(exc)
                    transient = ("429" in msg or "timeout" in msg.lower()
                                 or any(c in msg for c in ("500", "502", "503", "504")))
                    if not transient or attempt >= self.config.retry_times:
                        return None, calls, {}
                    wait = min(30, 5 * (2 ** (attempt - 1)))
                    if time.monotonic() + wait >= deadline:
                        return None, calls, {}
                    time.sleep(wait)
                    continue
            try:
                parsed = app.extract_json(text)
            except Exception:
                return None, calls, {}
            keep = parsed.get("keep") if isinstance(parsed, dict) else None
            if not isinstance(keep, list):
                return None, calls, {}
            kept, indices = [], []
            for entry in keep:
                if not isinstance(entry, dict):
                    continue
                idx = entry.get("index")
                if not isinstance(idx, int) or isinstance(idx, bool) or not (1 <= idx <= len(events)):
                    continue
                # kind 必须与规则给定一致；模型改 kind＝越权→丢弃该条
                if entry.get("kind") != events[idx - 1]["kind"]:
                    continue
                kept.append(events[idx - 1])
                indices.append(idx)
            return kept, calls, {"keep_indices": indices}
        return None, calls, {}

    # ---------------------------------------------------- 写回 / 审计
    def _write_back(self, app: Any, item: dict, payload: dict) -> None:
        try:
            path = app.cache_path()
            current = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(current, dict) or current.get("provenance") == "curated":
            return
        key_url, key_title = item.get("question_url"), item.get("title")
        matched = False
        for it in current.get("items", []):
            if not isinstance(it, dict):
                continue
            if (key_url and it.get("question_url") == key_url) or (
                    not key_url and it.get("title") == key_title):
                old = it.get("history_timeline")
                if isinstance(old, dict) and (len(old.get("events") or []), old.get("chars", 0)) > (
                        len(payload.get("events") or []), payload.get("chars", 0)):
                    return  # 防退化
                it["history_timeline"] = payload
                matched = True
                break
        if not matched:
            return
        stamp = None
        try:
            st = Path(path).stat()
            stamp = (st.st_atime_ns, st.st_mtime_ns)
        except OSError:
            pass
        app.atomic_write_json(path, current)
        if stamp is not None:
            with contextlib.suppress(OSError):
                os.utime(path, ns=stamp)
        lock = getattr(app, "_STATE_LOCK", None)
        try:
            if lock is not None:
                with lock:
                    app._BRIEF_CACHE_KEY = None
                    app._BRIEF_CACHE_DATA = None
            else:
                app._BRIEF_CACHE_KEY = None
                app._BRIEF_CACHE_DATA = None
        except Exception:
            pass

    def _audit(self, app: Any, item: dict, payload: dict) -> None:
        try:
            d = self.data_dir / AUDIT_DIR
            d.mkdir(parents=True, exist_ok=True)
            rec = {"rank": item.get("rank"), "title": item.get("title"),
                   "payload": payload, "model_raw": self.last_model_raw,
                   "at": time.strftime("%Y-%m-%d %H:%M:%S")}
            with open(d / f"{app.today_str()}.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass


class Integration:
    def __init__(self, scheduler: HistoryScheduler | None, config: HistoryConfig,
                 data_dir: Path, log: Callable[[str], None]):
        self.scheduler = scheduler
        self.config = config
        self.data_dir = data_dir
        self.log = log

    def run_once(self) -> HistoryReport | None:
        if self.scheduler is None:
            return None
        return self.scheduler.run_once()

    def health(self) -> dict:
        if self.scheduler is None:
            return {"enabled": False}
        return self.scheduler.health()


def install(app: Any) -> Integration:
    config = default_config()
    data_dir = Path(getattr(app, "DATA_DIR", Path("data")))
    log = getattr(app, "_log", print)
    if not config.enabled:
        return Integration(None, config, data_dir, log)
    scheduler = HistoryScheduler(app, config, data_dir, log)
    return Integration(scheduler, config, data_dir, log)