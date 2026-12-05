"""把配额守卫暴露给独立构造的模型客户端的最小适配接口。"""
from __future__ import annotations


class QuotaCounterAdapter:
    """对 QuotaGuardAdapter 的只读/计数薄封装。

    模型客户端只依赖 attempt()：计数落盘故障保持 fail-open（与全仓
    配额设计一致），达到日限额则返回 False 由调用方 fail-closed。
    """

    def __init__(self, guard, kind: str) -> None:
        self._guard = guard
        self._kind = kind

    def attempt(self) -> bool:
        try:
            return bool(self._guard.attempt(self._kind))
        except Exception:
            return True

    def used(self) -> int:
        try:
            return int(self._guard.used(self._kind))
        except Exception:
            return 0
