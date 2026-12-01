"""权限闸门：什么时候必须先问人。

对应无限之心里的「改场景/花积分前先确认」，但这里是宿主无关的通用策略。
"""

from __future__ import annotations

from dataclasses import dataclass

from .ops import ToolSpec

MODES = ("auto", "approve_writes", "approve_each")


@dataclass(frozen=True)
class Policy:
    mode: str = "approve_writes"
    max_steps: int = 50
    max_replans: int = 10

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"未知的策略模式: {self.mode}，可选 {MODES}")

    def needs_plan_approval(self) -> bool:
        return self.mode != "auto"

    def needs_step_approval(self, spec: ToolSpec) -> bool:
        if self.mode == "approve_each":
            return spec.mutating
        return False
