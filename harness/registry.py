"""工具注册表：把 adapter 的能力 + harness 内置工具，变成 LLM 能调用的东西。

能力协商在这里：adapter 说做不到的 op，不会出现在工具清单里。
"""

from __future__ import annotations

from typing import Any

from .adapter import HostAdapter, UnsupportedOp
from .ops import OPS, ToolSpec
from .skills import SkillSet
from .undo import UndoStack


class UnknownTool(RuntimeError):
    pass


class ToolRegistry:
    def __init__(self, adapter: HostAdapter, undo: UndoStack, skills: SkillSet | None = None) -> None:
        self.adapter = adapter
        self.undo = undo
        self.skills = skills
        supported = adapter.supports()
        self._specs: dict[str, ToolSpec] = {name: spec for name, spec in OPS.items() if name in supported}
        self._builtin: dict[str, ToolSpec] = {}
        if skills is not None and len(skills) > 0:
            self._builtin["use_skill"] = ToolSpec(
                name="use_skill",
                summary="载入一个 Skill 的完整内容。写场景之前先查有没有对口的 skill。",
                mutating=False,
                schema={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "enum": skills.names()},
                    },
                    "required": ["name"],
                },
                returns="text",
            )

    def specs(self) -> list[ToolSpec]:
        return list(self._specs.values()) + list(self._builtin.values())

    def names(self) -> list[str]:
        return [s.name for s in self.specs()]

    def openai_tools(self) -> list[dict[str, Any]]:
        return [s.openai_schema() for s in self.specs()]

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name) or self._builtin.get(name)

    def call(self, name: str, args: dict[str, Any]) -> Any:
        if name == "use_skill":
            if self.skills is None:
                raise UnknownTool("当前没有配置 skills")
            return self.skills.use(str(args["name"]))
        if name in self._builtin:
            raise UnknownTool(f"内置工具未实现: {name}")
        spec = self._specs.get(name)
        if spec is None:
            raise UnknownTool(f"宿主不支持或不存在该工具: {name}（可用: {sorted(self._specs)}）")
        result, inverse = self.adapter.apply(name, dict(args))
        if spec.mutating and inverse:
            self.undo.record(_describe(name, args), inverse)
        return result


def _describe(name: str, args: dict[str, Any]) -> str:
    target = args.get("name") or args.get("id") or ""
    return f"{name}({target})" if target else name
