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
            self._seq = 0
            self._status = RUNNING
            self._error = ""
            self._undo_depth = 0
            self._trash_supported = False
            self._approval_gate = None
            self._approved = None
            self._steer_queue = []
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
        }

    def snapshot(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self._status,
                "error": self._error,
                "undo_depth": self._undo_depth,
                "trash": self._trash_supported,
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
            llm = OpenAICompatLLM() if cfg["llm"] == "openai" else ScriptedLLM()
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
                result = loop.run_react(cfg["goal"], approve=self._approve, steer=self._steer)
            else:
                result = loop.run(cfg["goal"], approve=self._approve, steer=self._steer)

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


HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Harness 面板</title>
<style>
  :root {
    --bg: #0f1115; --panel: #171a21; --panel2: #1d212a; --line: #2b303c;
    --text: #e6e8ee; --muted: #8b93a7; --accent: #6ea8fe;
    --ok: #4ade80; --warn: #fbbf24; --err: #f87171;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
    font-family: system-ui, -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; }
  header { display: flex; align-items: center; gap: 12px; padding: 18px 22px;
    border-bottom: 1px solid var(--line); position: sticky; top: 0; background: var(--bg); z-index: 2; }
  header h1 { font-size: 16px; margin: 0; font-weight: 600; letter-spacing: .02em; }
  header .spacer { flex: 1; }
  .badge { padding: 3px 9px; border-radius: 999px; font-size: 12px;
    border: 1px solid var(--line); color: var(--muted); }
  .badge.ok { color: var(--ok); border-color: #2f6b46; }
  .badge.warn { color: var(--warn); border-color: #6b5520; }
  .badge.err { color: var(--err); border-color: #6b2f2f; }
  main { max-width: 1100px; margin: 0 auto; padding: 18px 22px 40px;
    display: flex; flex-direction: column; gap: 14px; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 16px; }
  .card h2 { font-size: 13px; margin: 0 0 12px; color: var(--muted); font-weight: 600;
    text-transform: uppercase; letter-spacing: .06em; }
  .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: end; }
  label { display: flex; flex-direction: column; gap: 5px; font-size: 12px; color: var(--muted); }
  label.wide { flex: 1; min-width: 260px; }
  textarea, input, select {
    background: var(--panel2); color: var(--text); border: 1px solid var(--line);
    border-radius: 7px; padding: 8px 10px; font: inherit; font-size: 13px; outline: none;
  }
  textarea { resize: vertical; min-height: 46px; }
  input:focus, textarea:focus, select:focus { border-color: var(--accent); }
  button { background: var(--accent); color: #0b1020; border: 0; border-radius: 7px;
    padding: 8px 14px; font: inherit; font-size: 13px; font-weight: 600; cursor: pointer; }
  button.secondary { background: var(--panel2); color: var(--text); border: 1px solid var(--line); }
  button.danger { background: #3a1f24; color: var(--err); border: 1px solid #6b2f2f; }
  button:disabled { opacity: .45; cursor: not-allowed; }
  .check { flex-direction: row; align-items: center; gap: 6px; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  @media (max-width: 820px) { .grid { grid-template-columns: 1fr; } }
  .muted { color: var(--muted); font-size: 12px; }
  #planTitle { font-size: 13px; margin-bottom: 10px; }
  #steps { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
  #steps li { background: var(--panel2); border: 1px solid var(--line); border-radius: 7px;
    padding: 9px 11px; font-size: 13px; }
  #steps code { color: var(--accent); background: #0f172a; border-radius: 4px;
    padding: 1px 5px; font-size: 11px; margin-left: 6px; }
  #approval { display: none; gap: 8px; margin: 0 0 12px; padding: 10px;
    border: 1px solid #6b5520; background: #2a2414; border-radius: 8px;
    align-items: center; flex-wrap: wrap; }
  #approval span { color: var(--warn); font-size: 12px; flex: 1; min-width: 180px; }
  #scene { max-height: 180px; overflow: auto; font-size: 12px; display: flex;
    flex-direction: column; gap: 3px; }
  #scene .sceneRow { font-family: ui-monospace, "Cascadia Code", Consolas, monospace; }
  #conn.ok { color: var(--ok); }
  #conn.err { color: var(--err); }
  #log { height: 330px; overflow: auto; display: flex; flex-direction: column; gap: 4px;
    font-family: ui-monospace, "Cascadia Code", Consolas, monospace; font-size: 12px; }
  #log .row { display: block; padding: 2px 0; color: var(--muted); }
  #log .ok { color: var(--ok); } #log .err { color: var(--err); } #log .warn { color: var(--warn); }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  #steerText { flex: 1; min-width: 220px; }
  #error { color: var(--err); font-size: 12px; }
</style>
</head>
<body>
<header>
  <h1>无限之心 Harness</h1>
  <span id="status" class="badge">待命</span>
  <span class="spacer"></span>
  <span class="muted">撤销栈 <b id="undoDepth">0</b></span>
</header>
<main>
  <section class="card">
    <h2>运行</h2>
    <div class="row">
      <label class="wide">目标
        <textarea id="goal">搭一条雨夜小巷：两边是老楼，巷子里放售货机、路灯、垃圾桶</textarea>
      </label>
    </div>
    <div class="row" style="margin-top:10px">
      <label>宿主
        <select id="adapter">
          <option value="fake">fake（米）</option>
          <option value="fake-cm">fake（厘米）</option>
          <option value="maya">Maya bridge</option>
        </select>
      </label>
      <label>端口<input id="port" type="number" value="7002" style="width:90px"></label>
      <label>模型
        <select id="llm">
          <option value="scripted">离线规则</option>
          <option value="openai">OpenAI 兼容</option>
        </select>
      </label>
      <label>模式
        <select id="mode">
          <option value="plan">plan</option>
          <option value="react">react</option>
        </select>
      </label>
      <label class="check"><input id="auto" type="checkbox"> 自动批准</label>
      <button id="runBtn">生成并执行</button>
      <button id="checkBtn" class="secondary">测试连接</button>
    </div>
    <div id="conn" class="muted" style="margin-top:8px"></div>
    <div id="hostHint" class="muted" style="margin-top:6px"></div>
    <div class="muted" style="margin-top:6px">
      Maya 需先在 Maya GUI 里执行 <code>start_bridge(端口)</code>；OpenAI 需设置
      <code>HARNESS_LLM_BASE_URL / API_KEY / MODEL</code>。
    </div>
  </section>

  <section class="grid">
    <div class="card" id="planCard">
      <h2>计划</h2>
      <div id="planTitle" class="muted">等待计划…</div>
      <div id="approval">
        <span>计划已生成，等待你批准</span>
        <button id="approveBtn">批准执行</button>
        <button id="rejectBtn" class="secondary">驳回</button>
      </div>
      <ul id="steps"></ul>
    </div>
    <div class="card">
      <h2>场景</h2>
      <div id="scene" class="muted">（还没有场景）</div>
      <h2 style="margin-top:16px">执行日志</h2>
      <div id="log"></div>
      <div id="error"></div>
    </div>
  </section>

  <section class="card">
    <h2>插话与回退</h2>
    <div class="controls">
      <input id="steerText" placeholder="执行中可输入插话，例如：改成 3 个物体">
      <button id="steerBtn" class="secondary" disabled>插话</button>
      <button id="undoBtn" class="secondary">撤销一步</button>
      <button id="redoBtn" class="secondary">重做一步</button>
      <button id="trashBtn" class="danger" disabled>清空回收站</button>
    </div>
  </section>
</main>
<script>
  let since = 0;
  let lastStatus = "";
  const $ = (s) => document.querySelector(s);
  const logEl = $("#log");

  function addLog(text, cls) {
    const row = document.createElement("div");
    row.className = "row " + (cls || "");
    row.textContent = text;
    logEl.appendChild(row);
    logEl.scrollTop = logEl.scrollHeight;
  }

  function statusLabel(s) {
    return {idle:"待命", running:"执行中", awaiting_approval:"等待批准",
            done:"完成", cancelled:"已取消", error:"出错"}[s] || s;
  }

  function setStatus(s, err) {
    const el = $("#status");
    el.textContent = statusLabel(s);
    el.className = "badge " + (s === "done" ? "ok" : s === "error" ? "err" :
                               s === "awaiting_approval" ? "warn" : "");
    $("#error").textContent = (s === "error" && err) ? err : "";
    if (s !== lastStatus) {
      lastStatus = s;
      const busy = (s === "running" || s === "awaiting_approval");
      $("#runBtn").disabled = busy;
      $("#steerBtn").disabled = !busy;
      $("#approval").style.display = (s === "awaiting_approval") ? "flex" : "none";
      if (s === "awaiting_approval") {
        $("#planCard").scrollIntoView({behavior: "smooth", block: "start"});
      }
    }
  }

  function renderPlan(plan) {
    $("#planTitle").textContent = plan.rationale ? "计划：" + plan.rationale : "计划";
    const ul = $("#steps");
    ul.innerHTML = "";
    (plan.steps || []).forEach((st, i) => {
      const li = document.createElement("li");
      const title = document.createElement("b");
      title.textContent = (i + 1) + ". " + (st.title || st.tool);
      li.appendChild(title);
      const code = document.createElement("code");
      code.textContent = st.tool;
      li.appendChild(code);
      if (st.expect) {
        const note = document.createElement("div");
        note.className = "muted";
        note.textContent = st.expect;
        li.appendChild(note);
      }
      ul.appendChild(li);
    });
  }

  function renderScene(nodes) {
    const el = $("#scene");
    el.innerHTML = "";
    if (!nodes.length) { el.textContent = "（空场景）"; return; }
    const head = document.createElement("div");
    head.className = "muted";
    head.textContent = nodes.length + " 个物体";
    el.appendChild(head);
    nodes.forEach((n) => {
      const row = document.createElement("div");
      row.className = "sceneRow";
      const pos = (n.translate || []).map((v) => Number(v).toFixed(2)).join(", ");
      row.textContent = n.name + " (" + n.kind + ")" + (pos ? " @(" + pos + ")" : "");
      el.appendChild(row);
    });
  }

  function handleEvent(e) {
    const p = e.payload || {};
    if (e.event === "plan") {
      renderPlan(p);
      addLog("计划（" + ((p.steps || []).length) + " 步）", "muted");
    } else if (e.event === "goal") {
      addLog("目标：" + (p.goal || ""));
    } else if (e.event === "host") {
      addLog("宿主：" + (p.label || p.name || "") +
             (p.units_per_meter ? "（units_per_meter=" + p.units_per_meter + "）" : ""));
    } else if (e.event === "scene") {
      renderScene(p.nodes || []);
    } else if (e.event === "step_start") {
      addLog("▶ " + ((p.step && p.step.title) || ""), "");
    } else if (e.event === "step_done") {
      const r = typeof p.result === "string" ? p.result : JSON.stringify(p.result);
      addLog("✓ " + r, "ok");
    } else if (e.event === "step_error") {
      addLog("✗ " + (p.error || ""), "err");
    } else if (e.event === "steer") {
      addLog("↳ 插话：" + ((p.feedback || []).join(" / ")), "warn");
    } else if (e.event === "cancelled") {
      addLog("已取消：" + (p.reason || ""), "warn");
    } else if (e.event === "done") {
      addLog("完成：" + p.steps + " 步，撤销栈 " + p.undo_depth, "ok");
    } else if (e.event === "undo") {
      addLog("回退：" + ((p.labels || []).join(", ")), "warn");
    } else if (e.event === "redo") {
      addLog("重做：" + ((p.labels || []).join(", ")), "warn");
    } else if (e.event === "trash") {
      addLog("回收站：" + (p.message || "已清空"), "warn");
    } else if (e.event === "error") {
      addLog("错误：" + (p.error || ""), "err");
    } else {
      addLog(e.event + ": " + JSON.stringify(p), "muted");
    }
  }

  async function post(path, body) {
    try {
      const r = await fetch(path, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body || {})
      });
      const data = await r.json();
      if (!data.ok) addLog("✗ " + (data.error || "请求失败"), "err");
      return data;
    } catch (err) {
      addLog("✗ 面板连接断开：" + err, "err");
      return {ok: false};
    }
  }

  async function poll() {
    try {
      const r = await fetch("/api/state?since=" + since, {cache: "no-store"});
      const s = await r.json();
      setStatus(s.status, s.error);
      $("#undoDepth").textContent = s.undo_depth;
      $("#trashBtn").disabled = !s.trash ||
        s.status === "running" || s.status === "awaiting_approval";
      for (const e of s.events) {
        since = Math.max(since, e.seq);
        handleEvent(e);
      }
    } catch (err) {
      setStatus("error", "面板连接断开");
    }
  }

  async function startRun() {
    since = 0;
    lastStatus = "";
    $("#log").innerHTML = "";
    $("#steps").innerHTML = "";
    $("#planTitle").textContent = "等待计划…";
    $("#scene").textContent = "（还没有场景）";
    $("#error").textContent = "";
    $("#conn").textContent = "";
    const cfg = {
      goal: $("#goal").value,
      adapter: $("#adapter").value,
      port: Number($("#port").value || 0),
      llm: $("#llm").value,
      mode: $("#mode").value,
      auto: $("#auto").checked
    };
    const data = await post("/api/run", cfg);
    if (data.ok) {
      lastStatus = "running";
      $("#runBtn").disabled = true;
      $("#steerBtn").disabled = false;
    }
  }

  async function checkConn() {
    const cfg = {
      adapter: $("#adapter").value,
      port: Number($("#port").value || 0)
    };
    const el = $("#conn");
    el.className = "muted";
    el.textContent = "正在连接…";
    const data = await post("/api/check", cfg);
    if (!data.ok) {
      el.className = "err";
      el.textContent = "连接失败：" + (data.error || "未知错误");
      return;
    }
    el.className = "ok";
    const names = (data.names || []).join(", ");
    el.textContent = "连接成功：" + data.host + "（" + data.count + " 个物体）" +
                     (names ? "：" + names : "");
  }

  function updateHostHint() {
    const value = $("#adapter").value;
    $("#hostHint").textContent = value === "maya"
      ? "Maya 模式：请确认 bridge 是在你正在看的那个 Maya GUI 里启动的，端口要一致。"
      : "fake 是内存场景，不会修改 Maya；要改 Maya 请选 Maya bridge。";
  }

  async function approve(ok) {
    await post("/api/approve", {approved: ok});
    $("#approval").style.display = "none";
  }

  async function steer() {
    const text = $("#steerText").value.trim();
    if (!text) return;
    const data = await post("/api/steer", {text: text});
    if (data.ok) $("#steerText").value = "";
  }

  async function emptyTrash() {
    if (!confirm("清空回收站会永久删除，且对应撤销会失效。继续？")) return;
    await post("/api/empty_trash", {});
  }

  $("#runBtn").addEventListener("click", startRun);
  $("#checkBtn").addEventListener("click", checkConn);
  $("#adapter").addEventListener("change", updateHostHint);
  $("#approveBtn").addEventListener("click", () => approve(true));
  $("#rejectBtn").addEventListener("click", () => approve(false));
  $("#steerBtn").addEventListener("click", steer);
  $("#undoBtn").addEventListener("click", () => post("/api/undo", {}));
  $("#redoBtn").addEventListener("click", () => post("/api/redo", {}));
  $("#trashBtn").addEventListener("click", emptyTrash);
  setInterval(poll, 400);
  updateHostHint();
  poll();
</script>
</body>
</html>
"""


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
