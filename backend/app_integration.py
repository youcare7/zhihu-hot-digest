"""app.py 接入胶水层：把 QuotaLedger + EnrichmentScheduler 真正接进生产后端。

设计原则（重要）：
  * **不 import app.py**，全部依赖注入。避免循环导入、启动副作用，也便于测试。
  * **不重复造富化逻辑**：prompt / 清洗 / 直答链路全部复用 app.py 现有函数。
  * **不双重计数**：调度器走 ``passthrough`` 模式，只做 ``plan()`` 准入检查；
    实际扣费仍由 ``_chat_with_retry -> _QUOTA.attempt()`` 完成，一次调用只计一次。
  * **不碰全量重生成**：富化直接对当日缓存做字段级增量合并写回，
    绕开 ``_background_refresh()`` 的整份防劣化比较（这正是线上死锁的根因）。

接入方式（app.py 末尾、``if __name__ == "__main__":`` 之前，两行）：
    import sys
    from backend.app_integration import install
    _ENRICH = install(sys.modules[__name__])

依赖：把本 ``backend/`` 目录放到仓库根目录即可（与 app.py 同级）。
"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from .quota_ledger import QuotaLedger
from .enrichment_scheduler import (
    ENRICH_FIELDS, EnrichmentConfig, EnrichmentScheduler,
)

DEFAULT_INTERVAL_SECONDS = 600      # 后台补富化周期（10 分钟）
LEGACY_COUNTERS_NAME = "quota_counters.json"
LEDGER_NAME = "quota_ledger.json"
STATE_NAME = "enrichment_state.json"
RUN_LOCK_NAME = "enrichment_run.lock"


@contextmanager
def _process_lock(path: Path, timeout: float = 5.0,
                  stale_seconds: float = 180.0):
    """跨进程互斥（独立锁文件，不与配额账本锁竞争，避免嵌套死锁）。

    用 O_EXCL 原子创建 + 过期回收，纯标准库、POSIX/Windows 通用。
    拿不到锁时 yield False 让调用方安静跳过本轮，绝不抛给请求线程。
    """
    path.parent.mkdir(parents=True, exist_ok=True)  # 冷目录先建父目录，避免 O_CREAT 抛 FileNotFoundError
    deadline = time.time() + timeout
    while True:
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            try:
                os.write(fd, str(os.getpid()).encode("ascii"))
            finally:
                os.close(fd)
            break
        except (FileExistsError, PermissionError):
            # Windows 在另一个线程刚创建/关闭 O_EXCL 文件时也可能返回 EACCES；
            # 与 EEXIST 一样视为锁竞争， bounded wait 后跳过本轮，不影响请求线程。
            try:
                if time.time() - os.path.getmtime(path) > stale_seconds:
                    os.unlink(path)
                    continue
            except OSError:
                pass
            if time.time() >= deadline:
                yield False
                return
            time.sleep(0.02)
    try:
        yield True
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def default_config() -> EnrichmentConfig:
    """全部可调，默认值针对线上「80 次/日、已用 42、富化只落 1 条」调过。"""
    return EnrichmentConfig(
        max_items_per_run=_env_int("ENRICH_MAX_ITEMS_PER_RUN", 4),
        max_calls_per_run=_env_int("ENRICH_MAX_CALLS_PER_RUN", 8),
        deadline_seconds=_env_float("ENRICH_DEADLINE_SECONDS", 90.0),
        base_backoff_seconds=_env_float("ENRICH_BACKOFF_BASE", 300.0),
        max_backoff_seconds=_env_float("ENRICH_BACKOFF_MAX", 3600.0),
        max_attempts_per_item=_env_int("ENRICH_MAX_ATTEMPTS", 3),
        # 硬底线：无论富化多想要额度，都必须给后续刷新/核验留 15 次。
        reserve_after=max(15, _env_int("ENRICH_QUOTA_RESERVE", 15)),
        quota_stage="enrich",
        resource="zhida",
        quota_mode="passthrough",
    )


def _build_ledger(app: Any, data_dir: Path, log: Callable[[str], None]) -> QuotaLedger:
    stage_budgets = {
        "zhida": {
            "main": int(getattr(app, "ZHIDA_MAIN_BUDGET", 45)),
            "enrich": int(getattr(app, "ZHIDA_ENRICH_BUDGET", 25)),
            "crosscheck": int(getattr(app, "ZHIDA_CROSSCHECK_BUDGET", 15)),
            "gap_link": 0,
        },
        # 深读文章写文走 Kimi，deep 阶段计 kimi 资源（与 deep_read 审核共享 kimi 日配额）
        "kimi": {
            "deep": int(getattr(app, "KIMI_DEEP_BUDGET", 25)),
            "history": int(getattr(app, "KIMI_HISTORY_BUDGET", 10)),
        },
        # 历史脉络时间轴只烧搜索配额，独立 history 阶段，fail-closed 不挤占 main/enrich
        "search": {
            "history": int(getattr(app, "HISTORY_SEARCH_BUDGET", 40)),
        },
    }
    ledger = QuotaLedger(
        path=data_dir / LEDGER_NAME,
        limits=dict(app.QUOTA_LIMITS),
        stage_budgets=stage_budgets,
        disabled=bool(getattr(app, "QUOTA_GUARD_DISABLED", False)),
        day_fn=app.today_str,
        allow_borrow=True,
    )
    # 平滑迁移：旧 QuotaGuard 的 quota_counters.json 当日计数不能因为换账本白送。
    legacy = data_dir / LEGACY_COUNTERS_NAME
    if not ledger.path.exists() and legacy.exists():
        try:
            raw = json.loads(legacy.read_text(encoding="utf-8"))
            n = ledger.import_counts(raw.get("counts") or {}, day=raw.get("date"))
            if n:
                log(f"配额账本：已从 {LEGACY_COUNTERS_NAME} 迁移 {n} 项当日计数")
        except Exception as exc:
            log(f"配额账本：旧计数迁移失败（忽略，不阻断启动）：{exc}")
    return ledger


def _make_reader(app: Any):
    """读当日缓存。人工整理快照（provenance=curated）不参与自动补富化。"""
    def reader() -> dict[str, Any] | None:
        data = app.load_today_cache()
        if not isinstance(data, dict):
            return None
        try:
            if app._is_enriched(data):
                return None
        except Exception:
            pass
        return data
    return reader


def _make_writer(app: Any, log: Callable[[str], None]):
    """字段级合并结果的原子写回。

    三个必须做的事：
      1. 用 app.atomic_write_json，保持与其它写入路径一致；
      2. **恢复 mtime**：补富化不该重置缓存年龄、打乱全量刷新节奏；
      3. **失效内存缓存**：否则 load_today_cache() 会继续返回写回前的旧对象。
    """
    def writer(data: dict[str, Any]) -> None:
        path = app.cache_path()
        stamp = None
        try:
            st = path.stat()
            stamp = (st.st_atime_ns, st.st_mtime_ns)
        except OSError:
            pass
        app.atomic_write_json(path, data)
        if stamp is not None:
            try:
                os.utime(path, ns=stamp)
            except OSError:
                pass
        try:
            with app._STATE_LOCK:
                app._BRIEF_CACHE_KEY = None
                app._BRIEF_CACHE_DATA = None
        except Exception as exc:
            log(f"补富化：内存缓存失效失败（下次读可能短暂用旧值）：{exc}")
        log("补富化：字段级增量已写回当日缓存（mtime 不变）")
    return writer


def _make_call_fn(app: Any, log: Callable[[str], None]):
    """单条补富化：复用 app.py 的 prompt / 直答 / 清洗，返回新增字段 dict。

    这里刻意**不**调用 ``_enrich_item()``：它内部自带 2 次重试并原地改 item，
    会绕过调度器的退避与字段级合并。本函数一次调用 = 一次直答链路，
    坏 JSON / 网络异常直接抛给调度器做指数退避。
    """
    def call_fn(item: dict[str, Any], want_vote: bool,
                missing: list[str]) -> dict[str, Any]:
        messages = [{
            "role": "user",
            "content": app._build_enrich_prompt(item, want_vote),
        }]
        text = app._chat_with_retry(
            app.ZHIHU_BASE + "/v1/chat/completions",
            app.zhihu_headers(),
            {"model": app.ZHIDA_MODEL, "messages": messages, "stream": False},
            "独立补富化",
        )
        raw = app._sanitize_enrichment(app.extract_json(text), item)
        produced = {k: v for k, v in (raw or {}).items()
                    if k in ENRICH_FIELDS and v}
        # 只回传真正缺的字段，避免「已有 punch 却被新值顶掉」。
        return {k: v for k, v in produced.items()
                if k in missing or k == "quotes"}
    return call_fn


class Integration:
    """一组可观测、可手动触发、可后台自动跑的富化 + 配额对象。"""

    def __init__(self, app: Any, ledger: QuotaLedger,
                 scheduler: EnrichmentScheduler, config: EnrichmentConfig,
                 log: Callable[[str], None], interval_seconds: int,
                 enabled: bool = True) -> None:
        self.app = app
        self.ledger = ledger
        self.scheduler = scheduler
        self.config = config
        self.log = log
        self.enabled = bool(enabled)
        self.interval_seconds = max(30, int(interval_seconds))
        self.lock_path = Path(app.DATA_DIR) / RUN_LOCK_NAME
        self._run_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_report: Any = None
        # 哨兵用 -inf：maybe_trigger 以 time.monotonic() 计限频，而单调时钟基数
        # 在新启动的 CI runner 上可能 < interval，若初值 0.0 会把首次触发误吞。
        self._last_trigger = float("-inf")
        self._trigger_lock = threading.Lock()

    # ------------------------------------------------------------ 执行
    def run_once(self):
        """手动/定时执行一轮；跨进程 + 跨线程双重互斥，绝不重复烧配额。"""
        if not self.enabled:
            return None
        with _process_lock(self.lock_path) as acquired:
            if not acquired:
                self.log("补富化：另一进程/线程正在跑，本轮安静跳过")
                return None
            with self._run_lock:
                report = self.scheduler.run_once()
                self._last_report = report
        self.log(
            f"独立补富化：{report.stop_reason} | 扫描 {report.scanned} "
            f"待补 {report.needed} 尝试 {report.attempted} 成功 {report.succeeded} "
            f"新增字段 {report.fields_added} 覆盖分 {report.coverage_before}"
            f"→{report.coverage_after} 写回={report.written_back}"
        )
        return report

    def run_offline(self, max_rounds: int = 3) -> dict[str, Any]:
        """离线任务内同步补富化；每轮仍受条目、调用、时间与配额边界约束。"""
        if not self.enabled:
            return {"enabled": False, "stop_reason": "disabled", "rounds": []}
        reports = []
        for _ in range(max(1, min(3, int(max_rounds)))):
            try:
                report = self.run_once()
            except Exception as exc:
                self.log(f"离线补富化停止：{exc}")
                break
            if report is None:
                break
            reports.append(report.to_dict())
            reason = report.stop_reason
            if reason != "item_limit" or report.attempted == 0:
                break
        attempted = sum(int(r.get("attempted", 0)) for r in reports)
        succeeded = sum(int(r.get("succeeded", 0)) for r in reports)
        fields_added = sum(int(r.get("fields_added", 0)) for r in reports)
        return {
            "enabled": True,
            "stop_reason": reports[-1]["stop_reason"] if reports else "not_run",
            "rounds": reports,
            "attempted": attempted,
            "succeeded": succeeded,
            "fields_added": fields_added,
            "written_back": any(r.get("written_back") for r in reports),
            "coverage_before": reports[0].get("coverage_before", 0) if reports else 0,
            "coverage_after": reports[-1].get("coverage_after", 0) if reports else 0,
        }

    def maybe_trigger(self) -> bool:
        """请求路径惰性触发：限频 + 非阻塞 + 不抛异常给请求线程。"""
        now = time.monotonic()
        with self._trigger_lock:
            if now - self._last_trigger < self.interval_seconds:
                return False
            self._last_trigger = now
        try:
            threading.Thread(target=self._safe_run_once,
                             name="enrichment-once", daemon=True).start()
        except Exception as exc:
            self.log(f"补富化：惰性触发建线程失败（忽略）：{exc}")
            return False
        return True

    def _safe_run_once(self) -> None:
        try:
            self.run_once()
        except Exception as exc:
            self.log(f"补富化：后台轮次异常（已吞掉，不影响服务）：{exc}")

    # ------------------------------------------------------------ 调度
    def start_background(self) -> threading.Thread | None:
        """启动 daemon 周期线程。冷启动先等 30 秒，避开全量生成的配额窗口。"""
        if self._thread is not None and self._thread.is_alive():
            return self._thread

        def loop() -> None:
            if self._stop.wait(min(30.0, self.interval_seconds)):
                return
            while not self._stop.is_set():
                self._safe_run_once()
                self._stop.wait(self.interval_seconds)

        self._thread = threading.Thread(
            target=loop, name="enrichment-scheduler", daemon=True)
        self._thread.start()
        self.log(f"补富化后台线程已启动，周期 {self.interval_seconds} 秒")
        return self._thread

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------ 可观测
    def health(self) -> dict[str, Any]:
        """供 /healthz 使用：只读，不触发任何模型调用或写操作。"""
        snap = self.ledger.snapshot()
        zhida = snap["resources"].get("zhida", {})
        pending = self.scheduler.pending_summary()
        last = self._last_report.to_dict() if self._last_report else None
        return {
            "quota_ledger": {
                "date": snap["date"],
                "disabled": snap["disabled"],
                "zhida_used": zhida.get("used", 0),
                "zhida_limit": zhida.get("limit", 0),
                "zhida_remaining": zhida.get("remaining", 0),
                "zhida_pending_unsettled": zhida.get("pending", 0),
                "enrich_stage": zhida.get("stages", {}).get("enrich", {}),
                "backoff": snap["backoff"],
                "reserve_after": self.config.reserve_after,
            },
            "enrichment": {
                "scanned": pending.get("scanned", 0),
                "needed": pending.get("needed", 0),
                "runnable": pending.get("runnable", 0),
                "blocked_by_backoff": pending.get("blocked_by_backoff", 0),
                "global_backoff_remaining": pending.get(
                    "global_backoff_remaining", 0),
                "next_run_at": pending.get("next_run_at"),
                "enabled": self.enabled,
                "interval_seconds": self.interval_seconds,
                "background_alive": bool(
                    self._thread and self._thread.is_alive()),
                "last_run": last,
            },
        }


def install(app: Any, *, data_dir: str | Path | None = None,
            config: EnrichmentConfig | None = None,
            auto_start: bool = True,
            attach_get_brief: bool = True,
            interval_seconds: int | None = None,
            log: Callable[[str], None] | None = None) -> Integration:
    """一行接入。返回 Integration，可挂到模块全局供 /healthz 与运维调用。

    :param auto_start: 启动后台周期线程
    :param attach_get_brief: 包装 app.get_brief，请求路径限频惰性触发（双保险）
    """
    logfn = log or getattr(app, "_log", lambda msg: None)
    data_path = Path(data_dir) if data_dir else Path(app.DATA_DIR)
    cfg = config or default_config()
    if cfg.quota_mode != "passthrough":
        # 接 app.py 时强制 passthrough，否则一笔调用被扣两次。
        cfg = replace(cfg, quota_mode="passthrough")
    # 深读文章写文已改走 Kimi（kimi 资源），不再占用直答配额，富化无需为深读预留 zhida。
    enabled = os.environ.get("ENRICH_ENABLED", "1") == "1"
    read_only_web = os.environ.get("READ_ONLY_WEB", "").strip().lower() in ("1", "true", "yes", "on")

    ledger = _build_ledger(app, data_path, logfn)
    # ① 替换 _QUOTA：attempt/used/exhausted 签名与旧 QuotaGuard 完全一致。
    app._QUOTA = ledger

    scheduler = EnrichmentScheduler(
        ledger=ledger,
        state_path=data_path / STATE_NAME,
        call_fn=_make_call_fn(app, logfn),
        reader=_make_reader(app),
        writer=_make_writer(app, logfn),
        config=cfg,
        day_fn=app.today_str,
        log=logfn,
    )

    integration = Integration(
        app, ledger, scheduler, cfg, logfn,
        interval_seconds or _env_int("ENRICH_INTERVAL_SECONDS",
                                     DEFAULT_INTERVAL_SECONDS),
        enabled=enabled,
    )

    if attach_get_brief and enabled and not read_only_web and hasattr(app, "get_brief"):
        original = app.get_brief

        def wrapped_get_brief(*args, **kwargs):
            data = original(*args, **kwargs)
            integration.maybe_trigger()
            return data

        wrapped_get_brief.__name__ = "get_brief"
        app.get_brief = wrapped_get_brief

    if auto_start and enabled and not read_only_web:
        integration.start_background()
    return integration
