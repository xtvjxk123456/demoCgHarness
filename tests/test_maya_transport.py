"""传输层测试：不依赖 Maya，守住 bridge 的帧协议和错误语义。"""

from __future__ import annotations

import json
import socket
import struct
import threading
import time
import unittest
from typing import Any
from unittest import mock

from adapters.maya import MayaHost
from harness.adapter import AdapterError


def _recv_exact(conn: socket.socket, size: int) -> bytes | None:
    buffer = b""
    while len(buffer) < size:
        chunk = conn.recv(size - len(buffer))
        if not chunk:
            return None
        buffer += chunk
    return buffer


class FakeBridge:
    """只实现一连接一请求的最小 TCP 服务端。"""

    def __init__(
        self,
        response: dict[str, Any] | None,
        delay: float = 0.0,
        read_request: bool = True,
    ) -> None:
        self.response = response
        self.delay = delay
        self.read_request = read_request
        self.received: dict[str, Any] | None = None
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        try:
            conn, _ = self._sock.accept()
            with conn:
                if self.read_request:
                    header = _recv_exact(conn, 4)
                    if header is None:
                        return
                    (length,) = struct.unpack("!I", header)
                    body = _recv_exact(conn, length)
                    if body is None:
                        return
                    self.received = json.loads(body.decode("utf-8"))
                if self.delay:
                    time.sleep(self.delay)
                if self.response is not None:
                    data = json.dumps(self.response).encode("utf-8")
                    conn.sendall(struct.pack("!I", len(data)) + data)
        except OSError:
            pass
        finally:
            try:
                self._sock.close()
            except OSError:
                pass

    def join(self, timeout: float = 3.0) -> None:
        self._thread.join(timeout)


class MayaTransportTest(unittest.TestCase):
    def test_roundtrip(self) -> None:
        bridge = FakeBridge({"ok": True, "result": [{"name": "box"}], "inverse": None})
        host = MayaHost(port=bridge.port, timeout=5)
        result, inverse = host.apply("snapshot", {"limit": 10})
        self.assertEqual(result, [{"name": "box"}])
        self.assertIsNone(inverse)
        bridge.join()
        self.assertEqual(bridge.received, {"op": "snapshot", "args": {"limit": 10}})

    def test_error_response(self) -> None:
        bridge = FakeBridge({"ok": False, "error": "boom"})
        host = MayaHost(port=bridge.port, timeout=5)
        with self.assertRaises(AdapterError) as ctx:
            host.apply("snapshot", {})
        self.assertIn("boom", str(ctx.exception))
        bridge.join()

    def test_timeout_message(self) -> None:
        # 接住连接但不回包，模拟 bridge 在批处理模式下主线程不执行
        bridge = FakeBridge(response=None, delay=1.0)
        host = MayaHost(port=bridge.port, timeout=0.3)
        with self.assertRaises(AdapterError) as ctx:
            host.apply("snapshot", {})
        self.assertIn("没有响应", str(ctx.exception))
        bridge.join()

    def test_connection_refused_message(self) -> None:
        # Windows 上连接未监听端口有时会走超时分支，这里直接模拟拒绝，避免环境差异
        host = MayaHost(port=1, timeout=0.5)
        with mock.patch(
            "adapters.maya.socket.create_connection", side_effect=ConnectionRefusedError("nope")
        ):
            with self.assertRaises(AdapterError) as ctx:
                host.apply("snapshot", {})
        self.assertIn("连不上", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
