"""按日 / 按资源 / 按阶段的配额账本（纯标准库，跨进程安全）。

设计目标见同目录《后端设计_自动富化与配额管理_2026-12-04.md》。

与现有 app.py::QuotaGuard 的关系：
  * 提供 attempt() / used() / exhausted() 同签名兼容层，可直接替换 _QUOTA；
  * 额外提供 reserve() 预扣、commit() 结算、release() 归还、阶段预算、
    公共池借用、指数退避与结构化快照；
  * 保留「调用已发出即计数，失败/429/超时都计入」的安全语义，
    只有「决定不发请求」才允许归还。
"""
from __future__ import annotations

import contextvars
import json
import os
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

# 调用方可用 with ledger.stage("enrich"): 声明当前阶段；
# 未声明时 attempt() 自动归入当前 contextvar 的值。
_current_stage: contextvars.ContextVar[str] = contextvars.ContextVar(
    "quota_stage", default="main"
)

DEFAULT_LIMITS: dict[str, int] = {
    "hot_list": 100,
    "search": 2000,
    "zhida": 80,
    "model_alt": 500,
    "web_search": 0,
}

# 单次生成周期内的阶段软预算；总和应 <= 对应资源的日限额。
# 与 app.py 现有 ZHIDA_MAIN_BUDGET / ZHIDA_ENRICH_BUDGET /
# ZHIDA_CROSSCHECK_BUDGET 的 45/20/15 对齐，但允许「借用公共池」。
DEFAULT_STAGE_BUDGETS: dict[str, dict[str, int]] = {
    "zhida": {"main": 45, "enrich": 20, "crosscheck": 15, "gap_link": 0},
}


def _default_day() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _atomic_write_text(path: Path, content: str) -> None:
    """同目录唯一临时文件 + os.replace()，避免半截文件与固定 .tmp 冲突。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as fh:
            tmp_name = fh.name
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


@dataclass
class Reservation:
    """一次预扣的句柄。必须在请求结束后 commit() 或 release()。"""

    _ledger: "QuotaLedger"
    token: str
    kind: str
    stage: str
    granted: int

    def commit(self, *, delivered: bool = True, ok: bool = False,
               produced: int = 0) -> None:
        """结算。delivered=False 表示请求实际未发出，归还全部额度。"""
        self._ledger._settle(self.token, delivered=delivered, ok=ok,
                             produced=produced)

    def release(self) -> None:
        """请求未发出，全额归还。"""
        self.commit(delivered=False)

    def __enter__(self) -> "Reservation":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        # 异常路径下若未显式结算，按「已发出但失败」记账，不静默归还额度。
        if not self._ledger._is_settled(self.token):
            self.commit(delivered=True, ok=False)


class QuotaLedger:
    """按日计数的配额账本。

    :param path: 状态文件路径（如 data/quota_ledger.json）
    :param limits: 每种资源的日硬限额
    :param stage_budgets: 每资源每阶段的软预算
    :param disabled: 关闭守卫（仅用于本地调试）
    :param allow_borrow: 阶段预算用尽后是否允许借用公共池
    """

    def __init__(
        self,
        path: str | Path,
        limits: dict[str, int] | None = None,
        stage_budgets: dict[str, dict[str, int]] | None = None,
        day_fn: Callable[[], str] | None = None,
        clock: Callable[[], float] | None = None,
        disabled: bool = False,
        allow_borrow: bool = True,
        lock_timeout: float = 5.0,
        stale_lock_seconds: float = 30.0,
    ) -> None:
        self.path = Path(path)
        self.limits = dict(limits or DEFAULT_LIMITS)
        self.stage_budgets = {
            k: dict(v) for k, v in (stage_budgets or DEFAULT_STAGE_BUDGETS).items()
        }
        self._day_fn = day_fn or _default_day
        self._clock = clock or time.time
        self.disabled = disabled
        self.allow_borrow = allow_borrow
        self.lock_timeout = lock_timeout
        self.stale_lock_seconds = stale_lock_seconds
        self._lock_path = self.path.with_name(self.path.name + ".lock")
        self._local_lock = threading.RLock()

    # ------------------------------------------------------------------ 锁
    @contextmanager
    def _file_lock(self):
        """跨进程互斥：O_EXCL 原子创建锁文件 + 过期回收。

        纯标准库、POSIX/Windows 通用；不引入 Redis/SQLite 等运行依赖。
        嵌套路径首次使用时先建父目录，否则锁文件会在原子写之前失败。
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.lock_timeout
        while True:
            try:
                fd = os.open(str(self._lock_path),
                             os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                try:
                    os.write(fd, str(os.getpid()).encode("ascii"))
                finally:
                    os.close(fd)
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self._lock_path) > self.stale_lock_seconds:
                        os.unlink(self._lock_path)
                        continue
                except OSError:
                    pass
                if time.time() >= deadline:
                    raise TimeoutError(
                        f"quota ledger lock timeout: {self._lock_path}"
                    )
                time.sleep(0.02)
        try:
            yield
        finally:
            try:
                os.unlink(self._lock_path)
            except OSError:
                pass

    # ------------------------------------------------------------- 状态读写
    def _blank(self, day: str) -> dict[str, Any]:
        return {
            "version": 2,
            "date": day,
            "counts": {k: 0 for k in self.limits},
            "stages": {},
            "outstanding": {},
            "backoff": {},
        }

    def _read_locked(self, day: str) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return self._blank(day)
        if not isinstance(raw, dict) or raw.get("date") != day:
            # 日切：只保留当天，绝不假装跨日持久化。
            return self._blank(day)
        state = self._blank(day)
        state["version"] = 2
        for key in ("counts", "stages", "outstanding", "backoff"):
            if isinstance(raw.get(key), dict):
                state[key] = raw[key]
        # 防损坏/篡改：bool 是 int 子类，不能被当成已用次数。
        for k in list(state["counts"]):
            v = state["counts"].get(k)
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                state["counts"][k] = 0
        return state

    def _write_locked(self, state: dict[str, Any]) -> None:
        _atomic_write_text(
            self.path,
            json.dumps(state, ensure_ascii=False, separators=(",", ":")),
        )

    def _mutate(self, fn: Callable[[dict[str, Any]], Any]) -> Any:
        """读-改-写事务；全部在进程内锁 + 跨进程文件锁内完成。"""
        day = self._day_fn()
        with self._local_lock, self._file_lock():
            state = self._read_locked(day)
            result = fn(state)
            self._write_locked(state)
            return result

    @staticmethod
    def _stage_slot(state: dict[str, Any], kind: str, stage: str) -> dict[str, int]:
        per_kind = state["stages"].setdefault(kind, {})
        slot = per_kind.setdefault(
            stage, {"attempts": 0, "delivered": 0, "ok": 0, "produced": 0}
        )
        return slot

    def _outstanding_sum(self, state: dict[str, Any], kind: str) -> int:
        return sum(
            int(rec.get("n", 0))
            for rec in state["outstanding"].values()
            if rec.get("kind") == kind
        )

    # ------------------------------------------------------- 决策与预扣
    def plan(self, kind: str, stage: str, desired: int = 1,
             reserve_after: int = 0) -> int:
        """返回本次最多可授权的次数（不产生副作用）。

        三层约束取最小：
          1. 日硬限额剩余（扣除已预扣未结算的）；
          2. reserve_after：必须为后续阶段/刷新保留的次数；
          3. 阶段软预算剩余（allow_borrow=True 时可用公共池补足）。
        """
        if self.disabled or kind not in self.limits:
            return desired
        day = self._day_fn()
        with self._local_lock, self._file_lock():
            state = self._read_locked(day)
            used = int(state["counts"].get(kind, 0))
            # counts 已包含「预扣未结算」的额度，outstanding 只是结算元数据，
            # 不能再减一次 pending，否则同一笔会被重复计算（并发时少授权一次）。
            hard_left = max(0, self.limits[kind] - used - reserve_after)
            if hard_left <= 0:
                return 0
            slot = self._stage_slot(state, kind, stage)
            budget = self.stage_budgets.get(kind, {}).get(stage)
            if budget is None:
                stage_left = hard_left
            else:
                stage_left = max(0, int(budget) - int(slot.get("attempts", 0)))
                if self.allow_borrow and stage_left < desired:
                    stage_left = hard_left
            return max(0, min(desired, hard_left, stage_left))

    def reserve(self, kind: str, stage: str | None = None, n: int = 1,
                reserve_after: int = 0) -> Reservation | None:
        """预扣 n 次；额度不足返回 None。调用方必须 commit/release。"""
        stage = stage or _current_stage.get()
        granted = self.plan(kind, stage, n, reserve_after)
        if granted <= 0:
            return None
        token = uuid.uuid4().hex

        def apply(state: dict[str, Any]) -> int:
            # 事务内二次校验，避免 plan 与 reserve 之间被别的进程抢走额度。
            used = int(state["counts"].get(kind, 0))
            left = max(0, self.limits[kind] - used - reserve_after)
            real = min(granted, left)
            if real <= 0:
                return 0
            state["counts"][kind] = used + real
            state["outstanding"][token] = {
                "kind": kind, "stage": stage, "n": real, "ts": self._clock(),
            }
            slot = self._stage_slot(state, kind, stage)
            slot["attempts"] = int(slot.get("attempts", 0)) + real
            return real

        real = self._mutate(apply)
        if not real:
            return None
        return Reservation(self, token, kind, stage, real)

    def _is_settled(self, token: str) -> bool:
        day = self._day_fn()
        with self._local_lock, self._file_lock():
            return token not in self._read_locked(day)["outstanding"]

    def _settle(self, token: str, *, delivered: bool, ok: bool,
                produced: int) -> None:
        def apply(state: dict[str, Any]) -> None:
            rec = state["outstanding"].pop(token, None)
            if rec is None:
                return  # 重复结算幂等
            kind, stage, n = rec["kind"], rec["stage"], int(rec["n"])
            slot = self._stage_slot(state, kind, stage)
            if not delivered:
                # 请求未发出：归还全额，阶段计数一并回退。
                state["counts"][kind] = max(
                    0, int(state["counts"].get(kind, 0)) - n
                )
                slot["attempts"] = max(0, int(slot.get("attempts", 0)) - n)
                return
            slot["delivered"] = int(slot.get("delivered", 0)) + n
            if ok:
                slot["ok"] = int(slot.get("ok", 0)) + n
            slot["produced"] = int(slot.get("produced", 0)) + max(0, produced)

        self._mutate(apply)

    # ------------------------------------------------------------ 兼容层
    def attempt(self, kind: str, n: int = 1, stage: str | None = None) -> bool:
        """兼容 app.py::QuotaGuard.attempt：一次尝试，立即按「已发出」结算。

        注意：旧签名 attempt(kind, n)；stage 通过 keyword 传入，
        或由 with ledger.stage(...) 的 contextvar 自动提供。

        走单事务原子扣减，不经过 reserve/commit 两步：并发下不会出现
        「预扣已占位、其他线程被挡住、结算后无人再领」而少授权一次的问题。
        """
        if self.disabled or kind not in self.limits:
            return True
        stage = stage or _current_stage.get()

        def apply(state: dict[str, Any]) -> bool:
            used = int(state["counts"].get(kind, 0))
            real = min(n, max(0, self.limits[kind] - used))
            if real <= 0:
                return False
            state["counts"][kind] = used + real
            slot = self._stage_slot(state, kind, stage)
            slot["attempts"] = int(slot.get("attempts", 0)) + real
            slot["delivered"] = int(slot.get("delivered", 0)) + real
            return True

        return bool(self._mutate(apply))

    def used(self, kind: str) -> int:
        if self.disabled or kind not in self.limits:
            return 0
        day = self._day_fn()
        with self._local_lock, self._file_lock():
            return int(self._read_locked(day)["counts"].get(kind, 0))

    def exhausted(self, kind: str) -> bool:
        if self.disabled or kind not in self.limits:
            return False
        return self.used(kind) >= self.limits[kind]

    def remaining(self, kind: str) -> int:
        if self.disabled or kind not in self.limits:
            return self.limits.get(kind, 0)
        return max(0, self.limits[kind] - self.used(kind))

    def record_outcome(self, kind: str, stage: str | None = None, *,
                       ok: bool = False, produced: int = 0) -> None:
        """在「已用兼容层 attempt 计数」之后补充成功/产出统计。

        用于最小改动接入：_chat_with_retry 继续走 attempt()，
        富化成功后调用本方法记录 ok 与新增字段数，无需改成 reserve/commit。
        """
        if self.disabled or kind not in self.limits:
            return
        stage = stage or _current_stage.get()

        def apply(state: dict[str, Any]) -> None:
            slot = self._stage_slot(state, kind, stage)
            if ok:
                slot["ok"] = int(slot.get("ok", 0)) + 1
            slot["produced"] = int(slot.get("produced", 0)) + max(0, produced)

        self._mutate(apply)

    @contextmanager
    def stage(self, name: str):
        token = _current_stage.set(name)
        try:
            yield
        finally:
            _current_stage.reset(token)

    # -------------------------------------------------------------- 退避
    def set_backoff(self, kind: str, stage: str, seconds: float,
                    reason: str) -> None:
        until = self._clock() + max(0.0, seconds)
        key = f"{kind}::{stage}"

        def apply(state: dict[str, Any]) -> None:
            prev = state["backoff"].get(key) or {}
            state["backoff"][key] = {
                "until": until,
                "reason": reason,
                "failures": int(prev.get("failures", 0)) + 1,
            }

        self._mutate(apply)

    def clear_backoff(self, kind: str, stage: str) -> None:
        key = f"{kind}::{stage}"
        self._mutate(lambda state: state["backoff"].pop(key, None))

    def backoff_remaining(self, kind: str, stage: str) -> float:
        if self.disabled:
            return 0.0
        key = f"{kind}::{stage}"
        day = self._day_fn()
        with self._local_lock, self._file_lock():
            rec = self._read_locked(day)["backoff"].get(key) or {}
        return max(0.0, float(rec.get("until", 0)) - self._clock())

    def import_counts(self, counts: dict[str, int],
                      day: str | None = None) -> int:
        """一次性导入旧版 ``quota_counters.json`` 的当日计数（平滑迁移）。

        只在同一天、且只导入合法正整数；已存在的更大计数不被回退。
        部署后旧 QuotaGuard 的内存计数本来就会归零，这一步保证新账本
        至少不比旧账本更宽松，避免「重启 = 白送 80 次」。
        """
        day = day or self._day_fn()
        if day != self._day_fn():
            return 0
        valid = {
            k: int(v) for k, v in (counts or {}).items()
            if k in self.limits
            and isinstance(v, int) and not isinstance(v, bool) and v > 0
        }
        if not valid:
            return 0

        def apply(state: dict[str, Any]) -> None:
            for k, v in valid.items():
                state["counts"][k] = max(int(state["counts"].get(k, 0)), v)

        self._mutate(apply)
        return len(valid)

    # ------------------------------------------------------------ 可观测
    def snapshot(self) -> dict[str, Any]:
        """供 /healthz HEALTHZ_VERBOSE=1 使用，零副作用。"""
        day = self._day_fn()
        with self._local_lock, self._file_lock():
            state = self._read_locked(day)
        out: dict[str, Any] = {
            "date": day,
            "disabled": self.disabled,
            "resources": {},
            "backoff": {},
        }
        for kind, limit in self.limits.items():
            used = int(state["counts"].get(kind, 0))
            out["resources"][kind] = {
                "used": used,
                "limit": limit,
                "remaining": max(0, limit - used),
                "pending": self._outstanding_sum(state, kind),
                "stages": {
                    s: dict(v) for s, v in
                    (state["stages"].get(kind) or {}).items()
                },
            }
        now = self._clock()
        for key, rec in state["backoff"].items():
            out["backoff"][key] = {
                "remaining_sec": max(0, int(float(rec.get("until", 0)) - now)),
                "reason": rec.get("reason"),
                "failures": rec.get("failures", 0),
            }
        return out


class QuotaGuardAdapter:
    """旧 QuotaGuard 接口的薄适配器；持久化与限额判断只走 QuotaLedger。

    内存镜像仅用于磁盘只读/写满时的故障降级。恢复可写后按当日最大值合并回
    同一账本，不另存第二套配额状态，也不让存储故障阻断上游请求。
    """

    def __init__(self, path: str | Path, *, limits: dict[str, int],
                 day_fn: Callable[[], str], disabled: Callable[[], bool],
                 log: Callable[[str], None] | None = None) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._day_fn = day_fn
        self._disabled_fn = disabled
        self._log = log or (lambda msg: None)
        self._day = day_fn()
        self._counts = {k: 0 for k in limits}
        self._ledger = QuotaLedger(
            self._path, limits=limits, day_fn=day_fn, disabled=disabled())
        # 兼容既有调用方运行时调整 QUOTA_LIMITS，而非构造时复制后冻结。
        self._ledger.limits = limits
        self._load()

    def _sync(self) -> None:
        day = self._day_fn()
        if day != self._day:
            self._day = day
            self._counts = {k: 0 for k in self._ledger.limits}
        self._ledger.disabled = bool(self._disabled_fn())

    def _load(self) -> None:
        """从唯一账本恢复当日计数；无效值由 QuotaLedger 统一清洗。"""
        for kind in self._ledger.limits:
            self._counts[kind] = self._disk_used(kind)

    def _save(self) -> None:
        """保留旧测试/扩展的故障注入钩子；实际保存已在账本事务内完成。"""

    def _disk_used(self, kind: str) -> int:
        disabled = self._ledger.disabled
        try:
            # 关闭守卫只停止新增计数，不应抹掉已经发生的真实用量。
            self._ledger.disabled = False
            return self._ledger.used(kind)
        except Exception:
            return 0
        finally:
            self._ledger.disabled = disabled

    def attempt(self, kind: str, n: int = 1, stage: str | None = None) -> bool:
        if self._disabled_fn() or kind not in self._ledger.limits:
            return True
        with self._lock:
            self._sync()
            current = max(self._counts.get(kind, 0), self._disk_used(kind))
            limit = self._ledger.limits[kind]
            if current >= limit:
                self._log(f"配额守卫：{kind} 已达当日上限 {limit}，跳过本次调用")
                return False
            try:
                disk_used = self._ledger.used(kind)
                if disk_used < self._counts.get(kind, 0):
                    self._ledger.import_counts(self._counts, day=self._day)
                allowed = self._ledger.attempt(kind, n=n, stage=stage)
            except Exception as exc:
                self._counts[kind] = current + max(1, n)
                self._log(f"配额计数落盘失败（内存计数仍生效，不影响本次请求）：{exc}")
                return True
            if allowed:
                self._counts[kind] = max(current + max(1, n), self._disk_used(kind))
            try:
                self._save()
            except Exception as exc:
                self._log(f"配额兼容保存钩子失败（账本已保存，不影响请求）：{exc}")
            return allowed

    def used(self, kind: str) -> int:
        with self._lock:
            self._sync()
            if kind not in self._ledger.limits:
                return 0
            # 旧接口即使临时关闭守卫，也仍返回关闭前已产生的用量。
            return max(self._counts.get(kind, 0), self._disk_used(kind))

    def exhausted(self, kind: str) -> bool:
        if self._disabled_fn() or kind not in self._ledger.limits:
            return False
        return self.used(kind) >= self._ledger.limits[kind]

    def remaining(self, kind: str) -> int:
        if kind not in self._ledger.limits:
            return 0
        return max(0, self._ledger.limits[kind] - self.used(kind))

    def stage(self, name: str):
        return self._ledger.stage(name)

    def record_outcome(self, kind: str, stage: str | None = None, *,
                       ok: bool = False, produced: int = 0) -> None:
        try:
            self._sync()
            self._ledger.record_outcome(kind, stage, ok=ok, produced=produced)
        except Exception as exc:
            self._log(f"配额产出统计落盘失败（不影响生成）：{exc}")
