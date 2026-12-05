"""自动富化调度器：与全量重生成解耦，按缺字段增量补采并原子合并回缓存。

设计目标见同目录《后端设计_自动富化与配额管理_2026-12-04.md》。

核心不变量：
  1. 富化不再依赖 build_brief() 全量重生成，缓存已存在时也能独立补采；
  2. 只补缺失字段，绝不覆盖已有值、绝不重建整份简报；
  3. 合并后字段覆盖分必须变好才写回，避免用空结果顶掉已有内容；
  4. 同一条目失败按指数退避，避免「每 15 分钟重试同一条」把配额烧光；
  5. 单条失败只影响该条，配额/预算不足时整轮干净停止并给出 stop_reason。
"""
from __future__ import annotations

import json
import tempfile
import os
import threading
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable

from .quota_ledger import QuotaLedger

# 富化 pass 可产出的字段（与 app.py::_enrich_item / _sanitize_enrichment 对齐）
ENRICH_FIELDS: tuple[str, ...] = ("punch", "lou", "vote", "quotes")

# 与 app.py::_COVERAGE_WEIGHTS 完全一致，保证防劣化判定口径不变。
COVERAGE_WEIGHTS: tuple[tuple[str, int], ...] = (
    ("punch", 2), ("vote", 1), ("quotes", 1), ("lou", 1),
    ("crosscheck", 2), ("cross_platform", 1), ("kanshan", 1),
)

NO_BACKGROUND = "暂无可靠背景材料"
NO_BACKGROUNDS = frozenset((NO_BACKGROUND, "暂无解读。"))


def coverage(data: dict[str, Any]) -> int:
    """字段覆盖分：与 app.py::_field_coverage 同口径。"""
    score = 0
    for item in (data or {}).get("items", []) or []:
        if not isinstance(item, dict):
            continue
        for name, weight in COVERAGE_WEIGHTS:
            if item.get(name):
                score += weight
    return score


def item_key(item: dict[str, Any], index: int) -> str:
    """条目稳定标识：优先问题 URL，退回 rank/title。"""
    url = str(item.get("question_url") or item.get("url") or "").strip()
    if url:
        return url
    return f"rank:{item.get('rank', index + 1)}:{str(item.get('title') or '')[:40]}"


def missing_fields(item: dict[str, Any]) -> tuple[list[str], bool]:
    """返回 (缺失字段名列表, 是否需要站队素材)。与 _enrich_item 的 need 判断一致。"""
    sides = item.get("sides") or []
    want_vote = item.get("type") == "dispute" and len(sides) == 2
    missing: list[str] = []
    if not item.get("punch"):
        missing.append("punch")
    if not item.get("lou"):
        missing.append("lou")
    if want_vote and not item.get("vote"):
        missing.append("vote")
    if want_vote and len(item.get("quotes") or []) != 2:
        missing.append("quotes")
    return missing, want_vote


def priority(item: dict[str, Any], index: int) -> tuple:
    """排序键（越大越先处理）：需站队 > 有背景 > 缺字段多 > 排名靠前。"""
    missing, want_vote = missing_fields(item)
    has_bg = item.get("background") not in (None, "", NO_BACKGROUND)
    return (
        int(want_vote), int(has_bg), len(missing),
        -int(item.get("rank", index + 1) or index + 1),
    )


def merge_updates(data: dict[str, Any], updates: dict[str, dict[str, Any]]) -> int:
    """字段级增量合并，只补缺失，返回新增字段数。绝不覆盖已有值。"""
    items = (data or {}).get("items") or []
    by_key = {item_key(it, i): it for i, it in enumerate(items)
              if isinstance(it, dict)}
    added = 0
    for key, fields in updates.items():
        target = by_key.get(key)
        if target is None or not isinstance(fields, dict):
            continue
        for name in ENRICH_FIELDS:
            value = fields.get(name)
            if not value:
                continue
            current = target.get(name)
            if name == "quotes" and isinstance(value, list) and isinstance(current, list):
                # quotes 必须恰好 2 条：现有不足时才用更完整的替换（补全而非覆盖）。
                if len(current) < 2 and len(value) >= 2:
                    target[name] = value
                    added += 1
                continue
            if not current:
                target[name] = value
                added += 1
    return added


@dataclass
class EnrichmentConfig:
    max_items_per_run: int = 4          # 单轮最多处理条目数
    max_calls_per_run: int = 8          # 单轮最多直答调用数
    deadline_seconds: float = 90.0      # 单轮墙钟预算
    base_backoff_seconds: float = 300.0   # 首次失败 5 分钟
    max_backoff_seconds: float = 3600.0   # 退避封顶 1 小时
    max_attempts_per_item: int = 3      # 当日单条最多尝试次数
    reserve_after: int = 15             # 为后续刷新/核验保留的直答次数
    quota_stage: str = "enrich"
    resource: str = "zhida"
    # "reserve"     : 调度器自己 reserve/commit，call_fn 不再计数（独立调用/测试用）
    # "passthrough" : 调度器只用 plan() 做准入检查，实际计数由 app.py 的
    #                 _chat_with_retry -> _QUOTA.attempt() 完成（接入 app.py 必须用此模式，
    #                 否则一次调用会被预扣 + attempt 双重计数）
    quota_mode: str = "reserve"

    def backoff_for(self, attempts: int) -> float:
        return min(
            self.max_backoff_seconds,
            self.base_backoff_seconds * (2 ** max(0, attempts - 1)),
        )


@dataclass
class EnrichmentReport:
    date: str
    scanned: int = 0
    needed: int = 0
    blocked_by_backoff: int = 0
    attempted: int = 0
    succeeded: int = 0
    fields_added: int = 0
    quota_calls: int = 0
    coverage_before: int = 0
    coverage_after: int = 0
    written_back: bool = False
    stop_reason: str = "completed"
    next_run_at: float | None = None
    items: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class EnrichmentScheduler:
    """自动富化调度器。

    :param ledger: QuotaLedger 实例
    :param state_path: 富化状态文件（按日幂等/退避记录）
    :param call_fn: 单条富化调用 (item, want_vote, missing) -> dict
    :param reader: () -> 当前缓存 dict（None 表示无缓存）
    :param writer: (data) -> None，原子写回缓存
    :param now_fn: 可注入时钟，便于测试
    :param day_fn: 可注入日期，便于测试
    """

    def __init__(
        self,
        ledger: QuotaLedger,
        state_path: str | Path,
        call_fn: Callable[[dict[str, Any], bool, list[str]], dict[str, Any]],
        reader: Callable[[], dict[str, Any] | None],
        writer: Callable[[dict[str, Any]], None],
        config: EnrichmentConfig | None = None,
        now_fn: Callable[[], float] | None = None,
        day_fn: Callable[[], str] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.ledger = ledger
        self.state_path = Path(state_path)
        self.call_fn = call_fn
        self.reader = reader
        self.writer = writer
        self.config = config or EnrichmentConfig()
        self._now = now_fn or time.time
        self._day = day_fn or (lambda: time.strftime("%Y-%m-%d"))
        self._log = log or (lambda msg: None)
        self._local_lock = threading.RLock()

    # ------------------------------------------------------------- 状态
    def _blank_state(self, day: str) -> dict[str, Any]:
        return {"date": day, "items": {}}

    def _read_state(self, day: str) -> dict[str, Any]:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return self._blank_state(day)
        if not isinstance(raw, dict) or raw.get("date") != day:
            return self._blank_state(day)
        if not isinstance(raw.get("items"), dict):
            raw["items"] = {}
        return raw

    def _write_state(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.state_path.parent,
                prefix=f".{self.state_path.name}.", suffix=".tmp", delete=False,
            ) as fh:
                tmp = fh.name
                json.dump(state, fh, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, self.state_path)
        except Exception:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            raise

    @staticmethod
    def _slot(state: dict[str, Any], key: str) -> dict[str, Any]:
        return state["items"].setdefault(
            key, {"attempts": 0, "last": 0.0, "next": 0.0,
                  "error": "", "done": False}
        )

    # ------------------------------------------------------------- 扫描
    def scan(self, data: dict[str, Any] | None,
             state: dict[str, Any] | None = None):
        """返回 (待处理条目列表, 统计)。

        每个元素为 (index, item, key, missing, want_vote, slot)
        """
        if not isinstance(data, dict):
            return [], {"scanned": 0, "needed": 0, "blocked_by_backoff": 0}
        items = data.get("items") or []
        state = state if state is not None else self._read_state(self._day())
        now = self._now()
        pending: list[tuple[int, dict[str, Any], str, list[str], bool, dict]] = []
        needed = 0
        blocked = 0
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            if item.get("background") in NO_BACKGROUNDS:
                # 主体分析尚处降级态，不能凭空为缺失材料编写互动文案。
                continue
            missing, want_vote = missing_fields(item)
            if not missing:
                continue
            needed += 1
            key = item_key(item, i)
            slot = self._slot(state, key)
            if slot.get("done") or int(slot.get("attempts", 0)) >= self.config.max_attempts_per_item:
                continue
            if float(slot.get("next", 0)) > now:
                blocked += 1
                continue
            pending.append((i, item, key, missing, want_vote, slot))
        pending.sort(key=lambda row: priority(row[1], row[0]), reverse=True)
        return pending, {
            "scanned": len([it for it in items if isinstance(it, dict)]),
            "needed": needed,
            "blocked_by_backoff": blocked,
        }

    # ------------------------------------------------------------- 执行
    def run_once(self, data: dict[str, Any] | None = None) -> EnrichmentReport:
        """执行一轮补富化。零缓存 / 无待办 / 熔断时静默返回，不抛异常给调用方。"""
        # 整个周期标记阶段：passthrough 下 app.py 的 _QUOTA.attempt() 与
        # record_outcome() 都会经 contextvar 归入本阶段，产出回执不会错记到 main。
        with self._local_lock, self.ledger.stage(self.config.quota_stage):
            day = self._day()
            now = self._now()
            report = EnrichmentReport(date=day)
            if data is None:
                try:
                    data = self.reader()
                except Exception as exc:
                    report.stop_reason = f"reader_error: {exc}"
                    return report
            if not isinstance(data, dict) or not (data.get("items") or []):
                report.stop_reason = "no_cache"
                return report

            state = self._read_state(day)
            pending, stats = self.scan(data, state)
            report.scanned = stats["scanned"]
            report.needed = stats["needed"]
            report.blocked_by_backoff = stats["blocked_by_backoff"]
            report.coverage_before = coverage(data)
            if not pending:
                report.stop_reason = "nothing_to_do"
                report.coverage_after = report.coverage_before
                report.next_run_at = self._next_due(state)
                return report

            # 全局退避：配额阶段的熔断（如连续 429）优先于逐条退避。
            global_backoff = self.ledger.backoff_remaining(
                self.config.resource, self.config.quota_stage
            )
            if global_backoff > 0:
                report.stop_reason = "quota_backoff"
                report.coverage_after = report.coverage_before
                report.next_run_at = now + global_backoff
                return report

            deadline = now + self.config.deadline_seconds
            updates: dict[str, dict[str, Any]] = {}
            for index, item, key, missing, want_vote, slot in pending:
                if report.attempted >= self.config.max_items_per_run:
                    report.stop_reason = "item_limit"
                    break
                if report.quota_calls >= self.config.max_calls_per_run:
                    report.stop_reason = "call_limit"
                    break
                if self._now() >= deadline:
                    report.stop_reason = "deadline"
                    break

                if self.config.quota_mode == "passthrough":
                    # 只做无副作用的准入检查；真正计数发生在 call_fn 内部的
                    # _chat_with_retry -> _QUOTA.attempt()，避免一笔调用扣两次。
                    granted = self.ledger.plan(
                        self.config.resource, self.config.quota_stage,
                        1, self.config.reserve_after,
                    )
                    reservation = None
                    if granted <= 0:
                        report.stop_reason = "quota_exhausted"
                        break
                else:
                    reservation = self.ledger.reserve(
                        self.config.resource,
                        self.config.quota_stage,
                        n=1,
                        reserve_after=self.config.reserve_after,
                    )
                    if reservation is None:
                        report.stop_reason = "quota_exhausted"
                        break

                report.attempted += 1
                report.quota_calls += 1
                slot["attempts"] = int(slot.get("attempts", 0)) + 1
                slot["last"] = self._now()
                try:
                    produced = self.call_fn(item, want_vote, missing) or {}
                    usable = {k: v for k, v in produced.items()
                              if k in ENRICH_FIELDS and v}
                    if usable:
                        updates[key] = usable
                        report.succeeded += 1
                        slot["error"] = ""
                        still_missing, still_vote = missing_fields(
                            {**item, **{k: v for k, v in usable.items()
                                        if not item.get(k)}}
                        )
                        if not still_missing:
                            slot["done"] = True
                            slot["next"] = 0.0
                        else:
                            # 部分成功：短退避后补剩余字段。
                            slot["next"] = self._now() + min(
                                self.config.max_backoff_seconds,
                                self.config.base_backoff_seconds,
                            )
                        if reservation is not None:
                            reservation.commit(delivered=True, ok=True,
                                               produced=len(usable))
                        else:
                            self.ledger.record_outcome(
                                self.config.resource, self.config.quota_stage,
                                ok=True, produced=len(usable),
                            )
                        report.items.append({
                            "key": key, "ok": True, "fields": sorted(usable),
                        })
                    else:
                        # 调用成功但没给出任何可用字段：按失败退避，避免空转烧配额。
                        self._apply_failure(slot, "empty_output", reservation, report, key)
                except Exception as exc:
                    self._apply_failure(slot, str(exc)[:160], reservation, report, key)

            # 字段级合并 + 防劣化：只补缺失，覆盖分必须变好才写回。
            if updates:
                added = merge_updates(data, updates)
                report.fields_added = added
                report.coverage_after = coverage(data)
                if added and report.coverage_after > report.coverage_before:
                    try:
                        self.writer(data)
                        report.written_back = True
                    except Exception as exc:
                        report.stop_reason = f"writer_error: {exc}"
                elif added:
                    report.stop_reason = "coverage_not_improved"
            else:
                report.coverage_after = report.coverage_before

            try:
                self._write_state(state)
            except Exception as exc:
                self._log(f"富化状态落盘失败（不影响本轮结果）：{exc}")
            report.next_run_at = self._next_due(state)
            return report

    def _apply_failure(self, slot: dict[str, Any], error: str,
                       reservation: Any, report: EnrichmentReport,
                       key: str) -> None:
        slot["error"] = error
        attempts = int(slot.get("attempts", 0))
        wait = self.config.backoff_for(attempts)
        slot["next"] = self._now() + wait
        if attempts >= self.config.max_attempts_per_item:
            slot["done"] = True
        if reservation is not None:
            reservation.commit(delivered=True, ok=False)
        else:
            # passthrough：额度已由 app.py 的 attempt() 计数，这里只补失败回执。
            self.ledger.record_outcome(
                self.config.resource, self.config.quota_stage,
                ok=False, produced=0,
            )
        # 连续失败达到 2 次：给整个阶段加全局熔断，避免逐条继续烧配额。
        if attempts >= 2:
            self.ledger.set_backoff(
                self.config.resource, self.config.quota_stage,
                wait, reason=error,
            )
        report.items.append({"key": key, "ok": False, "error": error,
                             "retry_in_sec": int(wait)})
        self._log(f"富化失败（{error}），退避 {int(wait)} 秒：{key[:60]}")

    def _next_due(self, state: dict[str, Any]) -> float | None:
        now = self._now()
        due = [float(rec.get("next", 0)) for rec in state["items"].values()
               if not rec.get("done") and float(rec.get("next", 0)) > now]
        return min(due) if due else None

    # --------------------------------------------------------- 可观测
    def pending_summary(self) -> dict[str, Any]:
        """供 /healthz 使用：只读，不触发任何调用。"""
        try:
            data = self.reader()
        except Exception:
            data = None
        state = self._read_state(self._day())
        pending, stats = self.scan(data, state)
        return {
            **stats,
            "runnable": len(pending),
            "next_run_at": self._next_due(state),
            "global_backoff_remaining": self.ledger.backoff_remaining(
                self.config.resource, self.config.quota_stage
            ),
        }
