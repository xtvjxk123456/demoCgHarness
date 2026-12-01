"""宿主适配层契约。

每个宿主实现一个 apply(op, args)，返回 (结果, 逆操作)。
逆操作是「再调用一次 apply 就能回退」的调用描述，这样 harness 不需要懂任何宿主 API。

单位约定：apply 的入参和出参统一用米/度；adapter 内部自己换算成宿主单位。
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


class UnsupportedOp(RuntimeError):
    pass


class AdapterError(RuntimeError):
    pass


@runtime_checkable
class HostAdapter(Protocol):
    name: str
    units_per_meter: float  # 米 -> 宿主单位的系数（Maya=100，Blender=1）

    def supports(self) -> set[str]:
        """本宿主实现了哪些 op，用于能力协商。"""
        ...

    def apply(self, op: str, args: dict[str, Any]) -> tuple[Any, dict[str, Any] | None]:
        """执行一个原子操作，返回 (结果, 逆操作)。

        逆操作形如 {"op": "...", "args": {...}}；写操作必须返回，读操作返回 None。
        """
        ...


def to_host_vec(vec: list[float] | tuple[float, ...], units_per_meter: float) -> list[float]:
    return [float(c) * units_per_meter for c in vec]


def to_meters_vec(vec: list[float] | tuple[float, ...], units_per_meter: float) -> list[float]:
    return [float(c) / units_per_meter for c in vec]
