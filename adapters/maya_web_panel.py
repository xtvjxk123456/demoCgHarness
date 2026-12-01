"""Maya 原生停靠壳：用 QtWebEngine 载入本地 Web 工作台。

分工：
- 这个文件只做 Maya 侧的事：停靠、启动 bridge、启动外部后端、把 Maya
  的「选中/定位」能力通过 QWebChannel 暴露给页面。
- harness 循环、LLM、撤销栈全部在外部 Python 进程里跑，不占用 Maya 的
  Python 3.7，也不在 Maya 线程里做计算。

启动方式（Maya Script Editor，Python 标签）：

    import sys
    sys.path.insert(0, r"D:\\Code\\demoCgHarness")
    from adapters.maya_web_panel import show
    show()

可选热键：

    from adapters.maya_web_panel import install_hotkey
    install_hotkey()
"""

from __future__ import annotations

import html
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, List, Optional

from PySide2 import QtCore, QtGui, QtWidgets
from PySide2.QtWebChannel import QWebChannel
from PySide2.QtWebEngineWidgets import QWebEngineView

try:  # 只在 Maya 内可用；独立 Qt 测试时不导入
    import maya.cmds as cmds
except Exception:  # pragma: no cover - 仅 Maya 环境
    cmds = None

try:
    from maya.app.general.mayaMixin import MayaQWidgetDockableMixin
except Exception:  # pragma: no cover - 仅 Maya 环境
    class MayaQWidgetDockableMixin(object):
        pass


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BACKEND_PORT = 8765
DEFAULT_MAYA_PORT = 7002

LOADING_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><style>
  html,body{height:100%;margin:0;background:#0a0e15;color:#e8eef9;
    font-family:"Segoe UI","Microsoft YaHei UI",sans-serif}
  .wrap{height:100%;display:flex;align-items:center;justify-content:center;flex-direction:column;gap:14px}
  .logo{width:54px;height:54px;border-radius:16px;display:grid;place-items:center;
    font-size:32px;color:#dbe7ff;border:1px solid rgba(122,162,255,.35);
    background:linear-gradient(135deg,rgba(122,162,255,.28),rgba(167,139,250,.24))}
  h1{font-size:16px;margin:0;font-weight:600}
  p{color:#8fa0b8;font-size:12px;margin:0}
  .bar{width:180px;height:3px;border-radius:3px;background:#172233;overflow:hidden}
  .bar i{display:block;width:40%;height:100%;border-radius:3px;
    background:linear-gradient(90deg,#7aa2ff,#a78bfa);animation:run 1.2s ease-in-out infinite}
  @keyframes run{0%{transform:translateX(-120%)}100%{transform:translateX(320%)}}
</style></head><body><div class="wrap">
  <div class="logo">∞</div><h1>无限之心 · Maya</h1>
  <p>正在启动本地服务…</p><div class="bar"><i></i></div>
</div></body></html>"""

ERROR_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><style>
  html,body{height:100%;margin:0;background:#0a0e15;color:#e8eef9;
    font-family:"Segoe UI","Microsoft YaHei UI",sans-serif}
  .wrap{height:100%;display:flex;align-items:center;justify-content:center;padding:24px}
  .box{max-width:560px;border:1px solid #3a2430;background:#1a1118;border-radius:14px;padding:18px}
  h1{font-size:15px;margin:0 0 8px;color:#fb7185}
  p{color:#c9b6c0;font-size:12px;line-height:1.6;white-space:pre-wrap;word-break:break-word}
  code{font-family:Consolas,monospace;color:#ffd5dc}
</style></head><body><div class="wrap"><div class="box">
  <h1>无法启动工作台</h1><p>__MESSAGE__</p>
  <p>日志：<code>__LOG__</code></p>
  <p>在 Maya 的 Script Editor 里重新执行 show()，或设置环境变量
  <code>HARNESS_PYTHON</code> 指向 Python 3.10+ 的 python.exe。</p>
</div></div></body></html>"""


def _no_window_flags() -> int:
    if os.name == "nt":
        return 0x08000000  # CREATE_NO_WINDOW
    return 0


def _load_qwebchannel_js() -> str:
    resource = QtCore.QFile(":/qtwebchannel/qwebchannel.js")
    if not resource.open(QtCore.QIODevice.ReadOnly):
        return ""
    try:
        return bytes(resource.readAll()).decode("utf-8")
    finally:
        resource.close()


def _http_ok(port: int, path: str = "/api/health", timeout: float = 0.8) -> bool:
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:%d%s" % (port, path), timeout=timeout
        ) as response:
            return 200 <= response.status < 300
    except Exception:
        return False


def _python_version(cmd: List[str]) -> int:
    try:
        output = subprocess.check_output(
            cmd + ["-c", "import sys; print(sys.version_info[0]*100+sys.version_info[1])"],
            stderr=subprocess.DEVNULL,
            timeout=6,
            creationflags=_no_window_flags(),
        )
        return int(output.decode("utf-8", "ignore").strip() or 0)
    except Exception:
        return 0


def _candidate_pythons() -> List[List[str]]:
    candidates: List[List[str]] = []
    configured = os.environ.get("HARNESS_PYTHON")
    if configured:
        candidates.append([configured])
    candidates.extend([["py", "-3.12"], ["py", "-3.11"], ["py", "-3.10"]])
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            candidates.append([found])

    local = os.environ.get("LOCALAPPDATA")
    if local:
        for path in sorted(Path(local).glob("Programs/Python/Python3*/python.exe"), reverse=True):
            candidates.append([str(path)])
    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_name)
        if base:
            for path in sorted(Path(base).glob("Python3*/python.exe"), reverse=True):
                candidates.append([str(path)])
    for path in (Path("C:/Python310/python.exe"), Path("C:/Python311/python.exe")):
        if path.is_file():
            candidates.append([str(path)])

    seen = set()
    unique: List[List[str]] = []
    for candidate in candidates:
        key = " ".join(candidate).lower()
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def find_backend_python() -> List[str]:
    for candidate in _candidate_pythons():
        if _python_version(candidate) >= 310:
            return candidate
    return []


class MayaBridge(QtCore.QObject):
    """暴露给网页的 Maya 能力；槽会在 Maya 主线程执行。"""

    def __init__(self, panel: "MayaWebPanel") -> None:
        super().__init__()
        self._panel = panel

    @QtCore.Slot(str)
    def selectNode(self, name: str) -> None:
        if cmds is None:
            return
        try:
            if cmds.objExists(name):
                cmds.select(name, replace=True)
        except Exception as exc:
            print("[infHeart] selectNode failed:", exc)

    @QtCore.Slot(str)
    def frameNode(self, name: str) -> None:
        if cmds is None:
            return
        try:
            if cmds.objExists(name):
                cmds.select(name, replace=True)
                selected = cmds.ls(selection=True)
                if selected:
                    cmds.viewFit(selected, animate=True)
        except Exception as exc:
            print("[infHeart] frameNode failed:", exc)

    @QtCore.Slot(result=str)
    def getSelection(self) -> str:
        if cmds is None:
            return ""
        try:
            return "|".join(cmds.ls(selection=True) or [])
        except Exception:
            return ""

    @QtCore.Slot(int, result=str)
    def restartBridge(self, port: int) -> str:
        try:
            port = int(port)
            if not (1 <= port <= 65535):
                return "端口超出范围"
            from adapters import maya_server

            maya_server.ensure_bridge(port)
            self._panel.maya_port = port
            return ""
        except Exception as exc:
            return "%s: %s" % (type(exc).__name__, exc)

    @QtCore.Slot(result=str)
    def ping(self) -> str:
        return "ok"


class MayaWebPanel(MayaQWidgetDockableMixin, QtWidgets.QWidget):
    def __init__(
        self,
        parent: Optional[QtWidgets.QWidget] = None,
        backend_port: int = DEFAULT_BACKEND_PORT,
        maya_port: int = DEFAULT_MAYA_PORT,
        autostart: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("infHeartMayaWebPanel")
        self.setWindowTitle("无限之心 · Maya")
        self.setMinimumSize(380, 300)
        self.resize(520, 820)

        self.backend_port = int(backend_port)
        self.maya_port = int(maya_port)
        self._proc: Optional[subprocess.Popen] = None
        self._timer: Optional[QtCore.QTimer] = None
        self._health_tries = 0
        self._bridge_error = ""
        self._log_path = ROOT / ".harness_backend.log"

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.view = QWebEngineView(self)
        self.view.setContextMenuPolicy(QtCore.Qt.DefaultContextMenu)
        self.view.page().setBackgroundColor(QtGui.QColor("#0a0e15"))
        self.view.loadFinished.connect(self._on_load_finished)
        layout.addWidget(self.view)

        self.channel = QWebChannel(self.view.page())
        self.bridge = MayaBridge(self)
        self.channel.registerObject("maya", self.bridge)
        self.view.page().setWebChannel(self.channel)

        self._show_loading()
        if autostart:
            QtCore.QTimer.singleShot(0, self.start_services)

    # ------------------------------------------------------------ #
    # 启动
    # ------------------------------------------------------------ #

    def start_services(self) -> None:
        ok, message = self.ensure_bridge()
        if not ok:
            self._bridge_error = message
            print("[infHeart] bridge 启动失败:", message)
        if _http_ok(self.backend_port):
            self._load_app()
            return
        self._start_backend()

    def ensure_bridge(self) -> tuple[bool, str]:
        if cmds is None:
            return False, "当前不在 Maya 内"
        try:
            from adapters import maya_server

            created = maya_server.ensure_bridge(self.maya_port)
            return True, "已启动" if created else "已在运行"
        except Exception as exc:
            return False, "%s: %s" % (type(exc).__name__, exc)

    def _start_backend(self) -> None:
        python_cmd = find_backend_python()
        if not python_cmd:
            self._show_error(
                "找不到 Python 3.10+。请把 Python 3.10 加入 PATH，"
                "或设置环境变量 HARNESS_PYTHON 指向 python.exe。"
            )
            return
        print("[infHeart] backend python:", " ".join(python_cmd))
        try:
            # Maya 会把 PYTHONHOME 指向它自带的 Python 3.7；不清掉的话，
            # 外部 Python 3.10 会去加载 3.7 标准库并直接崩溃。
            env = os.environ.copy()
            for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP"):
                env.pop(key, None)
            env["PYTHONNOUSERSITE"] = "1"
            with open(str(self._log_path), "ab") as log:
                self._proc = subprocess.Popen(
                    python_cmd
                    + [
                        "-m",
                        "harness.webui",
                        "--port",
                        str(self.backend_port),
                        "--no-browser",
                    ],
                    cwd=str(ROOT),
                    stdout=log,
                    stderr=log,
                    env=env,
                    creationflags=_no_window_flags(),
                )
        except Exception as exc:
            self._show_error("启动后端失败：%s: %s" % (type(exc).__name__, exc))
            return

        self._health_tries = 0
        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self._poll_backend)
        self._timer.start(400)

    def _poll_backend(self) -> None:
        if _http_ok(self.backend_port):
            if self._timer is not None:
                self._timer.stop()
            self._load_app()
            return
        self._health_tries += 1
        if self._health_tries > 30:
            if self._timer is not None:
                self._timer.stop()
            self._show_error(
                "后端启动超时。日志在：%s\n"
                "常见原因：Python 版本低于 3.10，或端口 %d 被其它程序占用。"
                % (self._log_path, self.backend_port)
            )

    # ------------------------------------------------------------ #
    # WebEngine
    # ------------------------------------------------------------ #

    def _load_app(self) -> None:
        url = "http://127.0.0.1:%d/?embedded=maya&port=%d" % (
            self.backend_port,
            self.maya_port,
        )
        self.view.load(QtCore.QUrl(url))

    def _on_load_finished(self, ok: bool) -> None:
        if not ok:
            return
        js = _load_qwebchannel_js()
        if js:
            self.view.page().runJavaScript(js)
        self.view.page().runJavaScript("window.initMayaBridge && window.initMayaBridge();")
        if self._bridge_error:
            self._notice("Maya bridge 启动失败：" + self._bridge_error)

    def _notice(self, text: str) -> None:
        script = "window.panelNotice && window.panelNotice(%s);" % json.dumps(
            text, ensure_ascii=False
        )
        self.view.page().runJavaScript(script)

    def _show_loading(self) -> None:
        self.view.setHtml(LOADING_HTML)

    def _show_error(self, message: str) -> None:
        page = ERROR_HTML.replace("__MESSAGE__", html.escape(message)).replace(
            "__LOG__", html.escape(str(self._log_path))
        )
        self.view.setHtml(page)

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        if self._timer is not None:
            self._timer.stop()
        super().closeEvent(event)


_panel: Optional[MayaWebPanel] = None


def show(
    backend_port: int = DEFAULT_BACKEND_PORT,
    maya_port: int = DEFAULT_MAYA_PORT,
) -> MayaWebPanel:
    global _panel
    if _panel is None:
        _panel = MayaWebPanel(backend_port=backend_port, maya_port=maya_port)
    try:
        _panel.show(dockable=True)
    except TypeError:
        _panel.show()
    _panel.raise_()
    return _panel


def install_hotkey() -> bool:
    """把 Alt+` 绑到工作台；失败时返回 False，不影响 Script Editor 启动。"""
    if cmds is None:
        return False
    root = str(ROOT).replace("\\", "/")
    command = (
        'python("import sys; sys.path.insert(0, r\'%s\'); '
        "from adapters.maya_web_panel import show; show()\")" % root
    )
    try:
        if cmds.nameCommand("infHeartMayaWorkbenchCommand", exists=True):
            cmds.nameCommand(
                "infHeartMayaWorkbenchCommand", edit=True, command=command
            )
        else:
            cmds.nameCommand(
                "infHeartMayaWorkbenchCommand",
                annotation="无限之心 Maya 工作台",
                command=command,
            )
        cmds.hotkey(
            keyShortcut="`",
            altModifier=True,
            name="infHeartMayaWorkbenchCommand",
        )
        return True
    except Exception as exc:
        print("[infHeart] install_hotkey failed:", exc)
        return False
