"""深度文章功能（feat/deep-article）后端核心模块。

设计原则（与 backend/app_integration.py、enrichment_scheduler.py 保持一致）：
  * 不 import app.py，全部依赖注入（install(app) 接收 app 模块对象）。
  * 不重复造轮子：search/直答调用/原子写全部复用 app 暴露的函数。
  * 不碰全局 app._GEN_DEADLINE；本模块维护自己的局部 deadline。
  * 任何单条目/单步骤失败只跳过该条目，不中断整轮、不影响主简报与富化。
  * READ_ONLY_WEB=1 只抑制 Web 后台线程；离线任务 run_once 照常可用
    （生产正是 READ_ONLY_WEB=1 + 离线任务驱动，与富化模块同款语义）。
  * DEEP_ARTICLE_ENABLED=0 时 install() 返回只读 health()，不启动线程、不发请求。

配额纪律（裁决 1）：
  * 调用包在 app._QUOTA.stage("deep") 上下文里，attempt 自动归账 deep 阶段；
  * 账本 allow_borrow=True，阶段预算不自律——每次调用前手动查
    snapshot()["resources"]["zhida"]["stages"]["deep"]["attempts"] < 预算；
  * 日硬限额剩余为 0 时同样停手。
"""
from __future__ import annotations

import contextlib
import datetime
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .app_integration import _process_lock

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

STATE_NAME = "deep_article_state.json"
RUN_LOCK_NAME = "deep_article_run.lock"

_MARKETING_WORDS = ("加微信", "私信我", "扫码", "优惠券", "限时折扣", "点击链接购买", "代理加盟")
_FILLER_PHRASES = ("谢邀", "关注", "蹲后续", "已收藏", "占个楼", "mark一下")


def _env_int(name: str, default: int, minimum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        return default
    if minimum is not None and value < minimum:
        return minimum
    return value


@dataclass
class DeepArticleConfig:
    enabled: bool = False
    budget: int = 25
    max_topics: int = 10
    max_answers: int = 10
    answer_clip: int = 300
    interval_seconds: int = 300
    budget_seconds: float = 300.0
    hard_chars: int = 1000
    retry_times: int = 3
    max_attempts_per_item: int = 2
    read_only: bool = False
    kimi_timeout: int = 180
    kimi_disable_thinking: bool = True


def default_config() -> DeepArticleConfig:
    return DeepArticleConfig(
        enabled=os.environ.get("DEEP_ARTICLE_ENABLED", "0") == "1",
        budget=_env_int("KIMI_DEEP_BUDGET", 25, minimum=0),
        max_topics=_env_int("DEEP_MAX_TOPICS", 10, minimum=1),
        max_answers=_env_int("DEEP_MAX_ANSWERS", 10, minimum=2),
        answer_clip=_env_int("DEEP_ANSWER_CLIP", 300, minimum=80),
        interval_seconds=_env_int("DEEP_INTERVAL_SECONDS", 300, minimum=30),
        budget_seconds=float(_env_int("DEEP_BUDGET_SECONDS", 300, minimum=0)),
        hard_chars=_env_int("DEEP_HARD_CHARS", 1000, minimum=200),
        retry_times=_env_int("DEEP_RETRY_TIMES", 3, minimum=1),
        read_only=os.environ.get("READ_ONLY_WEB", "").strip().lower() in ("1", "true", "yes", "on"),
        kimi_timeout=_env_int("MOONSHOT_TIMEOUT", 180, minimum=10),
        kimi_disable_thinking=os.environ.get("DEEP_KIMI_DISABLE_THINKING", "1") == "1",
    )


# ---------------------------------------------------------------------------
# 单条退避状态（落盘，data/deep_article_state.json）
# ---------------------------------------------------------------------------

class _ItemState:
    """单题当日尝试次数与退避时间戳，原子读写，线程内加锁。"""

    def __init__(self, path: Path, max_attempts: int = 2):
        self.path = path
        self.max_attempts = max(1, int(max_attempts))
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {}
        self._day = ""
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = raw.get("items", {}) or {}
                self._day = raw.get("date", "")
        except Exception:
            self._data = {}
            self._day = ""

    def _save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"date": self._day, "items": self._data}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except Exception:
            pass  # 落盘失败不影响内存状态，降级为本进程内有效

    def should_skip(self, key: str, today: str, now: float) -> bool:
        with self._lock:
            if self._day != today:
                self._data = {}
                self._day = today
            entry = self._data.get(key)
            if not entry:
                return False
            if entry.get("attempts", 0) >= self.max_attempts:
                return True
            return now < entry.get("backoff_until", 0)

    def record_failure(self, key: str, today: str, now: float, reason: str) -> None:
        with self._lock:
            if self._day != today:
                self._data = {}
                self._day = today
            entry = self._data.setdefault(key, {"attempts": 0})
            entry["attempts"] = entry.get("attempts", 0) + 1
            entry["reason"] = str(reason)[:160]
            entry["backoff_until"] = now + min(3600, 300 * (2 ** (entry["attempts"] - 1)))
            self._save()

    def record_success(self, key: str, today: str) -> None:
        with self._lock:
            if self._day != today:
                self._data = {}
                self._day = today
            self._data[key] = {"attempts": self.max_attempts, "done": True}
            self._save()


# ---------------------------------------------------------------------------
# F1-F7 程序化清洗（纯标准库，0 模型调用）
# ---------------------------------------------------------------------------

_ZHIHU_ANSWER_RE = re.compile(r"^https://www\.zhihu\.com/question/\d+/answer/\d+$")
_ZHIHU_COLUMN_RE = re.compile(r"^https://zhuanlan\.zhihu\.com/p/\d+$")


def _f1_valid_url(url: str) -> str | None:
    """URL 合规：仅放行知乎回答页/专栏页，剥离 query，拒绝问题根页/视频页。"""
    if not url:
        return None
    url = str(url).strip()
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    base = url.split("?")[0].split("#")[0].rstrip("/")
    if _ZHIHU_ANSWER_RE.match(base) or _ZHIHU_COLUMN_RE.match(base):
        return base
    return None


def _f2_dedupe_key(url: str) -> str:
    return url.rstrip("/")


def _is_filler_only(text: str) -> bool:
    cleaned = text
    for phrase in _FILLER_PHRASES:
        cleaned = cleaned.replace(phrase, "")
    cleaned = re.sub(r"\s+", "", cleaned)
    return len(cleaned) < 25


def _f3_is_spam(text: str) -> bool:
    """水贴/乱码：空白归一后 <40 字，含替换字符，或剔除套话后 <25 字实质内容。"""
    norm = re.sub(r"\s+", "", text or "")
    if len(norm) < 40:
        return True
    if "\ufffd" in (text or ""):
        return True
    if _is_filler_only(text):
        return True
    return False


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _bigram_tokens(text: str) -> set:
    """纯标准库：中文按 2-gram 滑窗、英文数字按词元切分。"""
    chars = [c for c in text if not c.isspace()]
    tokens = set()
    i = 0
    while i < len(chars):
        c = chars[i]
        if _CJK_RE.match(c):
            if i + 1 < len(chars) and _CJK_RE.match(chars[i + 1]):
                tokens.add(chars[i] + chars[i + 1])
            i += 1
        else:
            j = i
            # 英文/数字词元遇到 CJK 即停（'时'.isalnum() 为真，否则会吞掉中文致 F4 误杀）
            while j < len(chars) and chars[j].isalnum() and not _CJK_RE.match(chars[j]):
                j += 1
            if j > i:
                tokens.add("".join(chars[i:j]).lower())
                i = j
            else:
                i += 1
    return tokens


def _f4_is_off_topic(title_core: str, text: str) -> bool:
    """跑题判定：标题核心词与正文的 2-gram 交集为 0 则判跑题。"""
    title_tokens = _bigram_tokens(title_core)
    text_tokens = _bigram_tokens(text)
    if not title_tokens or not text_tokens:
        return False  # 信息不足时不误杀
    return len(title_tokens & text_tokens) == 0


def _safe_vote(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


_STRONG_CLUE_RE = re.compile(r"\d|[%％]|标准|条款|比例|规格|参数")


def _f5_low_vote_filtered(text: str, votes: int, authority: Any) -> bool:
    """低赞拦截：<10 赞且 <80 字且无认证丢弃；>=120 字或含强线索打捞放行。"""
    norm_len = len(re.sub(r"\s+", "", text or ""))
    if votes >= 10 or authority:
        return False
    if norm_len >= 120 or _STRONG_CLUE_RE.search(text or ""):
        return False
    return norm_len < 80


_REPEAT_RE = re.compile(r"(.)\1{3,}")
_PUNCT_SPAM_RE = re.compile(r"[！？!?]{4,}")


def _f6_is_marketing_or_spam(text: str) -> bool:
    if any(word in (text or "") for word in _MARKETING_WORDS):
        return True
    if _PUNCT_SPAM_RE.search(text or ""):
        return True
    for m in _REPEAT_RE.finditer(text or ""):
        ch = m.group(1)
        if ch.isdigit() or ch in "….·、":
            continue
        return True
    return False


def _parse_edit_time(raw: Any) -> float | None:
    """兼容 Unix 秒/毫秒时间戳与 ISO 日期字符串。"""
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if 1e11 <= ts < 1e14:
            return ts / 1000.0
        if ts > 0:
            return ts
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        ts = float(text)
        if 1e11 <= ts < 1e14:
            return ts / 1000.0
        return ts if ts > 0 else None
    except ValueError:
        pass
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        try:
            return datetime.datetime(
                int(m[1]), int(m[2]), int(m[3]),
                tzinfo=datetime.timezone.utc).timestamp()
        except ValueError:
            return None
    return None


_YEAR_RE = re.compile(r"20\d{2}")


@dataclass
class Candidate:
    url: str
    title: str
    text: str
    votes: int
    author: str
    edit_time_raw: Any = None
    rank: int = 0


def filter_candidates(raw_results: list[dict], title_core: str,
                      gap_stage_after_re=None, gap_stage_draft_re=None,
                      *, relax: bool = False, title_year: str | None = None,
                      ) -> tuple[list[Candidate], dict]:
    """执行 F1-F7，返回 (存活候选, filter_stats)。

    relax=True 为空池二次放宽扫描：跳过 F5/F7，坚守 F1/F2/F3/F4/F6 底线。
    """
    stats = {"invalid_url": 0, "deduped": 0, "short_or_spam": 0,
             "off_topic": 0, "low_vote": 0, "marketing": 0, "stale": 0}
    seen: dict[str, Candidate] = {}
    for idx, r in enumerate(raw_results or []):
        if not isinstance(r, dict):
            continue
        url = _f1_valid_url(str(r.get("Url") or ""))
        if not url:
            stats["invalid_url"] += 1
            continue
        text = str(r.get("ContentText") or "").strip()
        title = str(r.get("Title") or "").strip()
        votes = _safe_vote(r.get("VoteUpCount"))
        authority = r.get("AuthorityLevel")
        author = str(r.get("AuthorName") or "").strip()

        if _f3_is_spam(text):
            stats["short_or_spam"] += 1
            continue
        if title_core and _f4_is_off_topic(title_core, text):
            stats["off_topic"] += 1
            continue
        if _f6_is_marketing_or_spam(text):
            stats["marketing"] += 1
            continue
        if not relax and _f5_low_vote_filtered(text, votes, authority):
            stats["low_vote"] += 1
            continue

        key = _f2_dedupe_key(url)
        cand = Candidate(url=url, title=title, text=text, votes=votes,
                         author=author, edit_time_raw=r.get("EditTime"), rank=idx)
        existing = seen.get(key)
        if existing:
            stats["deduped"] += 1
            if len(cand.text) > len(existing.text) or cand.votes > existing.votes:
                seen[key] = cand
            continue
        seen[key] = cand

    candidates = list(seen.values())

    # F7：时间锚点与草案阶段降权置后（不一刀切丢弃，优先降权）
    def _stale_score(c: Candidate) -> int:
        if relax:
            return 0
        penalty = 0
        ts = _parse_edit_time(c.edit_time_raw)
        if ts is None:
            penalty += 1
        elif title_year:
            try:
                edit_year = datetime.datetime.fromtimestamp(
                    ts, tz=datetime.timezone.utc).year
                if edit_year < int(title_year) and title_year not in (c.text or ""):
                    penalty += 2
            except (ValueError, OSError, OverflowError):
                pass
        if gap_stage_after_re and gap_stage_draft_re and gap_stage_after_re.search(c.text or ""):
            if gap_stage_draft_re.search(c.text or ""):
                penalty += 2
        return penalty

    candidates.sort(key=lambda c: (_stale_score(c), -c.votes, c.rank))
    if len(candidates) > 10:
        kept = []
        for i, c in enumerate(candidates):
            if i >= 10 and _stale_score(c) > 0:
                stats["stale"] += 1
                continue
            kept.append(c)
        candidates = kept
    return candidates, stats


# ---------------------------------------------------------------------------
# 结构校验 + 引用重排
# ---------------------------------------------------------------------------

def validate_and_renumber(article: dict, n_sources: int) -> dict | None:
    """引用校验、结构校验、引用锚定闭环与引用重排。失败返回 None。

    附加键：_remap（旧编号→新编号）、_dropped（越界/未锚定/被剥除编号与整段丢弃计数）。
    """
    if not isinstance(article, dict):
        return None
    title = str(article.get("title") or "").strip()
    lead = str(article.get("lead") or "").strip()
    sections = article.get("sections")
    boundary = str(article.get("boundary") or "").strip()
    if not title or not lead or not isinstance(sections, list) or not sections or not boundary:
        return None

    dropped_refs = 0
    dropped_sections = 0
    cleaned_sections = []
    used_refs: list[int] = []
    for sec in sections:
        if not isinstance(sec, dict):
            dropped_sections += 1
            continue
        heading = str(sec.get("heading") or "").strip()
        body = str(sec.get("body") or "").strip()
        refs = sec.get("refs")
        valid_refs = []
        if isinstance(refs, list):
            for r in refs:
                if isinstance(r, bool):
                    dropped_refs += 1
                    continue
                if isinstance(r, int) and 1 <= r <= n_sources:
                    if r not in valid_refs:
                        valid_refs.append(r)
                else:
                    dropped_refs += 1
        # 引用锚定闭环：正文必须实际出现该编号 [n]，否则该引用无效（杜绝挂空编号）
        anchored = [r for r in valid_refs if f"[{r}]" in body]
        dropped_refs += len(valid_refs) - len(anchored)
        valid_refs = anchored
        if not valid_refs or not heading or not body:
            dropped_sections += 1
            continue
        cleaned_sections.append({"heading": heading, "body": body, "refs": valid_refs})
        used_refs.extend(valid_refs)

    if not cleaned_sections or not used_refs:
        return None

    total_len = (len(title) + len(lead)
                 + sum(len(s["heading"]) + len(s["body"]) for s in cleaned_sections)
                 + len(boundary))
    if total_len < 200:
        return None  # 正文总长过短，判定模型敷衍

    order: list[int] = []
    for s in cleaned_sections:
        for r in s["refs"]:
            if r not in order:
                order.append(r)
    remap = {old: new for new, old in enumerate(order, start=1)}

    def _remap_marks(text: str) -> str:
        def _repl(m):
            nonlocal dropped_refs
            k = int(m.group(1))
            if k in remap:
                return f"[{remap[k]}]"
            dropped_refs += 1  # 静默删除的越界编号也计入丢弃，不再无声消失
            return ""
        return re.sub(r"\[(\d+)\]", _repl, text)

    def _strip_marks(text: str) -> str:
        def _repl(m):
            nonlocal dropped_refs
            dropped_refs += 1
            return ""
        return re.sub(r"\[(\d+)\]", _repl, text)

    for s in cleaned_sections:
        s["refs"] = [remap[r] for r in s["refs"]]
        s["body"] = _remap_marks(s["body"])
    # 导语/结语只作概述与边界说明，剥除其中 [n]（前端按纯文本渲染，避免无链接的悬空引用）
    lead = _strip_marks(lead)
    boundary = _strip_marks(boundary)

    return {
        "title": title, "lead": lead, "boundary": boundary,
        "sections": cleaned_sections,
        "_remap": remap,
        "_dropped": {"refs": dropped_refs, "sections": dropped_sections},
    }


_NUM_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?%?")


def grounding_ok(article: dict, candidates: list, given_text: str = "") -> bool:
    """零模型确定性地面校验：正文出现的数字/百分比/年份必须能在该节所引候选摘要
    或给定事实文本（given_text，通常为热榜标题）中找到，否则判为疑似编造数据，触发重写。
    标题数字属编辑给定事实而非编造，故纳入地面；仅校验显式数字，避免误杀纯定性论述。"""
    remap = article.get("_remap", {}) or {}
    inv = {new: old for old, new in remap.items()}
    for sec in article.get("sections", []):
        # 先剥引用标记，避免把 [n] 的编号本身当成「数据数字」误判
        body = re.sub(r"\[\d+\]", "", str(sec.get("body") or ""))
        nums = set(_NUM_TOKEN_RE.findall(body))
        if not nums:
            continue
        ref_text = str(given_text or "")
        for r in sec.get("refs", []):
            old = inv.get(r, r)
            if 1 <= old <= len(candidates):
                ref_text += str(candidates[old - 1].text)
        for tok in nums:
            if tok.rstrip("%") not in ref_text:
                return False
    return True


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for punct in ("。", "！", "？", "；", "，"):
        idx = cut.rfind(punct)
        if idx >= limit * 0.6:
            cut = cut[: idx + 1]
            break
    # 避免把 [n] 引用标记斩断成残标（如 [10] → [1）：回退到末尾未闭合的 [ 之前
    partial = re.search(r"\[\d*$", cut)
    if partial:
        cut = cut[: partial.start()]
    return cut


def _body_len(a: dict) -> int:
    return (len(a["title"]) + len(a["lead"])
            + sum(len(s["heading"]) + len(s["body"]) for s in a["sections"])
            + len(a["boundary"]))


def _deep_quality(a: dict) -> tuple:
    """防退化综合判据：来源数优先，其次正文总长（不再单按节数，避免错拒更扎实的少段文）。"""
    secs = a.get("sections") or []
    body = sum(len(str(s.get("heading") or "")) + len(str(s.get("body") or ""))
               for s in secs if isinstance(s, dict))
    body += len(str(a.get("lead") or "")) + len(str(a.get("boundary") or ""))
    return (len(a.get("sources") or []), body)


def enforce_length_budget(article: dict, resynth_fn: Callable[[dict], dict | None] | None,
                          deadline: float, quota_ok: Callable[[], bool],
                          hard_chars: int = 1000) -> dict | None:
    """三层字数状态机：<=hard 放行；hard~hard+150 分摊裁剪；>hard+150 重写一次后硬裁兜底。"""
    soft_chars = hard_chars + 150
    article["title"] = _clip(article["title"], 30)
    for s in article["sections"]:
        s["heading"] = _clip(s["heading"], 24)
    article["lead"] = _clip(article["lead"], 120)
    article["boundary"] = _clip(article["boundary"], 130)

    length = _body_len(article)
    if length <= hard_chars:
        if not re.search(r"[。！？]$", article["boundary"]) and length + 1 <= hard_chars:
            article["boundary"] += "。"
        return article

    if length <= soft_chars:
        overflow = length - hard_chars
        tail_sections = article["sections"][1:] or article["sections"]
        n = max(1, len(tail_sections))
        share = max(40, overflow // n + 1)
        for s in tail_sections:
            s["body"] = _clip(s["body"], max(40, len(s["body"]) - share))
        # 仍超限：按 首节→boundary→lead 顺序逐项扣减，每项保底 40 字
        for key in ("sections0", "boundary", "lead"):
            if _body_len(article) <= hard_chars:
                break
            over = _body_len(article) - hard_chars
            if key == "sections0" and article["sections"]:
                body = article["sections"][0]["body"]
                article["sections"][0]["body"] = _clip(body, max(40, len(body) - over))
            elif key == "boundary":
                article["boundary"] = _clip(article["boundary"],
                                            max(40, len(article["boundary"]) - over))
            elif key == "lead":
                article["lead"] = _clip(article["lead"], max(40, len(article["lead"]) - over))
        return article

    # length > soft：配额与时间充足时尝试 1 次精简重写（重写稿必须重新过校验）
    if resynth_fn is not None and quota_ok() and (deadline - time.monotonic()) >= 35:
        rewritten = resynth_fn(article)
        if rewritten:
            if _body_len(rewritten) <= hard_chars:
                return rewritten
            article = rewritten  # 重写稿仍超长：接着走硬裁兜底，而非直接丢弃

    overflow = _body_len(article) - hard_chars
    for s in reversed(article["sections"]):
        if overflow <= 0:
            break
        s["body"] = _clip(s["body"], max(40, len(s["body"]) - overflow))
        overflow = _body_len(article) - hard_chars
    # 节段保底 40 字之和仍可能超 hard（多节/极低 hard）：依次扣 boundary→lead→title 兜底，
    # 确保最终强制 <= hard_chars，且尽量不清零有效 boundary
    for key in ("boundary", "lead", "title"):
        if _body_len(article) <= hard_chars:
            break
        over = _body_len(article) - hard_chars
        cur = article.get(key, "")
        article[key] = _clip(cur, max(0, len(cur) - over))
    if not article["sections"]:
        return None
    return article


# ---------------------------------------------------------------------------
# 调度器
# ---------------------------------------------------------------------------

@dataclass
class DeepArticleReport:
    scanned: int = 0
    published: int = 0
    skipped: int = 0
    failed: int = 0
    refs_dropped: int = 0
    sections_dropped: int = 0
    calls_today: int = 0
    filter_stats: dict = field(default_factory=dict)
    stop_reason: str = ""

    def to_dict(self) -> dict:
        return {
            "scanned": self.scanned, "published": self.published,
            "skipped": self.skipped, "failed": self.failed,
            "refs_dropped": self.refs_dropped, "sections_dropped": self.sections_dropped,
            "calls_today": self.calls_today, "filter_stats": self.filter_stats,
            "stop_reason": self.stop_reason,
        }


class DeepArticleScheduler:
    def __init__(self, app: Any, config: DeepArticleConfig, data_dir: Path,
                 log: Callable[[str], None]):
        self.app = app
        self.config = config
        self.log = log
        self.data_dir = data_dir
        self.state = _ItemState(data_dir / STATE_NAME, config.max_attempts_per_item)
        self.last_report = DeepArticleReport()

    # ------------------------------------------------------------ 配额（kimi 资源）
    def _stage_left(self) -> int:
        """deep 阶段剩余预算。fail-closed：任何异常或缺完整账本接口一律返回 0；
        正常路径取 min(全局余量, 阶段预算-已用)，绝不绕过 KIMI_DEEP_BUDGET 打穿共享 kimi 池。"""
        ledger = getattr(self.app, "_QUOTA", None)
        if ledger is None:
            return 0
        try:
            # 降级适配器（无 snapshot/remaining）无法核算阶段预算 → 不放行，避免 fail-open 超烧
            if not hasattr(ledger, "snapshot") or not hasattr(ledger, "remaining"):
                return 0
            remaining = ledger.remaining("kimi")
            if remaining <= 0:
                return 0
            snap = ledger.snapshot()
            stages = (snap.get("resources", {}).get("kimi", {}) or {}).get("stages", {})
            used = int((stages.get("deep") or {}).get("attempts", 0))
            return max(0, min(remaining, self.config.budget - used))
        except Exception:
            return 0  # fail-closed：宁可少跑不可超烧

    def _stage_ctx(self):
        ledger = getattr(self.app, "_QUOTA", None)
        stage = getattr(ledger, "stage", None)
        if callable(stage):
            return stage("deep")
        return contextlib.nullcontext()

    def health(self) -> dict:
        r = self.last_report
        out = r.to_dict()
        out["enabled"] = self.config.enabled
        out["budget"] = self.config.budget
        out["stage_left"] = self._stage_left() if self.config.enabled else 0
        return out

    # ------------------------------------------------------------ 执行
    def run_once(self) -> DeepArticleReport:
        report = DeepArticleReport()
        app = self.app
        if not self.config.enabled:
            report.stop_reason = "disabled"
            self.last_report = report
            return report

        # 写文引擎走 Kimi：密钥缺失时整轮干净跳过，不烧搜索配额、不进逐条失败退避。
        if not self._kimi_settings(app)[2]:
            report.stop_reason = "no_kimi_key"
            self.last_report = report
            return report

        try:
            data = app.load_today_cache()
        except Exception as exc:
            self.log(f"深读：读取当日缓存失败 {exc}")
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
        # 真分歧优先，同组内按热榜 rank 升序（rank 1 最先）
        candidates_items = sorted(
            items, key=lambda it: (it.get("type") != "dispute", it.get("rank") or 999),
        )[: self.config.max_topics]

        deadline = time.monotonic() + self.config.budget_seconds
        agg_stats: dict[str, int] = {}
        # 每轮重置提供方熔断标志：新的一天/新一轮允许再探一次活。
        self._provider_suspended = False

        for item in candidates_items:
            if self.config.budget_seconds and time.monotonic() >= deadline:
                report.stop_reason = "deadline"
                break
            # 前置熔断：配额耗尽立即停，不再空烧后续话题的知乎搜索配额
            if self._stage_left() <= 0:
                report.stop_reason = "quota_exhausted"
                break
            # 提供方组织级停用/欠费：重试必败，立即整轮停手保住剩余预算
            if getattr(self, "_provider_suspended", False):
                report.stop_reason = "provider_suspended"
                break
            if item.get("deep_article"):
                continue
            key = str(item.get("question_url") or item.get("title") or "")[:80]
            now = time.time()
            if self.state.should_skip(key, today, now):
                report.skipped += 1
                continue
            report.scanned += 1
            try:
                ok = self._process_item(app, item, deadline, report, agg_stats)
                if ok:
                    report.published += 1
                    self.state.record_success(key, today)
                else:
                    report.skipped += 1
            except Exception as exc:
                report.failed += 1
                self.state.record_failure(key, today, now, str(exc))
                self.log(f"深读：第 {item.get('rank')} 条处理异常（已跳过）：{exc}")

        report.filter_stats = agg_stats
        report.calls_today = self._stage_calls_today()
        self.last_report = report
        return report

    def _stage_calls_today(self) -> int:
        ledger = getattr(self.app, "_QUOTA", None)
        try:
            snap = ledger.snapshot()
            stages = (snap.get("resources", {}).get("kimi", {}) or {}).get("stages", {})
            return int((stages.get("deep") or {}).get("attempts", 0))
        except Exception:
            return 0

    def _process_item(self, app: Any, item: dict, deadline: float,
                      report: DeepArticleReport, agg_stats: dict) -> bool:
        title = str(item.get("title") or "")
        title_core = app._title_core(title) if hasattr(app, "_title_core") else title
        year_m = _YEAR_RE.search(title)
        title_year = year_m.group(0) if year_m else None

        queries = [title, title_core]
        raw_results: list[dict] = []
        for q in queries[:2]:
            if not q:
                continue
            try:
                raw_results.extend(app.api_search(q, 10, archive=False))
            except Exception as exc:
                self.log(f"深读：素材搜索失败（{q}）：{exc}")

        gap_after = getattr(app, "_GAP_STAGE_AFTER_RE", None)
        gap_draft = getattr(app, "_GAP_STAGE_DRAFT_RE", None)
        candidates, stats = filter_candidates(
            raw_results, title_core, gap_after, gap_draft, title_year=title_year)
        relax_used = len(candidates) < 3

        # 空池兜底（两阶段）：严格过滤 <3 条 → 放宽 F5/F7 二次扫描补回 3-5 条
        if len(candidates) < 3:
            relaxed, stats2 = filter_candidates(
                raw_results, title_core, gap_after, gap_draft,
                relax=True, title_year=title_year)
            have = {c.url for c in candidates}
            for c in relaxed:
                if len(candidates) >= 5:
                    break
                if c.url not in have:
                    candidates.append(c)
                    have.add(c.url)
            # relax 二次扫描复用同一批 raw_results，拒绝计数以严格过滤快照为准，
            # 不再累加 stats2，避免 invalid_url/deduped/off_topic 等被双倍计数
        for k, v in stats.items():
            agg_stats[k] = agg_stats.get(k, 0) + v

        if len(candidates) < 2:
            return False  # 诚实跳过，不调模型

        candidates = candidates[: self.config.max_answers]
        for c in candidates:
            c.text = c.text[: self.config.answer_clip]

        if self._stage_left() <= 0:
            report.stop_reason = "quota_exhausted"
            return False

        # 合成＋结构校验最多两轮：Kimi 偶发引用越界/敷衍输出时给一次重写机会，
        # 仍受 deep 阶段配额与局部 deadline 约束，避免反复烧配额。
        validated = None
        for _ in range(2):
            if self._stage_left() <= 0 or time.monotonic() >= deadline:
                break
            article = self._synthesize(app, item, candidates, deadline)
            if article is None:
                continue
            cand = validate_and_renumber(article, len(candidates))
            if cand is not None and grounding_ok(
                    cand, candidates, given_text=item.get("title") or ""):
                validated = cand
                break
            self.log(f"深读：第 {item.get('rank')} 条结构/地面校验未过，重试合成")
        if validated is None:
            # 生成/校验失败要进退避（record_failure），避免每轮反复烧配额重试坏条目。
            raise RuntimeError("深读生成或结构/地面校验重试耗尽（引用越界、正文过短或疑似编造数据）")
        report.refs_dropped += validated["_dropped"]["refs"]
        report.sections_dropped += validated["_dropped"]["sections"]

        def _resynth(a: dict) -> dict | None:
            if self._stage_left() <= 0:
                return None
            rewritten = self._synthesize(app, item, candidates, deadline, compress=True, draft=a)
            if rewritten is None:
                return None
            revalidated = validate_and_renumber(rewritten, len(candidates))
            if revalidated is None:
                return None
            report.refs_dropped += revalidated["_dropped"]["refs"]
            report.sections_dropped += revalidated["_dropped"]["sections"]
            return revalidated

        finalized = enforce_length_budget(
            validated, _resynth, deadline, lambda: self._stage_left() > 0,
            hard_chars=self.config.hard_chars,
        )
        if finalized is None:
            return False

        remap = finalized.pop("_remap", {})
        finalized.pop("_dropped", None)
        sources = []
        for old_idx, new_idx in sorted(remap.items(), key=lambda kv: kv[1]):
            if 1 <= old_idx <= len(candidates):
                c = candidates[old_idx - 1]
                sources.append({"n": new_idx, "title": c.title or "知乎回答",
                                "url": c.url, "votes": c.votes, "author": c.author})

        deep_article = {
            "schema_version": 1,
            "title": finalized["title"],
            "lead": finalized["lead"],
            "sections": [{"heading": s["heading"], "body": s["body"], "refs": s["refs"]}
                         for s in finalized["sections"]],
            "boundary": finalized["boundary"],
            "sources": sources,
            "answer_count": len(candidates),
            "generated_at": app.now_str() if hasattr(app, "now_str") else "",
            "source_mode": "search",
            "engine": "kimi",
            "model": self._kimi_model(app),
        }
        self._audit_log(item, queries, candidates, relax_used, remap, stats)
        self._write_back(app, item, deep_article)
        return True

    # ------------------------------------------------------------ 模型（Kimi）
    def _kimi_settings(self, app: Any) -> tuple[str, str, str]:
        """复用 deep_read 同款 MOONSHOT 配置（不碰 kimi_audit.py）。"""
        base = (getattr(app, "MOONSHOT_BASE_URL", None)
                or os.environ.get("MOONSHOT_BASE_URL", "https://api.moonshot.cn/v1")).rstrip("/")
        model = (getattr(app, "MOONSHOT_MODEL", None)
                 or os.environ.get("MOONSHOT_MODEL", "kimi-k3.1-pro"))
        key = (getattr(app, "MOONSHOT_API_KEY", None)
               or os.environ.get("MOONSHOT_API_KEY", "")).strip()
        return base, model, key

    def _kimi_model(self, app: Any) -> str:
        return self._kimi_settings(app)[1]

    def _kimi_chat(self, app: Any, prompt: str, deadline: float) -> str | None:
        """走 Kimi（MOONSHOT）OpenAI 兼容端点写文。每次 HTTP 尝试前计 kimi 配额，
        局部 deadline + 429/5xx 有界退避；底层复用 app._chat，不改 kimi_audit.py。"""
        base, model, key = self._kimi_settings(app)
        if not key:
            self.log("深读：MOONSHOT_API_KEY 未配置，跳过 Kimi 写文")
            return None
        url = base + "/chat/completions"
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        payload = {"model": model,
                   "messages": [{"role": "user", "content": prompt}],
                   "stream": False}
        # 写文是受约束的结构化任务，关闭思考链大幅提速（kimi-k3.1-pro 实测支持）。
        if self.config.kimi_disable_thinking:
            payload["thinking"] = {"type": "disabled"}
        attempts = max(1, self.config.retry_times)
        if getattr(self, "_provider_suspended", False):
            return None
        for attempt in range(1, attempts + 1):
            if time.monotonic() >= deadline or self._stage_left() <= 0:
                return None
            with self._stage_ctx():
                ledger = getattr(app, "_QUOTA", None)
                if ledger is not None and not ledger.attempt("kimi"):
                    return None
                try:
                    # 超时按剩余 deadline 钳位，避免轮尾一笔把整轮拖过 budget_seconds
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    timeout = max(10, min(self.config.kimi_timeout, int(remaining)))
                    return app._chat(url, headers, payload, "深读生成(Kimi)",
                                     timeout=timeout)
                except Exception as exc:
                    msg = str(exc)
                    low = msg.lower()
                    # 组织级停用/余额不足属于"重试必败"：不重试、不烧预算，
                    # 置熔断标志让本轮后续话题直接跳过（stop_reason=provider_suspended）。
                    if "suspended" in low or "insufficient balance" in low:
                        self._provider_suspended = True
                        self.log(f"深读：Kimi 提供方停用/欠费，熔断本轮剩余调用：{exc}")
                        return None
                    transient = ("429" in msg or "timeout" in msg.lower()
                                 or "timed out" in msg.lower()
                                 or any(code in msg for code in ("500", "502", "503", "504")))
                    if not transient or attempt >= attempts:
                        self.log(f"深读：Kimi 调用失败（已达重试上限）：{exc}")
                        return None
                    wait = min(60, 5 * (2 ** (attempt - 1)))
                    if time.monotonic() + wait >= deadline:
                        return None
                    time.sleep(wait)
        return None

    def _synthesize(self, app: Any, item: dict, candidates: list[Candidate],
                    deadline: float, *, compress: bool = False,
                    draft: dict | None = None) -> dict | None:
        prompt = self._build_prompt(item, candidates, compress=compress, draft=draft)
        text = self._kimi_chat(app, prompt, deadline)
        if text is None:
            return None
        try:
            parsed = app.extract_json(text)
        except Exception as exc:
            self.log(f"深读：Kimi 输出解析失败：{exc}")
            return None
        return parsed if isinstance(parsed, dict) else None

    def _build_prompt(self, item: dict, candidates: list[Candidate],
                      *, compress: bool = False, draft: dict | None = None) -> str:
        lines = [
            "你是「热榜深潜」的深读编辑。下面是知乎热榜问题的高赞回答摘要素材，已编号。",
            f"问题：{item.get('title')}",
            "请综合素材写一篇结构化深读文章。",
            "",
            "【回答素材】",
        ]
        for i, c in enumerate(candidates, start=1):
            lines.append(f"[{i}]（赞同 {c.votes}）{c.text}")
        lines += [
            "",
            "硬性要求：",
            "- 每个论断必须标注来源编号 [n]，编号必须真实存在于上面素材中，不得编造新编号",
            f"- refs 为整数数组，编号取值 1 到 {len(candidates)}，须与上面素材编号一一对应",
            "- 不得编造素材中没有的观点、数据、人名；材料不足处如实留白",
            "- 素材是搜索摘要而非全文，不得假装读过全文、不得引用摘要之外的细节",
            "- 存在对立观点时两派都要呈现；某观点只有一条支持时如实写「有答主认为」",
            "- 只输出一个 JSON 对象，不要 markdown 代码块，不要输出任何 URL",
            "",
            'JSON 结构：{"title":"≤30字","lead":"80-120字导语",'
            '"sections":[{"heading":"≤20字","body":"180-230字，含[n]编号","refs":[1,2]}],'
            '"boundary":"100-130字核心分歧与待补拼图"}',
            "sections 取 2-3 个；全文总字数目标 750-920 字，严禁超过 1000 字。",
        ]
        if compress:
            lines.append("本次为精简重写：保留全部已绑定编号的核心论据，压缩到 850 字以内。")
            if draft:
                lines.append("【初稿结构（须保留其论据与编号绑定，仅压缩措辞）】")
                for s in draft.get("sections", []):
                    lines.append(f"- {s.get('heading', '')}（refs {s.get('refs', [])}）："
                                 f"{str(s.get('body', ''))[:120]}")
        return "\n".join(lines)

    # ------------------------------------------------------------ 旁路审计档案
    def _audit_log(self, item: dict, queries: list, candidates: list,
                   relax_used: bool, remap: dict, stats: dict) -> None:
        """只增 JSONL 审计档案（不进 PostgreSQL、不膨胀公开 data.js），记录入模 300 字摘要、
        查询词、放宽标志与编号重排，供事后复盘疑似幻觉。任何失败绝不影响发布。"""
        try:
            audit_dir = self.data_dir / "deep_article_audit"
            audit_dir.mkdir(parents=True, exist_ok=True)
            path = audit_dir / f"{self.app.today_str()}.jsonl"
            rec = {
                "question_url": item.get("question_url"),
                "title": item.get("title"),
                "queries": queries,
                "relax_used": relax_used,
                "remap": remap,
                "filter_stats": stats,
                "candidates_300": [
                    {"n": i, "url": c.url, "votes": c.votes, "snippet": c.text[:300]}
                    for i, c in enumerate(candidates, start=1)
                ],
                "logged_at": self.app.now_str() if hasattr(self.app, "now_str") else "",
            }
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ------------------------------------------------------------ 写回
    def _write_back(self, app: Any, item: dict, deep_article: dict) -> None:
        """重读最新缓存 → 防退化合并 → 原子写回（恢复 mtime + 失效内存镜像）。"""
        try:
            path = app.cache_path()
            current = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(current, dict) or current.get("provenance") == "curated":
            return
        key_url = item.get("question_url")
        key_title = item.get("title")
        matched = False
        for it in current.get("items", []):
            if not isinstance(it, dict):
                continue
            if (key_url and it.get("question_url") == key_url) or (
                    not key_url and it.get("title") == key_title):
                old = it.get("deep_article")
                if isinstance(old, dict) and _deep_quality(old) > _deep_quality(deep_article):
                    return  # 防退化：综合（来源数, 正文长度）判据，新版更弱则保留旧版
                it["deep_article"] = deep_article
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
            try:
                os.utime(path, ns=stamp)
            except OSError:
                pass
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


# ---------------------------------------------------------------------------
# 对外安装入口
# ---------------------------------------------------------------------------

class Integration:
    """可观测、可手动触发、可后台周期跑的深读文章对象。"""

    def __init__(self, scheduler: DeepArticleScheduler | None, config: DeepArticleConfig,
                 data_dir: Path, log: Callable[[str], None]):
        self._scheduler = scheduler
        self.config = config
        self._log = log
        self.lock_path = Path(data_dir) / RUN_LOCK_NAME
        self._run_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def health(self) -> dict:
        if self._scheduler is None:
            return {"enabled": self.config.enabled, "published": 0, "skipped": 0,
                    "failed": 0, "refs_dropped": 0, "calls_today": 0, "filter_stats": {},
                    "stop_reason": "disabled"}
        return self._scheduler.health()

    def run_once(self) -> DeepArticleReport | None:
        """手动/离线/周期执行一轮；跨进程 + 跨线程双重互斥，绝不重复烧配额。"""
        if self._scheduler is None:
            return None
        with _process_lock(self.lock_path, stale_seconds=600) as acquired:
            if not acquired:
                self._log("深读：另一进程/线程正在跑，本轮安静跳过")
                return None
            with self._run_lock:
                return self._scheduler.run_once()

    def start_background(self) -> threading.Thread | None:
        if self._scheduler is None or self.config.read_only or self._thread is not None:
            return None

        def loop() -> None:
            while not self._stop.wait(self.config.interval_seconds):
                try:
                    self.run_once()
                except Exception as exc:
                    self._log(f"深读：后台周期执行异常（下轮重试）：{exc}")

        self._thread = threading.Thread(target=loop, daemon=True, name="deep-article")
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        self._stop.set()


def install(app: Any) -> Integration:
    config = default_config()
    data_dir = Path(getattr(app, "DATA_DIR", Path("data")))
    log = getattr(app, "_log", print)
    if not config.enabled:
        return Integration(None, config, data_dir, log)
    scheduler = DeepArticleScheduler(app, config, data_dir, log)
    integration = Integration(scheduler, config, data_dir, log)
    # READ_ONLY_WEB=1 只抑制 Web 后台线程；离线任务 run_once 照常可用（生产路径）
    if not config.read_only:
        integration.start_background()
    return integration