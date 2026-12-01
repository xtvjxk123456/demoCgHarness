"""验收测试：对应前面定下的五条标准。

运行：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import unittest
from pathlib import Path

from adapters.fake import FakeHost
from harness.adapter import AdapterError
from harness.llm import ScriptedLLM
from harness.loop import AgentLoop
from harness.model import Plan, Step
from harness.policy import Policy
from harness.registry import ToolRegistry, UnknownTool
from harness.skills import load_skills
from harness.undo import UndoStack

ROOT = Path(__file__).resolve().parents[1]


def build(units: float = 1.0, policy: Policy | None = None, with_skills: bool = True):
    adapter = FakeHost(units_per_meter=units, label=f"fake-{units:g}")
    undo = UndoStack(adapter)
    skills = load_skills(ROOT / "skills") if with_skills else None
    registry = ToolRegistry(adapter, undo, skills)
    loop = AgentLoop(adapter, ScriptedLLM(), registry, undo, policy or Policy(), skills)
    return adapter, undo, registry, loop


def fixed_plan(n: int) -> Plan:
    return Plan(
        goal="建 n 个物体",
        steps=[
            Step(f"建物体 {i + 1}", "create", {"kind": "mesh", "name": f"m{i + 1}", "translate": [float(i), 0.0, 0.0]})
            for i in range(n)
        ]
        + [Step("看场景", "snapshot", {})],
    )


class ReactiveLLM(ScriptedLLM):
    """按 actions 顺序出下一步；callable 可以读 history 做自适应。"""

    def __init__(self, actions) -> None:
        self.actions = actions
        self.feedback_seen: list[list[str]] = []

    def plan(self, *, goal: str, tools, skills, scene: str) -> Plan:
        return Plan(goal=goal, steps=[], rationale="react test")

    def next_action(self, *, goal, plan, history, feedback, scene, tools):
        self.feedback_seen.append(list(feedback))
        index = len(history)
        if index >= len(self.actions):
            return None
        action = self.actions[index]
        return action(history) if callable(action) else action


class AcceptanceTest(unittest.TestCase):
    def test_01_nothing_written_before_approval(self) -> None:
        adapter, _, _, loop = build()
        result = loop.run("搭一条街", approve=lambda plan: False)
        self.assertTrue(result.cancelled)
        self.assertEqual(adapter.apply("snapshot", {})[0], [])

    def test_02_each_step_is_undoable(self) -> None:
        adapter, undo, _, loop = build()
        loop.llm.plan = lambda **kwargs: fixed_plan(4)  # type: ignore[assignment]
        result = loop.run("建 4 个物体", approve=lambda plan: True)
        self.assertTrue(result.ok)

        self.assertEqual(len(adapter.apply("snapshot", {})[0]), 4)
        self.assertEqual(undo.depth, 4)

        self.assertEqual(len(undo.undo(3)), 3)
        self.assertEqual(len(adapter.apply("snapshot", {})[0]), 1)

        self.assertEqual(len(undo.redo(2)), 2)
        self.assertEqual(len(adapter.apply("snapshot", {})[0]), 3)

    def test_03_steer_mid_run(self) -> None:
        adapter, _, _, loop = build()
        state = {"done": 0, "fired": False}

        def emit(event: str, payload) -> None:
            if event == "step_done":
                state["done"] += 1

        def steer() -> list[str]:
            # 插话只能改变「剩下的步骤」：建完 group 就改，才能得到 3 个物体
            if not state["fired"] and state["done"] >= 1:
                state["fired"] = True
                return ["改成 3 个物体"]
            return []

        loop.emit = emit
        result = loop.run("搭一条街", approve=lambda plan: True, steer=steer)
        self.assertTrue(result.ok)
        self.assertTrue(state["fired"])
        self.assertEqual(len(adapter.apply("snapshot", {"kind": "mesh"})[0]), 3)

    def test_03b_stop_before_first_step_writes_nothing(self) -> None:
        adapter, _, _, loop = build()
        result = loop.run("立方体", approve=lambda plan: True, should_stop=lambda: True)
        self.assertTrue(result.cancelled)
        self.assertEqual(result.stopped_reason, "user_stop")
        self.assertEqual(adapter.apply("snapshot", {})[0], [])

    def test_04_adapter_swap_is_the_only_change(self) -> None:
        plan = fixed_plan(3)

        hosts = {}
        for units in (1.0, 100.0):
            adapter, _, registry, _ = build(units=units)
            for step in plan.steps:
                registry.call(step.tool, dict(step.args))
            hosts[units] = adapter

        meters, centimeters = hosts[1.0], hosts[100.0]
        self.assertEqual(len(meters.apply("snapshot", {})[0]), len(centimeters.apply("snapshot", {})[0]))
        # 对外都是米，内部按宿主单位存：第 3 个物体 2 米 -> 200 厘米
        node_m = meters.apply("inspect", {"id": "m3"})[0]
        node_cm = centimeters.apply("inspect", {"id": "m3"})[0]
        self.assertEqual(node_m["translate"], node_cm["translate"])
        self.assertAlmostEqual(centimeters._nodes[node_cm["id"]].translate[0], 200.0, places=4)

    def test_05_skills_load_and_toggle(self) -> None:
        _, _, registry, _ = build()
        self.assertIn("use_skill", registry.names())
        skills = registry.skills
        assert skills is not None
        self.assertIn("scene-health-check", skills.names())
        body = registry.call("use_skill", {"name": "batch-place"})
        self.assertIn("批量摆放", body)

        skills.disable("batch-place")
        with self.assertRaises(KeyError):
            registry.call("use_skill", {"name": "batch-place"})
        self.assertNotIn("batch-place", [s["name"] for s in skills.catalog()])

    def test_06_unknown_tool_is_recorded_then_repaired(self) -> None:
        adapter, _, _, loop = build()
        broken = Plan(
            goal="x",
            steps=[Step("乱来", "teleport", {"to": "moon"}), Step("看场景", "snapshot", {})],
        )
        loop.llm.plan = lambda **kwargs: broken  # type: ignore[assignment]
        result = loop.run("x", approve=lambda plan: True)
        self.assertFalse(result.cancelled)
        self.assertFalse(result.steps[0].ok)
        self.assertIn("teleport", result.steps[0].error or "")
        self.assertEqual(adapter.apply("snapshot", {})[0], [])

    def test_07_auto_mode_skips_approval(self) -> None:
        adapter, _, _, loop = build(policy=Policy(mode="auto"))
        result = loop.run("搭一条街")
        self.assertTrue(result.ok)
        self.assertGreater(len(adapter.apply("snapshot", {})[0]), 0)

    def test_08_unknown_tool_in_registry(self) -> None:
        _, _, registry, _ = build()
        with self.assertRaises(UnknownTool):
            registry.call("nope", {})

    def test_09_delete_is_soft_and_redoable(self) -> None:
        adapter, undo, registry, _ = build()
        node = registry.call(
            "create", {"kind": "mesh", "name": "box", "translate": [1.0, 2.0, 3.0]}
        )
        original_id = node["id"]
        registry.call("transform", {"id": "box", "translate": [4.0, 5.0, 6.0]})

        registry.call("delete", {"id": "box"})
        self.assertEqual(adapter.apply("snapshot", {})[0], [])
        with self.assertRaises(AdapterError):
            registry.call("inspect", {"id": "box"})

        undo.undo(1)
        restored = adapter.apply("inspect", {"id": "box"})[0]
        self.assertEqual(restored["id"], original_id)  # 同一个节点，不是重建
        self.assertEqual(restored["translate"], [4.0, 5.0, 6.0])

        undo.redo(1)
        self.assertEqual(adapter.apply("snapshot", {})[0], [])
        undo.undo(1)
        self.assertEqual(adapter.apply("inspect", {"id": "box"})[0]["id"], original_id)

    def test_10_react_uses_observation(self) -> None:
        adapter, _, _, loop = build()

        def second(history):
            first = history[0].result
            x = first["translate"][0] + 1.0
            return Step(
                "在旁边再建一个",
                "create",
                {"kind": "mesh", "name": "second", "translate": [x, 0.0, 0.0]},
            )

        loop.llm = ReactiveLLM(
            [
                Step("先建一个", "create", {"kind": "mesh", "name": "first"}),
                second,
            ]
        )
        result = loop.run_react("x", approve=lambda plan: True)

        self.assertTrue(result.ok)
        nodes = {n["name"]: n for n in adapter.apply("snapshot", {})[0]}
        self.assertEqual(nodes["second"]["translate"], [1.0, 0.0, 0.0])

    def test_11_react_repairs_after_error(self) -> None:
        adapter, _, _, loop = build()
        loop.llm = ReactiveLLM(
            [
                Step("乱来", "teleport", {"to": "moon"}),
                Step("改正", "create", {"kind": "mesh", "name": "fixed"}),
            ]
        )
        result = loop.run_react("x", approve=lambda plan: True)

        self.assertFalse(result.steps[0].ok)
        self.assertIn("teleport", result.steps[0].error or "")
        self.assertTrue(result.steps[1].ok)
        self.assertEqual([n["name"] for n in adapter.apply("snapshot", {})[0]], ["fixed"])

    def test_12_react_nothing_written_before_approval(self) -> None:
        adapter, _, _, loop = build()
        loop.llm = ReactiveLLM([Step("建", "create", {"kind": "mesh", "name": "x"})])
        result = loop.run_react("x", approve=lambda plan: False)

        self.assertTrue(result.cancelled)
        self.assertEqual(adapter.apply("snapshot", {})[0], [])

    def test_13_react_stops_at_max_steps(self) -> None:
        adapter, _, _, loop = build(policy=Policy(mode="auto", max_steps=2))
        loop.llm = ReactiveLLM(
            [
                Step("a", "create", {"kind": "mesh", "name": "a"}),
                Step("b", "create", {"kind": "mesh", "name": "b"}),
                Step("c", "create", {"kind": "mesh", "name": "c"}),
            ]
        )
        result = loop.run_react("x")

        self.assertEqual(result.stopped_reason, "max_steps")
        self.assertEqual(len(adapter.apply("snapshot", {})[0]), 2)

    def test_14_react_passes_steering_as_feedback(self) -> None:
        _, _, _, loop = build()
        llm = ReactiveLLM(
            [
                Step("a", "create", {"kind": "mesh", "name": "a"}),
                Step("b", "create", {"kind": "mesh", "name": "b"}),
            ]
        )
        loop.llm = llm
        state = {"fired": False}

        def steer() -> list[str]:
            if not state["fired"]:
                state["fired"] = True
                return ["改成 1 个"]
            return []

        result = loop.run_react("x", approve=lambda plan: True, steer=steer)

        self.assertTrue(result.ok)
        self.assertIn(["改成 1 个"], llm.feedback_seen)

    def test_15_empty_trash_is_permanent(self) -> None:
        adapter, _, registry, _ = build()
        registry.call("create", {"kind": "mesh", "name": "gone"})
        registry.call("delete", {"id": "gone"})

        adapter.empty_trash()

        self.assertEqual(adapter.apply("snapshot", {})[0], [])
        with self.assertRaises(AdapterError):
            registry.call("inspect", {"id": "gone"})


if __name__ == "__main__":
    unittest.main()
