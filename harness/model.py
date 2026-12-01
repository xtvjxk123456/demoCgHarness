"""宿主无关的数据模型。

约定：harness 内部一律用「米」和「度」表达空间，adapter 负责和宿主本地单位互转。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

Vec3 = tuple[float, float, float]


@dataclass(frozen=True)
class Node:
    """场景里的一个物体。字段是抽象概念，不是某个软件的节点类型。"""

    id: str
    name: str
    kind: str = "mesh"  # mesh | group | light | camera
    translate: Vec3 = (0.0, 0.0, 0.0)
    rotate: Vec3 = (0.0, 0.0, 0.0)
    scale: Vec3 = (1.0, 1.0, 1.0)
    material: str | None = None
    parent: str | None = None
    attrs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "translate": list(self.translate),
            "rotate": list(self.rotate),
            "scale": list(self.scale),
            "material": self.material,
            "parent": self.parent,
            "attrs": dict(self.attrs),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Node":
        return cls(
            id=data["id"],
            name=data["name"],
            kind=data.get("kind", "mesh"),
            translate=tuple(data.get("translate") or (0.0, 0.0, 0.0)),
            rotate=tuple(data.get("rotate") or (0.0, 0.0, 0.0)),
            scale=tuple(data.get("scale") or (1.0, 1.0, 1.0)),
            material=data.get("material"),
            parent=data.get("parent"),
            attrs=dict(data.get("attrs") or {}),
        )


@dataclass(frozen=True)
class Step:
    """计划里的一步。tool+args 必须能直接被 registry 执行。"""

    title: str
    tool: str
    args: dict[str, Any]
    expect: str = ""  # 这一步做完应该看到什么，给人看的验收语

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "tool": self.tool, "args": dict(self.args), "expect": self.expect}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Step":
        return cls(
            title=str(data.get("title") or data.get("tool") or "step"),
            tool=str(data["tool"]),
            args=dict(data.get("args") or {}),
            expect=str(data.get("expect") or ""),
        )


@dataclass(frozen=True)
class Observation:
    """一次执行结果，喂回模型决定下一步（ReAct）。"""

    step: Step
    ok: bool
    result: Any = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.step.title,
            "tool": self.step.tool,
            "args": dict(self.step.args),
            "ok": self.ok,
            "result": self.result,
            "error": self.error,
        }


@dataclass
class Plan:
    goal: str
    steps: list[Step]
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "rationale": self.rationale,
            "steps": [s.to_dict() for s in self.steps],
        }
