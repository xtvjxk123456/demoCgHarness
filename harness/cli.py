"""命令行入口：把完整链路跑给你看。

    python -m harness.cli demo                 # 离线规则模型，带批准
    python -m harness.cli demo --auto          # 不询问，直接执行
    python -m harness.cli demo --steer-at 1 --steer "改成 3 个物体"
    python -m harness.cli demo --adapter maya --port 7002
    python -m harness.cli demo --llm openai    # 需要 HARNESS_LLM_* 环境变量
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from adapters.fake import FakeHost
from harness.llm import OpenAICompatLLM, ScriptedLLM
from harness.loop import AgentLoop, RunResult
from harness.model import Plan
from harness.policy import Policy
from harness.registry import ToolRegistry
from harness.skills import load_skills
from harness.undo import UndoStack

DEFAULT_GOAL = "搭一条雨夜小巷：两边是老楼，巷子里放售货机、路灯、垃圾桶"


def make_adapter(kind: str, port: int):
    if kind == "fake":
        return FakeHost(units_per_meter=1.0, label="fake-m")
    if kind == "fake-cm":
        return FakeHost(units_per_meter=100.0, label="fake-cm")
    if kind == "maya":
        from adapters.maya import MayaHost

        return MayaHost(port=port)
    raise SystemExit(f"未知 adapter: {kind}")


def build_loop(adapter, args, emit) -> AgentLoop:
    undo = UndoStack(adapter)
    skills = load_skills(args.skills)
    registry = ToolRegistry(adapter, undo, skills)
    llm = OpenAICompatLLM() if args.llm == "openai" else ScriptedLLM()
    policy = Policy(mode="auto" if args.auto else "approve_writes")
    return AgentLoop(adapter, llm, registry, undo, policy, skills, emit)


def _print_plan(payload: dict[str, Any]) -> None:
    steps = payload.get("steps") or []
    rationale = payload.get("rationale") or ""
    print(f"\n计划（{len(steps)} 步）{'：' + rationale if rationale else ''}")
    for i, step in enumerate(steps, 1):
        print(f"  {i}. {step['title']}  [{step['tool']}]")
        if step.get("expect"):
            print(f"     预期：{step['expect']}")


def run_once(args, adapter) -> tuple[int, AgentLoop, RunResult]:
    state = {"steps": 0, "fired": False}

    def emit(event: str, payload: dict[str, Any]) -> None:
        if event == "step_done":
            state["steps"] += 1
            print(f"    ✓ {payload['result']}")
        elif event == "step_error":
            print(f"    ✗ {payload['error']}")
        elif event == "goal":
            print(f"\n目标：{payload['goal']}")
        elif event == "plan":
            state.setdefault("initial_plan", payload)
            _print_plan(payload)
        elif event == "steer":
            print(f"\n  ↳ 中途插话：{payload['feedback']}")
        elif event == "cancelled":
            print(f"\n已取消：{payload['reason']}")

    def approve(plan: Plan) -> bool:
        print("\n批准这个计划吗？[y/N] ", end="", flush=True)
        return sys.stdin.readline().strip().lower() in ("y", "yes")

    def steer() -> list[str]:
        if args.steer_at and not state["fired"] and state["steps"] >= args.steer_at:
            state["fired"] = True
            return [args.steer]
        return []

    loop = build_loop(adapter, args, emit)
    if getattr(args, "mode", "plan") == "react":
        result = loop.run_react(args.goal, approve=approve, steer=steer)
    else:
        result = loop.run(args.goal, approve=approve, steer=steer)

    print("\n执行结果：")
    for i, item in enumerate(result.steps, 1):
        mark = "✓" if item.ok else "✗"
        print(f"  {i}. {mark} {item.step.title}")
        if not item.ok:
            print(f"       {item.error}")
    print(f"\n撤销栈深度：{loop.undo.depth}")
    return (0 if result.ok else 1), loop, state.get("initial_plan") or {"steps": []}


def undo_demo(loop: AgentLoop, depth: int = 3) -> None:
    print(f"\n当前场景：\n{loop.scene_summary()}")
    print(f"\n撤销 {depth} 步…")
    for label in loop.undo.undo(depth):
        print(f"  回退 {label}")
    print(f"\n撤销后：\n{loop.scene_summary()}")
    print("\n重做 2 步…")
    for label in loop.undo.redo(2):
        print(f"  重做 {label}")
    print(f"\n重做后：\n{loop.scene_summary()}")


def portability_demo(plan: dict[str, Any], units: float) -> None:
    """同一份计划、同一份 harness 代码，只换 adapter 的单位系数。"""
    adapter = FakeHost(units_per_meter=units, label=f"fake-{units:g}")
    undo = UndoStack(adapter)
    registry = ToolRegistry(adapter, undo, None)
    for step in plan.get("steps") or []:
        registry.call(step["tool"], dict(step.get("args") or {}))
    nodes = adapter.apply("snapshot", {})[0]
    sample = next((n for n in nodes if n["kind"] == "mesh" and any(n["translate"])), None)
    where = ""
    if sample:
        raw = adapter._nodes[sample["id"]].translate
        where = (
            f"，样本 {sample['name']} 对外 @({', '.join(f'{c:g}' for c in sample['translate'])})"
            f" / 宿主内部 {', '.join(f'{c:g}' for c in raw)}"
        )
    print(f"  units_per_meter={units:g}: {len(nodes)} 个物体{where}")


def main(argv: list[str] | None = None) -> int:
    # 管道/重定向时 Windows 默认用 GBK，中文会断字；统一成 UTF-8
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    parser = argparse.ArgumentParser(prog="harness")
    sub = parser.add_subparsers(dest="cmd", required=True)

    demo = sub.add_parser("demo", help="跑一遍完整链路")
    demo.add_argument("--goal", default=DEFAULT_GOAL)
    demo.add_argument("--adapter", default="fake", choices=["fake", "fake-cm", "maya"])
    demo.add_argument("--port", type=int, default=7002)
    demo.add_argument("--llm", default="scripted", choices=["scripted", "openai"])
    demo.add_argument(
        "--mode",
        default="plan",
        choices=["plan", "react"],
        help="plan=按批准的计划执行；react=每步看结果再决定下一步",
    )
    demo.add_argument("--skills", default="skills")
    demo.add_argument("--auto", action="store_true", help="跳过计划批准")
    demo.add_argument("--steer-at", type=int, default=0, help="执行到第 N 步后插话")
    demo.add_argument("--steer", default="改成 3 个物体")
    demo.add_argument("--no-undo-demo", action="store_true")
    demo.add_argument("--purge-trash", action="store_true", help="演示结束后清空回收站（不可撤销）")

    args = parser.parse_args(argv)
    if args.cmd != "demo":
        parser.print_help()
        return 2

    adapter = make_adapter(args.adapter, args.port)
    print(f"宿主：{getattr(adapter, 'label', args.adapter)}")

    code, loop, plan = run_once(args, adapter)

    if not args.no_undo_demo and args.adapter in ("fake", "fake-cm", "maya"):
        undo_demo(loop, depth=3)

    if not args.no_undo_demo and args.adapter in ("fake", "fake-cm"):
        print("\n换宿主验证（同一份计划、同一份 harness，只换 adapter 的单位系数）：")
        portability_demo(plan, 1.0)
        portability_demo(plan, 100.0)

    if args.purge_trash:
        purge = getattr(adapter, "empty_trash", None)
        if purge is None:
            print("\n当前 adapter 不支持清空回收站。")
        else:
            purge()
            print("\n回收站已清空（对应删除的撤销会失效）。")

    return code


if __name__ == "__main__":
    raise SystemExit(main())
