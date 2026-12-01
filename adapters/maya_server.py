"""在 Maya 里运行的服务端（B 架构：循环在进程外，Maya 只做执行）。

用法：在 Maya 的 Script Editor（Python 标签）里执行

    exec(open(r"C:\\code\\无限之心复刻\\adapters\\maya_server.py", encoding="utf-8").read())
    start_bridge(7002)

然后另开一个终端：

    python -m harness.cli demo --adapter maya --port 7002

协议：4 字节大端长度 + UTF-8 JSON，避开 commandPort 的 4096 字符限制与 MEL 解析。
每个请求都在主线程执行（maya.cmds 不允许跨线程），并包在独立 undo chunk 里。

注意：本文件尚未在真 Maya 上验证，只做了防御性处理。第一次用请先在空场景里试。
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


def _resolve(ref: str) -> str:
    if not ref:
        raise ValueError("空的物体引用")
    found = cmds.ls(ref, long=True) or []
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        exact = [n for n in found if n.rsplit("|", 1)[-1] == ref]
        if len(exact) == 1:
            return exact[0]
        raise ValueError(f"引用不唯一，请用完整路径: {ref} -> {found[:5]}")
    matches = [n for n in (cmds.ls(type="transform", long=True) or []) if n.rsplit("|", 1)[-1] == ref]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"找不到物体: {ref}")
    raise ValueError(f"名字不唯一，请用完整路径: {ref}")


def _kind_of(node: str) -> str:
    shapes = cmds.listRelatives(node, shapes=True, fullPath=True) or []
    for shape in shapes:
        node_type = cmds.nodeType(shape)
        if node_type in ("mesh", "nurbsSurface"):
            return "mesh"
        if node_type.endswith("Light"):
            return "light"
        if node_type == "camera":
            return "camera"
    return "group"


def _material_of(node: str) -> str | None:
    engines = cmds.listConnections(node, type="shadingEngine") or []
    if not engines:
        return None
    name = engines[0]
    return name[:-2] if name.endswith("SG") else name


def _node(node: str) -> dict[str, Any]:
    long_name = _long_name(node)
    translate = _vec_out(cmds.xform(long_name, q=True, ws=True, t=True))
    rotate = cmds.xform(long_name, q=True, ws=True, ro=True)
    scale = cmds.xform(long_name, q=True, r=True, s=True)
    parent = cmds.listRelatives(long_name, parent=True, fullPath=True) or []
    return {
        "id": long_name,
        "name": long_name.rsplit("|", 1)[-1],
        "kind": _kind_of(long_name),
        "translate": translate,
        "rotate": [float(v) for v in rotate],
        "scale": [float(v) for v in scale],
        "material": _material_of(long_name),
        "parent": parent[0] if parent else None,
        "attrs": {},
    }


def _capture(node: str) -> dict[str, Any]:
    data = _node(node)
    data.pop("id", None)
    data.pop("parent", None)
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
    id: str | None = None,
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
    if parent:
        cmds.parent(node, _resolve(parent), relative=True)

    long_name = _long_name(node)
    return _node(long_name), {"op": "delete", "args": {"id": long_name}}


def _op_delete(id: str) -> tuple[None, dict[str, Any] | None]:
    node = _resolve(id)
    subtree = [node] + (cmds.listRelatives(node, allDescendents=True, fullPath=True) or [])
    # 父在前、子在后，重建时顺序才对
    restore: list[dict[str, Any]] = []
    for name in subtree:
        data = _capture(name)
        restore.append({"name": data.pop("name"), **data})
    cmds.delete(node)
    return None, {"op": "restore", "args": {"nodes": restore}}


def _op_restore(nodes: list[dict[str, Any]]) -> tuple[None, None]:
    for item in nodes:
        _op_create(**item)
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
        if not cmds.objExists(material):
            cmds.shadingNode("lambert", asShader=True, name=material)
            cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f"{material}SG")
            cmds.connectAttr(f"{material}.outColor", f"{material}SG.surfaceShader", f=True)
        cmds.sets(node, edit=True, forceElement=f"{material}SG")
    # 反向只能恢复「原有材质」，无法恢复「原本没有材质」的状态，属已知限制
    return _node(node), ({"op": "material", "args": {"id": node, "material": before}} if before else None)


def _op_parent(id: str, parent: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    node = _resolve(id)
    before = (cmds.listRelatives(node, parent=True, fullPath=True) or [None])[0]
    if parent:
        cmds.parent(node, _resolve(parent), relative=True)
    else:
        cmds.parent(node, world=True, relative=True)
    return _node(node), {"op": "parent", "args": {"id": node, "parent": before}}


def _op_duplicate(id: str, name: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    node = _resolve(id)
    copy = cmds.duplicate(node, name=name)[0]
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


def _dispatch(op: str, args: dict[str, Any]) -> dict[str, Any]:
    handler = _OPS.get(op)
    if handler is None:
        raise ValueError(f"未知操作: {op}")
    writable = op not in ("inspect", "snapshot")
    if writable:
        cmds.undoInfo(openChunk=True, chunkName=f"agent:{op}")
    try:
        result, inverse = handler(**args)
    finally:
        if writable:
            cmds.undoInfo(closeChunk=True)
    return {"result": result, "inverse": inverse}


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
    """在后台线程启动 bridge。"""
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
