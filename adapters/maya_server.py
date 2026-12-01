"""在 Maya 里运行的服务端（B 架构：循环在进程外，Maya 只做执行）。

用法：在 Maya 的 Script Editor（Python 标签）里执行

    exec(open(r"C:\\code\\无限之心复刻\\adapters\\maya_server.py", encoding="utf-8").read())

    run_selftest()      # 先做这一步：不经过网络，直接验证 8 个操作 + 撤销
    start_bridge(7002)  # 再来这一步：开给 harness 用

协议：4 字节大端长度 + UTF-8 JSON，避开 commandPort 的 4096 字符限制与 MEL 解析。
每个请求都在主线程执行（maya.cmds 不允许跨线程），并包在独立 undo chunk 里。
"""

from __future__ import annotations

import json
import socket
import struct
import threading
import traceback
from typing import Any

import maya.cmds as cmds
import maya.utils as mu

_HOST = "127.0.0.1"
UNITS_PER_METER = 100.0  # Maya 默认厘米

_DEFAULT_SHADING_GROUPS = {"initialShadingGroup", "initialParticleSE"}

_stop = threading.Event()
_server: socket.socket | None = None


# --------------------------------------------------------------------------- #
# 单位与节点读写
# --------------------------------------------------------------------------- #


def _vec_in(values: list[float] | None) -> list[float] | None:
    if values is None:
        return None
    return [float(v) * UNITS_PER_METER for v in values]


def _vec_out(values: list[float]) -> list[float]:
    return [float(v) / UNITS_PER_METER for v in values]


def _long_name(node: str) -> str:
    names = cmds.ls(node, long=True) or []
    return names[0] if names else node


def _short_name(node: str) -> str:
    return node.rsplit("|", 1)[-1]


def _resolve(ref: str) -> str:
    if not ref:
        raise ValueError("空的物体引用")
    found = cmds.ls(ref, long=True) or []
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        exact = [n for n in found if _short_name(n) == ref]
        if len(exact) == 1:
            return exact[0]
        raise ValueError(f"引用不唯一，请用完整路径: {ref} -> {found[:5]}")
    matches = [n for n in (cmds.ls(type="transform", long=True) or []) if _short_name(n) == ref]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"找不到物体: {ref}")
    raise ValueError(f"名字不唯一，请用完整路径: {ref}")


def _shapes(node: str) -> list[str]:
    return cmds.listRelatives(node, shapes=True, fullPath=True) or []


def _kind_of(node: str) -> str:
    for shape in _shapes(node):
        node_type = cmds.nodeType(shape)
        if node_type in ("mesh", "nurbsSurface"):
            return "mesh"
        if node_type.endswith("Light"):
            return "light"
        if node_type == "camera":
            return "camera"
    return "group"


def _material_of(node: str) -> str | None:
    # 材质连在 shape 上，不是 transform 上——直接查 transform 永远查不到
    for target in _shapes(node) or [node]:
        engines = cmds.listConnections(target, type="shadingEngine") or []
        for engine in engines:
            if engine in _DEFAULT_SHADING_GROUPS:
                continue
            return engine[:-2] if engine.endswith("SG") else engine
    return None


def _assign_material(node: str, material: str) -> None:
    engine = f"{material}SG"
    if not cmds.objExists(engine):
        if not cmds.objExists(material):
            cmds.shadingNode("lambert", asShader=True, name=material)
        cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=engine)
        cmds.connectAttr(f"{material}.outColor", f"{engine}.surfaceShader", force=True)
    for target in _shapes(node) or [node]:
        cmds.sets(target, edit=True, forceElement=engine)


def _node(node: str) -> dict[str, Any]:
    long_name = _long_name(node)
    parent = cmds.listRelatives(long_name, parent=True, fullPath=True) or []
    return {
        "id": long_name,
        "name": _short_name(long_name),
        "kind": _kind_of(long_name),
        "translate": _vec_out(cmds.xform(long_name, q=True, ws=True, t=True)),
        "rotate": [float(v) for v in cmds.xform(long_name, q=True, ws=True, ro=True)],
        "scale": [float(v) for v in cmds.xform(long_name, q=True, r=True, s=True)],
        "material": _material_of(long_name),
        "parent": parent[0] if parent else None,
        "attrs": {},
    }


def _capture(node: str) -> dict[str, Any]:
    """给「撤销删除」用的完整快照。父级用名字记录，重建后按名字重新挂。"""
    data = _node(node)
    parent = data.pop("parent")
    data.pop("id")
    data.pop("attrs", None)  # 目前恒为空，且 _op_create 不接受这个参数
    data["parent_name"] = _short_name(parent) if parent else None
    return data


# --------------------------------------------------------------------------- #
# ops
# --------------------------------------------------------------------------- #


def _op_create(
    kind: str = "mesh",
    name: str | None = None,
    translate: list[float] | None = None,
    rotate: list[float] | None = None,
    scale: list[float] | None = None,
    parent: str | None = None,
    material: str | None = None,
    id: str | None = None,  # 协议占位：Maya 无法指定节点路径，只按 name 重建
) -> tuple[dict[str, Any], dict[str, Any]]:
    if kind == "mesh":
        node = cmds.polyCube(name=name or "pCube#", ch=False)[0]
    elif kind == "group":
        node = cmds.group(empty=True, name=name or "group#")
    elif kind == "light":
        node = cmds.shadingNode("pointLight", asLight=True, name=name or "pointLight#")
    elif kind == "camera":
        node = cmds.camera(name=name or "camera#")[0]
    else:
        raise ValueError(f"不支持的 kind: {kind}")

    if translate is not None:
        cmds.xform(node, ws=True, t=_vec_in(translate))
    if rotate is not None:
        cmds.xform(node, ws=True, ro=[float(v) for v in rotate])
    if scale is not None:
        cmds.xform(node, r=True, s=[float(v) for v in scale])
    if material:
        _assign_material(node, material)
    if parent:
        # 默认就是 absolute：保持世界位置不变
        cmds.parent(node, _resolve(parent))

    long_name = _long_name(node)
    return _node(long_name), {"op": "delete", "args": {"id": long_name}}


def _op_delete(id: str) -> tuple[None, dict[str, Any] | None]:
    node = _resolve(id)
    descendants = cmds.listRelatives(node, allDescendents=True, fullPath=True) or []
    # 只快照 transform：shape 不能 xform，也无法用 _op_create 重建。
    # 按路径深度排序，保证父级先于子级重建。
    transforms = [n for n in descendants if cmds.nodeType(n) in ("transform", "joint")]
    subtree = [node] + sorted(transforms, key=lambda n: n.count("|"))
    restore = [_capture(n) for n in subtree]  # 父在前、子在后
    cmds.delete(node)
    return None, {"op": "restore", "args": {"nodes": restore}}


def _op_restore(nodes: list[dict[str, Any]]) -> tuple[None, None]:
    created: list[tuple[str, str | None]] = []
    for item in nodes:
        data = dict(item)
        parent_name = data.pop("parent_name", None)
        name = data.pop("name")
        node, _ = _op_create(name=name, **data)
        created.append((node["id"], parent_name))
    for node_id, parent_name in created:
        if parent_name and cmds.objExists(parent_name):
            cmds.parent(node_id, parent_name)
    return None, None


def _op_transform(
    id: str,
    translate: list[float] | None = None,
    rotate: list[float] | None = None,
    scale: list[float] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    node = _resolve(id)
    before: dict[str, Any] = {}
    if translate is not None:
        before["translate"] = _vec_out(cmds.xform(node, q=True, ws=True, t=True))
        cmds.xform(node, ws=True, t=_vec_in(translate))
    if rotate is not None:
        before["rotate"] = [float(v) for v in cmds.xform(node, q=True, ws=True, ro=True)]
        cmds.xform(node, ws=True, ro=[float(v) for v in rotate])
    if scale is not None:
        before["scale"] = [float(v) for v in cmds.xform(node, q=True, r=True, s=True)]
        cmds.xform(node, r=True, s=[float(v) for v in scale])
    return _node(node), {"op": "transform", "args": {"id": node, **before}}


def _op_material(id: str, material: str | None) -> tuple[dict[str, Any], dict[str, Any] | None]:
    node = _resolve(id)
    before = _material_of(node)
    if material:
        _assign_material(node, material)
    # 已知限制：无法恢复「原本没有材质」的状态
    return _node(node), ({"op": "material", "args": {"id": node, "material": before}} if before else None)


def _op_parent(id: str, parent: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    node = _resolve(id)
    before = (cmds.listRelatives(node, parent=True, fullPath=True) or [None])[0]
    if parent:
        moved = cmds.parent(node, _resolve(parent))[0]  # 默认 absolute，保持世界位置
    else:
        moved = cmds.parent(node, world=True)[0]
    # parent 之后长名已变，必须用返回的新名字，不能再用 node
    moved = _long_name(moved)
    return _node(moved), {"op": "parent", "args": {"id": moved, "parent": before}}


def _op_duplicate(id: str, name: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    node = _resolve(id)
    copy = cmds.duplicate(node, **({"name": name} if name else {}))[0]
    long_name = _long_name(copy)
    return _node(long_name), {"op": "delete", "args": {"id": long_name}}


def _op_inspect(id: str) -> tuple[dict[str, Any], None]:
    return _node(_resolve(id)), None


def _op_snapshot(kind: str | None = None, limit: int = 500) -> tuple[list[dict[str, Any]], None]:
    nodes: list[dict[str, Any]] = []
    for name in cmds.ls(type="transform", long=True) or []:
        data = _node(name)
        if kind and data["kind"] != kind:
            continue
        nodes.append(data)
        if len(nodes) >= limit:
            break
    return nodes, None


_OPS = {
    "create": _op_create,
    "delete": _op_delete,
    "restore": _op_restore,
    "transform": _op_transform,
    "material": _op_material,
    "parent": _op_parent,
    "duplicate": _op_duplicate,
    "inspect": _op_inspect,
    "snapshot": _op_snapshot,
}

_READ_ONLY = {"inspect", "snapshot"}


def _dispatch(op: str, args: dict[str, Any]) -> dict[str, Any]:
    handler = _OPS.get(op)
    if handler is None:
        raise ValueError(f"未知操作: {op}")
    writable = op not in _READ_ONLY
    if writable:
        cmds.undoInfo(openChunk=True, chunkName=f"agent:{op}")
    try:
        result, inverse = handler(**args)
    finally:
        if writable:
            cmds.undoInfo(closeChunk=True)
    return {"result": result, "inverse": inverse}


# --------------------------------------------------------------------------- #
# 自检：先确认 Maya 侧的操作本身是对的，再谈网络
# --------------------------------------------------------------------------- #


def run_selftest(cleanup: bool = True) -> bool:
    """在 Maya 里直接跑，不经过 socket。全部 PASS 再去 start_bridge。"""
    results: list[tuple[str, bool, str]] = []

    def check(label: str, fn) -> None:
        try:
            fn()
            results.append((label, True, ""))
        except Exception as exc:  # 自检要收集全部结果，不能第一个错就停
            results.append((label, False, f"{type(exc).__name__}: {exc}"))

    def call(op: str, args: dict[str, Any]) -> tuple[Any, dict[str, Any] | None]:
        # _dispatch 返回 {"result":..., "inverse":...}，不是元组；统一在这里拆
        payload = _dispatch(op, args)
        return payload["result"], payload["inverse"]

    original = set(cmds.ls(type="transform", long=True) or [])

    # 前一次跑剩下的 st_* 会占掉名字，导致这次全部变成 st_cube1；先清干净
    for leftover in cmds.ls("st_*", type="transform", long=True) or []:
        try:
            cmds.delete(leftover)
        except Exception:
            pass

    def create_cube() -> None:
        node, _ = call("create", {"kind": "mesh", "name": "st_cube", "translate": [1.0, 2.0, 3.0]})
        assert node["name"] == "st_cube", f"实际名字是 {node['name']}"
        assert abs(node["translate"][0] - 1.0) < 1e-6, f"实际位置是 {node['translate']}"

    def transform_cube() -> None:
        node, inverse = call("transform", {"id": "st_cube", "translate": [0.0, 0.5, 0.0]})
        assert abs(node["translate"][1] - 0.5) < 1e-6, f"实际位置是 {node['translate']}"
        _dispatch(inverse["op"], inverse["args"])
        back = _node("st_cube")["translate"]
        assert abs(back[0] - 1.0) < 1e-6, f"逆操作没把位置改回去，现在是 {back}"

    def material_cube() -> None:
        _dispatch("material", {"id": "st_cube", "material": "st_mat"})
        actual = _material_of(_resolve("st_cube"))
        assert actual == "st_mat", f"读回来是 {actual}"

    def parent_keeps_world_position() -> None:
        call("create", {"kind": "group", "name": "st_group"})
        before = _node("st_cube")["translate"]
        _, inverse = call("parent", {"id": "st_cube", "parent": "st_group"})
        after = _node("st_cube")["translate"]
        assert all(abs(a - b) < 1e-4 for a, b in zip(before, after)), f"{before} -> {after}"
        # 逆操作要能把它摘下再挂回去，且不丢世界位置
        _dispatch(inverse["op"], inverse["args"])
        assert not (cmds.listRelatives("st_cube", parent=True) or []), "逆操作没把 st_cube 摘回世界"
        _dispatch("parent", {"id": "st_cube", "parent": "st_group"})

    def duplicate_cube() -> None:
        node, _ = call("duplicate", {"id": "st_cube", "name": "st_cube_copy"})
        assert node["name"] == "st_cube_copy", f"实际名字是 {node['name']}"

    def snapshot_sees_them() -> None:
        nodes, _ = call("snapshot", {})
        names = {n["name"] for n in nodes}
        assert {"st_cube", "st_group", "st_cube_copy"} <= names, f"场景里只有 {sorted(names)}"

    def delete_and_restore() -> None:
        _dispatch("delete", {"id": "st_cube_copy"})
        assert not cmds.objExists("st_cube_copy"), "删除没生效"
        _, inverse = call("delete", {"id": "st_group"})
        assert not cmds.objExists("st_group"), "删除 group 没生效"
        _dispatch(inverse["op"], inverse["args"])  # 走 restore 逆操作
        assert cmds.objExists("st_group"), "restore 没把 group 恢复"
        assert cmds.objExists("st_cube"), "restore 没把子物体恢复"
        parent = cmds.listRelatives("st_cube", parent=True) or []
        assert parent and parent[0] == "st_group", f"父子关系没恢复，现在是 {parent}"

    def undo_chunk_works() -> None:
        _dispatch("create", {"kind": "mesh", "name": "st_undo"})
        assert cmds.objExists("st_undo")
        cmds.undo()  # 一个 chunk = 一次撤销
        assert not cmds.objExists("st_undo"), "undo chunk 没有把整个操作退掉"

    check("create", create_cube)
    check("transform + 逆操作", transform_cube)
    check("material 读写", material_cube)
    check("parent 保持世界位置", parent_keeps_world_position)
    check("duplicate", duplicate_cube)
    check("snapshot", snapshot_sees_them)
    check("delete + restore", delete_and_restore)
    check("undo chunk", undo_chunk_works)

    if cleanup:
        for node in (cmds.ls(type="transform", long=True) or []):
            if node not in original:
                try:
                    cmds.delete(node)
                except Exception:
                    pass
        for leftover in ("st_mat", "st_matSG"):
            if cmds.objExists(leftover):
                try:
                    cmds.delete(leftover)
                except Exception:
                    pass

    print("\n=== harness Maya 自检 ===")
    for label, ok, detail in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  <- {detail}" if detail else ""))
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"=== {passed} / {len(results)} ===\n")
    return passed == len(results)


# --------------------------------------------------------------------------- #
# 传输
# --------------------------------------------------------------------------- #


def _send(conn: socket.socket, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    conn.sendall(struct.pack("!I", len(data)) + data)


def _recv_exact(conn: socket.socket, size: int) -> bytes | None:
    buffer = b""
    while len(buffer) < size:
        chunk = conn.recv(size - len(buffer))
        if not chunk:
            return None
        buffer += chunk
    return buffer


def _recv(conn: socket.socket) -> dict[str, Any] | None:
    header = _recv_exact(conn, 4)
    if header is None:
        return None
    (length,) = struct.unpack("!I", header)
    body = _recv_exact(conn, length)
    if body is None:
        return None
    return json.loads(body.decode("utf-8"))


def _handle_client(conn: socket.socket) -> None:
    with conn:
        while not _stop.is_set():
            try:
                message = _recv(conn)
            except (ConnectionError, json.JSONDecodeError):
                return
            if message is None:
                return
            try:
                # maya.cmds 只能在主线程执行
                outcome = mu.executeInMainThreadWithResult(
                    _dispatch, message["op"], dict(message.get("args") or {})
                )
                _send(conn, {"ok": True, **outcome})
            except Exception as exc:  # 把错误原样带回客户端，便于循环修
                _send(
                    conn,
                    {
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                        "traceback": traceback.format_exc(limit=3),
                    },
                )


def _serve(port: int) -> None:
    global _server
    _server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    _server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    _server.bind((_HOST, port))
    _server.listen(8)
    print(f"[infHeart-harness] bridge listening on {_HOST}:{port}")
    while not _stop.is_set():
        try:
            conn, _ = _server.accept()
        except OSError:
            break
        threading.Thread(target=_handle_client, args=(conn,), daemon=True).start()


def start_bridge(port: int = 7002) -> None:
    """在本机后台线程启动 bridge。"""
    _stop.clear()
    threading.Thread(target=_serve, args=(port,), daemon=True).start()


def stop_bridge() -> None:
    _stop.set()
    if _server is not None:
        try:
            _server.close()
        except OSError:
            pass
    print("[infHeart-harness] bridge stopped")
