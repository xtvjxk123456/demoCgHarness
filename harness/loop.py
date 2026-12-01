"""循环本体：计划 -> 批准 -> 执行 -> 观察。

刻意不做「模型自由循环」，而是把计划显式化：
人能审、能插话、能按步撤销，这是这套 harness 的核心形状。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .adapter import HostAdapter
from .llm import LLM
from .model import Observation, Plan, Step
from .policy import Policy
from .registry import ToolRegistry
from .skills import SkillSet
from .undo import UndoStack

Emit = Callable[[str, dict[str, Any]], None]
Approve = Callable[[Plan], bool]
Confirm = Callable[[Step], bool]
Steer = Callable[[], list[str]]


@dataclass
class StepResult:
    step: Step
    ok: bool
    result: Any = None
    error: str | None = None


@dataclass
class RunResult:
    plan: Plan
    steps: list[StepResult] = field(default_factory=list)
    cancelled: bool = False
    stopped_reason: str = ""

    @property
    def ok(self) -> bool:
        return not self.cancelled and all(s.ok for s in self.steps)


class AgentLoop:
    def __init__(
        self,
        adapter: HostAdapter,
        llm: LLM,
        registry: ToolRegistry,
        undo: UndoStack,
        policy: Policy | None = None,
        skills: SkillSet | None = None,
        emit: Emit | None = None,
    ) -> None:
        self.adapter = adapter
        self.llm = llm
        self.registry = registry
        self.undo = undo
        self.policy = policy or Policy()
        self.skills = skills
        self.emit = emit or (lambda event, payload: None)

    # ---------------------------------------------------------------- #

    def scene_summary(self, limit: int = 20) -> str:
        nodes = self.adapter.apply("snapshot", {"limit": limit})[0] or []
        if not nodes:
            return "（空场景）"
        lines = [f"{len(nodes)} 个物体："]
        for node in nodes[:limit]:
            pos = ", ".join(f"{c:.2f}" for c in node.get("translate") or ())
            lines.append(f"- {node['name']} ({node['kind']}) @({pos})")
        return "\n".join(lines)

    # ---------------------------------------------------------------- #

    def run(
        self,
        goal: str,
        *,
        approve: Approve | None = None,
        confirm: Confirm | None = None,
        steer: Steer | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> RunResult:
        self.emit("goal", {"goal": goal})
        plan = self.llm.plan(
            goal=goal,
            tools=self.registry.specs(),
            skills=self.skills.catalog() if self.skills else [],
            scene=self.scene_summary(),
        )
        self.emit("plan", plan.to_dict())

        if self.policy.needs_plan_approval() and not (approve and approve(plan)):
            self.emit("cancelled", {"reason": "计划未获批准，未写入任何东西"})
            return RunResult(plan=plan, cancelled=True, stopped_reason="plan_declined")

        steps: list[Step] = list(plan.steps)
        results: list[StepResult] = []
        index = 0
        replans = 0
        executed = 0

        while index < len(steps):
            if should_stop and should_stop():
                self.emit("cancelled", {"reason": "用户停止"})
                return RunResult(
                    plan=plan, steps=results, cancelled=True, stopped_reason="user_stop"
                )
            if executed >= self.policy.max_steps:
                return RunResult(plan=plan, steps=results, stopped_reason="max_steps")

            pending = steer() if steer else []
            if pending:
                if replans >= self.policy.max_replans:
                    return RunResult(plan=plan, steps=results, stopped_reason="max_replans")
                replans += 1
                self.emit("steer", {"feedback": pending})
                plan = self.llm.replan(
                    plan=plan,
                    remaining=steps[index:],
                    feedback="\n".join(pending),
                    scene=self.scene_summary(),
                )
                steps = steps[:index] + list(plan.steps)
                self.emit("plan", plan.to_dict())
                continue

            step = steps[index]
            spec = self.registry.get(step.tool)
            if spec is None:
                error = f"未知工具 {step.tool}"
                self.emit("step_error", {"index": index, "error": error})
                results.append(StepResult(step=step, ok=False, error=error))
                executed += 1
                if replans >= self.policy.max_replans:
                    return RunResult(plan=plan, steps=results, stopped_reason="max_repairs")
                replans += 1
                plan = self.llm.repair(plan=plan, step=step, error=error, scene=self.scene_summary())
                steps = steps[:index] + list(plan.steps)
                continue

            if self.policy.needs_step_approval(spec) and confirm is not None and not confirm(step):
                self.emit("cancelled", {"reason": f"驳回步骤: {step.title}"})
                return RunResult(plan=plan, steps=results, cancelled=True, stopped_reason="step_declined")

            self.emit("step_start", {"index": index, "step": step.to_dict()})
            try:
                value = self.registry.call(step.tool, dict(step.args))
            except Exception as exc:  # 单步失败不炸整个 run，交给模型修
                error = f"{type(exc).__name__}: {exc}"
                self.emit("step_error", {"index": index, "error": error})
                results.append(StepResult(step=step, ok=False, error=error))
                executed += 1
                if replans >= self.policy.max_replans:
                    return RunResult(plan=plan, steps=results, stopped_reason="max_repairs")
                replans += 1
                plan = self.llm.repair(plan=plan, step=step, error=error, scene=self.scene_summary())
                steps = steps[:index] + list(plan.steps)
                continue

            results.append(StepResult(step=step, ok=True, result=value))
            self.emit("step_done", {"index": index, "result": _brief(value)})
            index += 1
            executed += 1

        self.emit("done", {"steps": len(results), "undo_depth": self.undo.depth})
        return RunResult(plan=plan, steps=results)

    # ---------------------------------------------------------------- #

    def run_react(
        self,
        goal: str,
        *,
        approve: Approve | None = None,
        confirm: Confirm | None = None,
        steer: Steer | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> RunResult:
        """逐工具 ReAct：每一步都带着历史结果问模型「下一步做什么」。

        计划仍然先批准；批准后模型可以在目标内根据观察调整下一步。
        """
        self.emit("goal", {"goal": goal})
        plan = self.llm.plan(
            goal=goal,
            tools=self.registry.specs(),
            skills=self.skills.catalog() if self.skills else [],
            scene=self.scene_summary(),
        )
        self.emit("plan", plan.to_dict())

        if self.policy.needs_plan_approval() and not (approve and approve(plan)):
            self.emit("cancelled", {"reason": "计划未获批准，未写入任何东西"})
            return RunResult(plan=plan, cancelled=True, stopped_reason="plan_declined")

        history: list[Observation] = []
        results: list[StepResult] = []
        feedback: list[str] = []
        executed = 0
        stopped_reason = ""

        while True:
            if should_stop and should_stop():
                self.emit("cancelled", {"reason": "用户停止"})
                return RunResult(
                    plan=plan, steps=results, cancelled=True, stopped_reason="user_stop"
                )
            if executed >= self.policy.max_steps:
                stopped_reason = "max_steps"
                break

            pending = steer() if steer else []
            if pending:
                self.emit("steer", {"feedback": pending})
                feedback.extend(pending)

            step = self.llm.next_action(
                goal=goal,
                plan=plan,
                history=history,
                feedback=feedback,
                scene=self.scene_summary(),
                tools=self.registry.specs(),
            )
            if step is None:
                break

            spec = self.registry.get(step.tool)
            if spec is None:
                error = f"未知工具 {step.tool}"
                self.emit("step_error", {"index": executed, "error": error})
                results.append(StepResult(step=step, ok=False, error=error))
                history.append(Observation(step=step, ok=False, error=error))
                executed += 1
                continue

            if self.policy.needs_step_approval(spec) and confirm is not None and not confirm(step):
                self.emit("cancelled", {"reason": f"驳回步骤: {step.title}"})
                return RunResult(
                    plan=plan, steps=results, cancelled=True, stopped_reason="step_declined"
                )

            self.emit("step_start", {"index": executed, "step": step.to_dict()})
            try:
                value = self.registry.call(step.tool, dict(step.args))
            except Exception as exc:  # 单步失败交给模型看错误再决定
                error = f"{type(exc).__name__}: {exc}"
                self.emit("step_error", {"index": executed, "error": error})
                results.append(StepResult(step=step, ok=False, error=error))
                history.append(Observation(step=step, ok=False, error=error))
            else:
                self.emit("step_done", {"index": executed, "result": _brief(value)})
                results.append(StepResult(step=step, ok=True, result=value))
                history.append(Observation(step=step, ok=True, result=value))
            executed += 1

        self.emit("done", {"steps": len(results), "undo_depth": self.undo.depth})
        return RunResult(plan=plan, steps=results, stopped_reason=stopped_reason)


def _brief(value: Any, limit: int = 120) -> Any:
    if isinstance(value, dict) and "name" in value:
        pos = value.get("translate") or []
        where = f" @({', '.join(f'{c:g}' for c in pos)})" if pos else ""
        return f"{value['name']} ({value.get('kind', '?')}){where}"
    if isinstance(value, list):
        names = [v.get("name") for v in value if isinstance(v, dict) and v.get("name")]
        head = f"{len(value)} 个物体"
        if names:
            head += "：" + ", ".join(names[:6])
            if len(names) > 6:
                head += "…"
        return head
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"
