"""工具契约：动作空间的定义。

动作空间是这套 harness 最贵的部分，所以单独成文件、且不含任何宿主细节。
新增一个原子操作 = 在这里加一条 + 在每个 adapter 里实现同名 `_op_<name>`。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

VEC3: dict[str, Any] = {
    "type": "array",
    "items": {"type": "number"},
    "minItems": 3,
    "maxItems": 3,
}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    summary: str
    mutating: bool
    schema: dict[str, Any]
    returns: str = ""

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.summary,
                "parameters": self.schema,
            },
        }


OPS: dict[str, ToolSpec] = {
    "create": ToolSpec(
        name="create",
        summary="在场景中新建一个物体（mesh/group/light/camera），可同时设定变换和父级。",
        mutating=True,
        schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["mesh", "group", "light", "camera"]},
                "name": {"type": "string", "description": "物体名，省略则自动命名"},
                "translate": VEC3,
                "rotate": VEC3,
                "scale": VEC3,
                "parent": {"type": ["string", "null"], "description": "父物体 id"},
            },
            "required": ["kind"],
        },
        returns="node",
    ),
    "delete": ToolSpec(
        name="delete",
        summary="删除一个物体及其子物体；实现为软删除，撤销时放回原处。",
        mutating=True,
        schema={
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    ),
    "transform": ToolSpec(
        name="transform",
        summary="修改物体的位移/旋转/缩放，只传需要改的字段。",
        mutating=True,
        schema={
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "translate": VEC3,
                "rotate": VEC3,
                "scale": VEC3,
            },
            "required": ["id"],
        },
        returns="node",
    ),
    "material": ToolSpec(
        name="material",
        summary="给物体指定材质名（不存在则创建）。传 null 表示清除材质。",
        mutating=True,
        schema={
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "material": {"type": ["string", "null"]},
            },
            "required": ["id", "material"],
        },
        returns="node",
    ),
    "parent": ToolSpec(
        name="parent",
        summary="改变物体的父级，保持世界位置不变（reparent, keep world）。",
        mutating=True,
        schema={
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "parent": {"type": ["string", "null"]},
            },
            "required": ["id", "parent"],
        },
        returns="node",
    ),
    "duplicate": ToolSpec(
        name="duplicate",
        summary="复制一个物体（含子物体），可指定新名字。",
        mutating=True,
        schema={
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
            },
            "required": ["id"],
        },
        returns="node",
    ),
    "inspect": ToolSpec(
        name="inspect",
        summary="读取单个物体的完整状态。",
        mutating=False,
        schema={
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        returns="node",
    ),
    "snapshot": ToolSpec(
        name="snapshot",
        summary="读取场景摘要（可选按 kind 过滤），用于观察当前状态。",
        mutating=False,
        schema={
            "type": "object",
            "properties": {
                "kind": {"type": ["string", "null"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            },
        },
        returns="node[]",
    ),
}

MUTATING_OPS = {name for name, spec in OPS.items() if spec.mutating}
