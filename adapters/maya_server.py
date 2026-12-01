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

# 软删除的隐藏回收站。放这里是为了让 delete 可逆，又不丢几何/历史/连接。
TRASH_GROUP = "__harness_trash__"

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


def _is_trashed(long_name: str) -> bool:
    return TRASH_GROUP in long_name.strip("|").split("|")


def _is_startup_camera(node: str) -> bool:
    # persp/front/side/top 是 Maya 自带的，不该出现在场景摘要里
    for shape in _shapes(node):
        if cmds.nodeType(shape) == "camera" and cmds.camera(shape, q=True, startupCamera=True):
            return True
    return False


def _ensure_trash() -> str:
    if not cmds.objExists(TRASH_GROUP):
        node = cmds.group(empty=True, name=TRASH_GROUP, world=True)
        cmds.setAttr(f"{node}.visibility", 0)
    return _long_name(TRASH_GROUP)


def empty_trash() -> None:
    """永久删除回收站里的东西；不可撤销，清空后对应的删除也不能再 undo。"""
    if cmds.objExists(TRASH_GROUP):
        cmds.delete(TRASH_GROUP)


def _resolve(ref: str, allow_trash: bool = False) -> str:
    if not ref:
        raise ValueError("空的物体引用")
    found = cmds.ls(ref, long=True) or []
    if not allow_trash:
        visible = [n for n in found if not _is_trashed(n)]
        if not visible and found:
            raise ValueError(f"物体已删除（在回收站里）: {ref}")
        found = visible
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        exact = [n for n in found if _short_name(n) == ref]
        if len(exact) == 1:
            return exact[0]
        raise ValueError(f"引用不唯一，请用完整路径: {ref} -> {found[:5]}")
    transforms = cmds.ls(type="transform", long=True) or []
    matches = [
        n for n in transforms if _short_name(n) == ref and (allow_trash or not _is_trashed(n))
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        if any(_short_name(n) == ref for n in transforms):
            raise ValueError(f"物体已删除（在回收站里）: {ref}")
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


def _assign_material(node: str, material: str | None) -> None:
    if material is None:
        # 清除材质 = 回到 Maya 的默认 shading group；这样 material 的逆操作也能还原「无材质」
        for target in _shapes(node) or [node]:
            cmds.sets(target, edit=True, forceElement="initialShadingGroup")
        return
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
    """软删除：移进隐藏回收站，保留原节点（几何/历史/连接都不动）。"""
    node = _resolve(id)
    if _is_startup_camera(node):
        raise ValueError("不能删除 Maya 的启动相机")
    before = (cmds.listRelatives(node, parent=True, fullPath=True) or [None])[0]
    moved = cmds.parent(node, _ensure_trash(), absolute=True)[0]
    moved = _long_name(moved)
    return None, {"op": "restore", "args": {"id": moved, "parent": before}}


def _op_restore(id: str, parent: str | None = None) -> tuple[None, dict[str, Any]]:
    """内部逆操作：把回收站里的节点移回原父级（或世界）。不作为工具暴露。"""
    node = _resolve(id, allow_trash=True)
    target = None
    if parent:
        try:
            target = _resolve(parent)
        except ValueError:
            target = None  # 原父级已被删/在回收站里，退回世界
    if target:
        moved = cmds.parent(node, target, absolute=True)[0]
    else:
        moved = cmds.parent(node, world=True)[0]
    moved = _long_name(moved)
    return None, {"op": "delete", "args": {"id": moved}}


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


def _op_material(id: str, material: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    node = _resolve(id)
    before = _material_of(node)
    _assign_material(node, material)
    return _node(node), {"op": "material", "args": {"id": node, "material": before}}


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
        if _is_trashed(name) or _is_startup_camera(name):
            continue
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
    if op == "__empty_trash__":
        # 维护动作，不进工具空间：没有逆操作，清空后相关 delete 不能 undo
        empty_trash()
        return {"result": None, "inverse": None}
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
        _, assign = call("material", {"id": "st_cube", "material": "st_mat"})
        actual = _material_of(_resolve("st_cube"))
        assert actual == "st_mat", f"读回来是 {actual}"

        # 清空材质，再撤销回 st_mat
        _, clear = call("material", {"id": "st_cube", "material": None})
        assert _material_of(_resolve("st_cube")) is None, "材质没清掉"
        _dispatch(clear["op"], clear["args"])
        assert _material_of(_resolve("st_cube")) == "st_mat", "撤销清空后没回到 st_mat"

        # 再撤销最初的赋值，应该回到「无材质」
        _dispatch(assign["op"], assign["args"])
        assert _material_of(_resolve("st_cube")) is None, "撤销赋值后没回到无材质"
        _dispatch("material", {"id": "st_cube", "material": "st_mat"})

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
        assert not ({"persp", "front", "side", "top"} & names), f"启动相机混进快照: {sorted(names)}"
        assert TRASH_GROUP not in names, f"回收站混进快照: {sorted(names)}"

    def delete_and_restore() -> None:
        def snapshot_names() -> set[str]:
            nodes, _ = call("snapshot", {})
            return {n["name"] for n in nodes}

        _dispatch("delete", {"id": "st_cube_copy"})
        assert "st_cube_copy" not in snapshot_names(), "删除后快照里还能看到"
        try:
            _resolve("st_cube_copy")
        except ValueError:
            pass
        else:
            raise AssertionError("已删除的物体还能被解析")

        _, inverse = call("delete", {"id": "st_group"})
        assert "st_group" not in snapshot_names(), "删除 group 没生效"
        payload = _dispatch(inverse["op"], inverse["args"])  # restore 逆操作
        assert "st_group" in snapshot_names(), "restore 没把 group 恢复"
        assert "st_cube" in snapshot_names(), "restore 没把子物体恢复"
        parent = cmds.listRelatives("st_cube", parent=True) or []
        assert parent and parent[0] == "st_group", f"父子关系没恢复，现在是 {parent}"

        # redo：restore 返回的 delete 逆操作应该能再删一次，然后再撤销
        redo = payload["inverse"]
        assert redo and redo["op"] == "delete", f"restore 没给出可重做的逆操作: {redo}"
        payload2 = _dispatch(redo["op"], redo["args"])
        assert "st_group" not in snapshot_names(), "redo 没把 group 收回回收站"
        _dispatch(payload2["inverse"]["op"], payload2["inverse"]["args"])
        assert "st_group" in snapshot_names(), "再次撤销没把 group 恢复"

    def undo_chunk_works() -> None:
        _dispatch("create", {"kind": "mesh", "name": "st_undo"})
        assert cmds.objExists("st_undo")
        cmds.undo()  # 一个 chunk = 一次撤销
        assert not cmds.objExists("st_undo"), "undo chunk 没有把整个操作退掉"

    def empty_trash_works() -> None:
        empty_trash()
        assert not cmds.objExists(TRASH_GROUP), "回收站没清掉"
        try:
            _resolve("st_cube_copy", allow_trash=True)
        except ValueError:
            pass
        else:
            raise AssertionError("清空回收站后还能找到 st_cube_copy")

    check("create", create_cube)
    check("transform + 逆操作", transform_cube)
    check("material 读写 + 逆操作", material_cube)
    check("parent 保持世界位置", parent_keeps_world_position)
    check("duplicate", duplicate_cube)
    check("snapshot", snapshot_sees_them)
    check("delete + restore + redo", delete_and_restore)
    check("empty trash", empty_trash_works)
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


def _serve(server: socket.socket) -> None:
    while not _stop.is_set():
        try:
            conn, _ = server.accept()
        except OSError:
            break
        threading.Thread(target=_handle_client, args=(conn,), daemon=True).start()


def start_bridge(port: int = 7002) -> None:
    """在本机后台线程启动 bridge。

    只能在有 GUI 的 Maya 里用：批处理模式没有主线程事件循环，
    executeInMainThreadWithResult 不会返回，请求会永远挂住。
    """
    global _server

    if cmds.about(batch=True):
        raise RuntimeError(
            "start_bridge 只能在有 GUI 的 Maya 里运行；"
            "mayapy/批处理模式没有主线程事件循环，请求会挂住。"
        )

    _stop.clear()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind((_HOST, port))
        server.listen(8)
    except OSError as exc:
        server.close()
        raise RuntimeError(f"bridge 端口 {port} 启动失败: {exc}") from exc

    _server = server
    print(f"[infHeart-harness] bridge listening on {_HOST}:{port}")
    threading.Thread(target=_serve, args=(server,), daemon=True).start()


def bridge_running(port: int = 7002, host: str = _HOST) -> bool:
    """探测端口是否已有 bridge 在监听（不发送请求）。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(0.25)
    try:
        probe.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        try:
            probe.close()
        except OSError:
            pass


def ensure_bridge(port: int = 7002) -> bool:
    """幂等启动：已在监听就复用，否则重启到指定端口。

    返回 True 表示这次真的启动了新 bridge。
    """
    if bridge_running(port):
        return False
    global _server
    if _server is not None:
        stop_bridge()
    start_bridge(port)
    return True


def stop_bridge() -> None:
    _stop.set()
    if _server is not None:
        try:
            _server.close()
        except OSError:
            pass
    print("[infHeart-harness] bridge stopped")
