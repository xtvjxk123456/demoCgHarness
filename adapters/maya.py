"""Maya 宿主适配器（进程外循环这一侧的客户端）。

对应 adapters/maya_server.py 里跑在 Maya 内的 bridge。
单位：Maya 默认厘米，所以 units_per_meter = 100。
已在 Maya 2022 上验证 selftest 与完整 demo；首次使用仍建议先跑一次 snapshot 确认链路。
"""

from __future__ import annotations

import json
import socket
import struct
from typing import Any

from harness.adapter import AdapterError
from harness.ops import OPS


class MayaHost:
    name = "maya"
    units_per_meter = 100.0

    def __init__(self, host: str = "127.0.0.1", port: int = 7002, timeout: float = 120.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.label = f"maya:{host}:{port}"

    def supports(self) -> set[str]:
        return set(OPS)

    def apply(self, op: str, args: dict[str, Any]) -> tuple[Any, dict[str, Any] | None]:
        response = self._request({"op": op, "args": args})
        if not response.get("ok"):
            raise AdapterError(response.get("error") or "Maya 端返回未知错误")
        return response.get("result"), response.get("inverse")

    def empty_trash(self) -> None:
        """永久清空 Maya 的隐藏回收站；不可撤销。"""
        response = self._request({"op": "__empty_trash__", "args": {}})
        if not response.get("ok"):
            raise AdapterError(response.get("error") or "清空回收站失败")

    # ------------------------------------------------------------ #

    def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as conn:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                conn.sendall(struct.pack("!I", len(data)) + data)
                header = self._recv_exact(conn, 4)
                if header is None:
                    raise AdapterError("连接被关闭，没有收到响应头")
                (length,) = struct.unpack("!I", header)
                body = self._recv_exact(conn, length)
                if body is None:
                    raise AdapterError("连接被关闭，响应体不完整")
        except TimeoutError as exc:
            raise AdapterError(
                f"已连上 Maya bridge（{self.host}:{self.port}），但 {self.timeout:g}s 没有响应。"
                "常见原因：bridge 跑在 mayapy/批处理模式，主线程不会执行；"
                "请在 Maya GUI 里执行 start_bridge。"
            ) from exc
        except (ConnectionRefusedError, OSError) as exc:
            raise AdapterError(
                f"连不上 Maya bridge（{self.host}:{self.port}）。"
                f"确认 Maya 里已执行 start_bridge({self.port})。原始错误: {exc}"
            ) from exc
        return json.loads(body.decode("utf-8"))

    @staticmethod
    def _recv_exact(conn: socket.socket, size: int) -> bytes | None:
        buffer = b""
        while len(buffer) < size:
            chunk = conn.recv(size - len(buffer))
            if not chunk:
                return None
            buffer += chunk
        return buffer
