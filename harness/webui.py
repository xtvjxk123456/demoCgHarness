"""零依赖本地 Web 面板：把 AgentLoop 包成可点按的瘦客户端。

只绑 127.0.0.1，不引入第三方库。循环仍在普通 Python 进程里，
Maya 只通过现有的 bridge 执行。

用法：
    python -m harness.webui
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from adapters.fake import FakeHost
from harness.config import load_llm_config, save_llm_config as write_llm_config
from harness.llm import OpenAICompatLLM, ScriptedLLM
from harness.loop import AgentLoop
from harness.model import Plan
from harness.policy import Policy
from harness.registry import ToolRegistry
from harness.skills import load_skills
from harness.undo import UndoStack

ROOT = Path(__file__).resolve().parents[1]
IDLE = "idle"
RUNNING = "running"
WAITING = "awaiting_approval"
DONE = "done"
CANCELLED = "cancelled"
ERROR = "error"


class Session:
    """一次面板会话：同一时间只跑一个 AgentLoop。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []
        self._seq = 0
        self._status = IDLE
        self._error = ""
        self._undo_depth = 0
        self._trash_supported = False

        self._thread: threading.Thread | None = None
        self._loop: AgentLoop | None = None
        self._adapter: Any = None

        self._approval_gate: threading.Event | None = None
        self._approved: bool | None = None
        self._steer_queue: list[str] = []
        self._stop_requested = False

    # ------------------------------------------------------------ #
    # 给 HTTP 层用的接口
    # ------------------------------------------------------------ #

    def start(self, config: dict[str, Any]) -> tuple[bool, str]:
        goal = str(config.get("goal") or "").strip()
        adapter = str(config.get("adapter") or "fake")
        llm = str(config.get("llm") or "scripted")
        mode = str(config.get("mode") or "plan")
        auto = bool(config.get("auto"))
        try:
            port = int(config.get("port") or 7002)
        except (TypeError, ValueError):
            return False, "端口必须是整数"

        if not goal:
            return False, "目标不能为空"
        if adapter not in ("fake", "fake-cm", "maya"):
            return False, f"未知宿主: {adapter}"
        if llm not in ("scripted", "openai"):
            return False, f"未知模型: {llm}"
        if mode not in ("plan", "react"):
            return False, f"未知模式: {mode}"

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False, "已有任务在运行"
            self._events = []
            self._status = RUNNING
            self._error = ""
            self._undo_depth = 0
            self._trash_supported = False
            self._approval_gate = None
            self._approved = None
            self._steer_queue = []
            self._stop_requested = False
            self._loop = None
            self._adapter = None

        cfg = {
            "goal": goal,
            "adapter": adapter,
            "port": port,
            "llm": llm,
            "mode": mode,
            "auto": auto,
        }
        self._thread = threading.Thread(target=self._run, args=(cfg,), daemon=True)
        self._thread.start()
        return True, ""

    def approve(self, approved: bool) -> tuple[bool, str]:
        with self._lock:
            if self._status != WAITING or self._approval_gate is None:
                return False, "当前没有等待批准的计划"
            self._approved = bool(approved)
            self._approval_gate.set()
            self._status = RUNNING
        return True, ""

    def steer(self, text: str) -> tuple[bool, str]:
        text = str(text).strip()
        if not text:
            return False, "插话不能为空"
        with self._lock:
            if self._status not in (RUNNING, WAITING):
                return False, "当前没有在运行"
            self._steer_queue.append(text)
        return True, ""

    def stop(self) -> tuple[bool, str]:
        """协作式停止：在当前步骤结束后退出；长模型/宿主调用无法中途打断。"""
        with self._lock:
            if self._status not in (RUNNING, WAITING):
                return False, "当前没有在运行"
            self._stop_requested = True
            gate = self._approval_gate
        if gate is not None:
            with self._lock:
                self._approved = False
            gate.set()
        return True, "已请求停止，将在当前步骤结束后退出"

    def _should_stop(self) -> bool:
        with self._lock:
            return self._stop_requested

    def get_llm_config(self) -> dict[str, Any]:
        conf = load_llm_config()
        # 面板只展示是否已有 Key，避免把密钥再回传到浏览器/日志里
        conf["has_key"] = bool(conf.get("api_key"))
        conf.pop("api_key", None)
        return conf

    def save_llm_config(self, config: dict[str, Any]) -> tuple[bool, str]:
        try:
            path = write_llm_config(config)
        except OSError as exc:
            return False, f"保存配置失败: {exc}"
        return True, f"已保存到 {path.name}"

    def test_llm(self, config: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
        conf = load_llm_config()
        if config:
            for key in ("base_url", "api_key", "model", "timeout"):
                if key in config and config[key] not in (None, ""):
                    conf[key] = config[key]
                elif key in config and key == "api_key" and config[key] == "":
                    # 面板留空表示沿用已保存的 Key
                    pass
        try:
            llm = OpenAICompatLLM(
                base_url=str(conf.get("base_url") or ""),
                api_key=str(conf.get("api_key") or ""),
                model=str(conf.get("model") or ""),
                timeout=conf.get("timeout"),
            )
            reply = llm.ping()
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}", {}
        return True, "", {"model": llm.model, "reply": reply[:120]}

    def undo(self) -> tuple[bool, str]:
        with self._lock:
            if self._status in (RUNNING, WAITING):
                return False, "运行中不能撤销"
            loop = self._loop
        if loop is None:
            return False, "还没有可撤销的运行"
        labels = loop.undo.undo(1)
        with self._lock:
            self._undo_depth = loop.undo.depth
        self._emit("undo", {"labels": labels})
        return True, ""

    def redo(self) -> tuple[bool, str]:
        with self._lock:
            if self._status in (RUNNING, WAITING):
                return False, "运行中不能重做"
            loop = self._loop
        if loop is None:
            return False, "还没有可重做的运行"
        labels = loop.undo.redo(1)
        with self._lock:
            self._undo_depth = loop.undo.depth
        self._emit("redo", {"labels": labels})
        return True, ""

    def empty_trash(self) -> tuple[bool, str]:
        with self._lock:
            if self._status in (RUNNING, WAITING):
                return False, "运行中不能清空回收站"
            adapter = self._adapter
            supported = self._trash_supported
        if not supported or adapter is None:
            return False, "当前宿主不支持清空回收站"
        adapter.empty_trash()
        self._emit("trash", {"message": "回收站已清空"})
        return True, ""

    def check(self, config: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        """测试宿主连接；Maya 用较短超时，避免卡住面板。"""
        adapter_name = str(config.get("adapter") or "fake")
        try:
            port = int(config.get("port") or 7002)
        except (TypeError, ValueError):
            return False, "端口必须是整数", {}
        if adapter_name not in ("fake", "fake-cm", "maya"):
            return False, f"未知宿主: {adapter_name}", {}
        try:
            if adapter_name == "maya":
                from adapters.maya import MayaHost

                adapter = MayaHost(port=port, timeout=5)
            else:
                adapter = self._make_adapter({"adapter": adapter_name, "port": port})
            nodes = adapter.apply("snapshot", {})[0] or []
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}", {}

        names = [n.get("name") for n in nodes if isinstance(n, dict)]
        return True, "", {
            "host": getattr(adapter, "label", adapter_name),
            "count": len(nodes),
            "names": names[:20],
            "nodes": nodes[:200],
        }

    def snapshot(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self._status,
                "error": self._error,
                "undo_depth": self._undo_depth,
                "trash": self._trash_supported,
                "seq": self._seq,
                "events": [e for e in self._events if e["seq"] > since],
            }

    # ------------------------------------------------------------ #
    # 后台执行
    # ------------------------------------------------------------ #

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._seq += 1
            self._events.append({"seq": self._seq, "event": event, "payload": payload})
            if len(self._events) > 2000:
                self._events = self._events[-1000:]
        if event in ("step_done", "step_error", "done", "undo", "redo", "trash"):
            self._refresh_scene()

    def _refresh_scene(self) -> None:
        """每步之后抓一次快照，让面板能看见 fake/Maya 的实际场景。"""
        with self._lock:
            adapter = self._adapter
        if adapter is None:
            return
        try:
            nodes = adapter.apply("snapshot", {})[0] or []
        except Exception:
            return
        with self._lock:
            self._seq += 1
            self._events.append(
                {"seq": self._seq, "event": "scene", "payload": {"nodes": nodes}}
            )
            if len(self._events) > 2000:
                self._events = self._events[-1000:]

    def _approve(self, plan: Plan) -> bool:
        gate = threading.Event()
        with self._lock:
            self._approval_gate = gate
            self._approved = None
            self._status = WAITING
        # 人可能走开一会儿；等太久就按拒绝处理，避免线程永远挂着
        if not gate.wait(timeout=600):
            with self._lock:
                self._approved = False
        with self._lock:
            return bool(self._approved)

    def _steer(self) -> list[str]:
        with self._lock:
            items = list(self._steer_queue)
            self._steer_queue.clear()
        return items

    def _make_adapter(self, cfg: dict[str, Any]) -> Any:
        if cfg["adapter"] == "fake":
            return FakeHost(units_per_meter=1.0, label="fake-m")
        if cfg["adapter"] == "fake-cm":
            return FakeHost(units_per_meter=100.0, label="fake-cm")
        from adapters.maya import MayaHost

        return MayaHost(port=cfg["port"])

    def _run(self, cfg: dict[str, Any]) -> None:
        try:
            adapter = self._make_adapter(cfg)
            skills = load_skills(ROOT / "skills")
            undo = UndoStack(adapter)
            registry = ToolRegistry(adapter, undo, skills)
            llm = OpenAICompatLLM.from_config() if cfg["llm"] == "openai" else ScriptedLLM()
            policy = Policy(mode="auto" if cfg["auto"] else "approve_writes")
            loop = AgentLoop(adapter, llm, registry, undo, policy, skills, self._emit)

            with self._lock:
                self._loop = loop
                self._adapter = adapter
                self._trash_supported = hasattr(adapter, "empty_trash")

            self._emit(
                "host",
                {
                    "label": getattr(adapter, "label", cfg["adapter"]),
                    "name": getattr(adapter, "name", cfg["adapter"]),
                    "units_per_meter": getattr(adapter, "units_per_meter", None),
                },
            )

            if cfg["mode"] == "react":
                result = loop.run_react(
                    cfg["goal"],
                    approve=self._approve,
                    steer=self._steer,
                    should_stop=self._should_stop,
                )
            else:
                result = loop.run(
                    cfg["goal"],
                    approve=self._approve,
                    steer=self._steer,
                    should_stop=self._should_stop,
                )

            with self._lock:
                self._undo_depth = loop.undo.depth
                if result.cancelled:
                    self._status = CANCELLED
                elif result.ok:
                    self._status = DONE
                else:
                    self._status = ERROR
                    self._error = "有步骤失败，查看日志"
        except Exception as exc:  # 启动失败也要反馈到面板
            message = f"{type(exc).__name__}: {exc}"
            with self._lock:
                self._status = ERROR
                self._error = message
            self._emit("error", {"error": message})


HTML = (Path(__file__).with_name("ui.html")).read_text(encoding="utf-8")


class Handler(BaseHTTPRequestHandler):
    session: Session

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _send_json(self, body: dict[str, Any], code: int = 200) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("请求体必须用 UTF-8 编码") from exc
        return json.loads(text or "{}")

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            data = HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/health":
            self._send_json({"ok": True, "service": "harness.webui"})
            return
        if path == "/api/config":
            self._send_json({"ok": True, "config": self.session.get_llm_config()})
            return
        if path == "/api/state":
            query = parse_qs(urlparse(self.path).query)
            try:
                since = int(query.get("since", ["0"])[0])
            except ValueError:
                since = 0
            self._send_json(self.session.snapshot(since))
            return
        self._send_json({"ok": False, "error": "未知路径"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self._read_json()
            if path == "/api/run":
                ok, message = self.session.start(body)
            elif path == "/api/approve":
                ok, message = self.session.approve(bool(body.get("approved")))
            elif path == "/api/steer":
                ok, message = self.session.steer(str(body.get("text") or ""))
            elif path == "/api/stop":
                ok, message = self.session.stop()
            elif path == "/api/config":
                ok, message = self.session.save_llm_config(body)
            elif path == "/api/test_llm":
                ok, message, info = self.session.test_llm(body)
                if ok:
                    self._send_json({"ok": True, **info})
                else:
                    self._send_json({"ok": False, "error": message}, 409)
                return
            elif path == "/api/undo":
                ok, message = self.session.undo()
            elif path == "/api/redo":
                ok, message = self.session.redo()
            elif path == "/api/empty_trash":
                ok, message = self.session.empty_trash()
            elif path == "/api/check":
                ok, message, info = self.session.check(body)
                if ok:
                    self._send_json({"ok": True, **info})
                else:
                    self._send_json({"ok": False, "error": message}, 409)
                return
            else:
                self._send_json({"ok": False, "error": "未知接口"}, 404)
                return
            self._send_json({"ok": True} if ok else {"ok": False, "error": message},
                            200 if ok else 409)
        except (json.JSONDecodeError, ValueError) as exc:
            self._send_json({"ok": False, "error": str(exc) or "请求不是合法 JSON"}, 400)
        except Exception as exc:
            self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harness.webui")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    session = Session()
    Handler.session = session
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as exc:
        print(f"面板端口 {args.port} 不可用: {exc}")
        return 2

    url = f"http://127.0.0.1:{args.port}/"
    print(f"[harness] panel: {url}", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
