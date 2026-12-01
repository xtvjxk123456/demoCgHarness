"""宿主适配器：内存假场景。

它有两个作用：
1. 让 harness 在没有 Maya 的机器上可开发、可测试；
2. 用不同 units_per_meter 实例化两次，证明「换宿主只换 adapter」。
"""

from __future__ import annotations

from typing import Any

from harness.adapter import AdapterError, to_host_vec, to_meters_vec
from harness.model import Node
from harness.ops import OPS


class FakeHost:
    """一个纯内存的场景。坐标对外用米，内部按 units_per_meter 存储。"""

    name = "fake"

    def __init__(self, units_per_meter: float = 1.0, label: str = "fake") -> None:
        self.units_per_meter = float(units_per_meter)
        self.label = label
        self._nodes: dict[str, Node] = {}
        self._trash: set[str] = set()
        self._seq = 0

    # ------------------------------------------------------------ #

    def supports(self) -> set[str]:
        return set(OPS)

    def apply(self, op: str, args: dict[str, Any]) -> tuple[Any, dict[str, Any] | None]:
        handler = getattr(self, f"_op_{op}", None)
        if handler is None:
            raise AdapterError(f"{self.label} 不支持操作: {op}")
        return handler(**args)

    # ------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------ #

    def _in(self, vec: list[float] | tuple[float, ...]) -> list[float]:
        return to_host_vec(vec, self.units_per_meter)

    def _out(self, vec: list[float] | tuple[float, ...]) -> list[float]:
        return to_meters_vec(vec, self.units_per_meter)

    def _emit(self, node: Node) -> dict[str, Any]:
        data = node.to_dict()
        data["translate"] = self._out(node.translate)
        data["rotate"] = self._out(node.rotate)
        return data

    def _resolve(self, ref: str, allow_trash: bool = False) -> Node:
        """id 或唯一 name 都能定位，和 LLM 的心智模型一致。"""
        if ref in self._nodes:
            node = self._nodes[ref]
            if not allow_trash and node.id in self._trash:
                raise AdapterError(f"物体已删除（在回收站里）: {ref}")
            return node
        matches = [
            n
            for n in self._nodes.values()
            if n.name == ref and (allow_trash or n.id not in self._trash)
        ]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            if any(n.name == ref for n in self._nodes.values()):
                raise AdapterError(f"物体已删除（在回收站里）: {ref}")
            raise AdapterError(f"找不到物体: {ref}")
        raise AdapterError(f"名字不唯一，请用 id: {ref}")

    def _unique_name(self, base: str) -> str:
        taken = {n.name for n in self._nodes.values()}
        if base not in taken:
            return base
        i = 1
        while f"{base}_{i:03d}" in taken:
            i += 1
        return f"{base}_{i:03d}"

    def _new_id(self) -> str:
        self._seq += 1
        return f"n{self._seq:04d}"

    # ------------------------------------------------------------ #
    # ops
    # ------------------------------------------------------------ #

    def _op_create(
        self,
        kind: str = "mesh",
        name: str | None = None,
        translate: list[float] | None = None,
        rotate: list[float] | None = None,
        scale: list[float] | None = None,
        parent: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        node_id = self._new_id()
        parent_id = self._resolve(parent).id if parent else None
        node = Node(
            id=node_id,
            name=self._unique_name(name or kind),
            kind=kind,
            translate=tuple(self._in(translate or (0.0, 0.0, 0.0))),
            rotate=tuple(self._in(rotate or (0.0, 0.0, 0.0))),
            scale=tuple(scale or (1.0, 1.0, 1.0)),
            parent=parent_id,
        )
        self._nodes[node_id] = node
        return self._emit(node), {"op": "delete", "args": {"id": node_id}}

    def _op_delete(self, id: str) -> tuple[None, dict[str, Any]]:
        """软删除：节点和子级留在内存里，只是进回收站。"""
        node = self._resolve(id)
        for nid in self._collect_subtree(node.id):
            self._trash.add(nid)
        return None, {"op": "restore", "args": {"id": node.id}}

    def _op_restore(self, id: str) -> tuple[None, dict[str, Any]]:
        """内部逆操作：把回收站里的子树移回场景。不作为工具暴露。"""
        node = self._resolve(id, allow_trash=True)
        for nid in self._collect_subtree(node.id):
            self._trash.discard(nid)
        return None, {"op": "delete", "args": {"id": node.id}}

    def _collect_subtree(self, root_id: str) -> list[str]:
        order = [root_id]
        i = 0
        while i < len(order):
            current = order[i]
            order.extend([n.id for n in self._nodes.values() if n.parent == current])
            i += 1
        return order

    def _op_transform(
        self,
        id: str,
        translate: list[float] | None = None,
        rotate: list[float] | None = None,
        scale: list[float] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        node = self._resolve(id)
        before: dict[str, Any] = {}
        if translate is not None:
            before["translate"] = self._out(node.translate)
            node = Node(**{**node.__dict__, "translate": tuple(self._in(translate))})
        if rotate is not None:
            before["rotate"] = self._out(node.rotate)
            node = Node(**{**node.__dict__, "rotate": tuple(self._in(rotate))})
        if scale is not None:
            before["scale"] = list(node.scale)
            node = Node(**{**node.__dict__, "scale": tuple(scale)})
        self._nodes[node.id] = node
        return self._emit(node), {"op": "transform", "args": {"id": node.id, **before}}

    def _op_material(self, id: str, material: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
        node = self._resolve(id)
        before = node.material
        node = Node(**{**node.__dict__, "material": material})
        self._nodes[node.id] = node
        return self._emit(node), {"op": "material", "args": {"id": node.id, "material": before}}

    def _op_parent(self, id: str, parent: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
        node = self._resolve(id)
        before = node.parent
        parent_id = self._resolve(parent).id if parent else None
        if parent_id in self._collect_subtree(node.id):
            raise AdapterError("不能把物体挂到自己的子物体下")
        node = Node(**{**node.__dict__, "parent": parent_id})
        self._nodes[node.id] = node
        return self._emit(node), {"op": "parent", "args": {"id": node.id, "parent": before}}

    def _op_duplicate(self, id: str, name: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        src = self._resolve(id)
        node = Node(
            id=self._new_id(),
            name=self._unique_name(name or f"{src.name}_copy"),
            kind=src.kind,
            translate=src.translate,
            rotate=src.rotate,
            scale=src.scale,
            material=src.material,
            parent=src.parent,
            attrs=dict(src.attrs),
        )
        self._nodes[node.id] = node
        return self._emit(node), {"op": "delete", "args": {"id": node.id}}

    def _op_inspect(self, id: str) -> tuple[dict[str, Any], None]:
        return self._emit(self._resolve(id)), None

    def _op_snapshot(
        self, kind: str | None = None, limit: int = 500
    ) -> tuple[list[dict[str, Any]], None]:
        nodes = [
            n
            for n in self._nodes.values()
            if n.id not in self._trash and (kind is None or n.kind == kind)
        ]
        nodes.sort(key=lambda n: n.id)
        return [self._emit(n) for n in nodes[:limit]], None

    def empty_trash(self) -> None:
        """永久清空回收站；不可撤销。"""
        for nid in list(self._trash):
            self._nodes.pop(nid, None)
        self._trash.clear()
