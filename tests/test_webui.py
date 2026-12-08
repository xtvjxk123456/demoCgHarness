"""面板会话测试：不启浏览器，直接驱动 Session。"""

from __future__ import annotations

import time
import unittest

from harness.webui import Session


class WebUISessionTest(unittest.TestCase):
    def _config(self, auto: bool) -> dict:
        return {
            "goal": "立方体",
            "adapter": "fake",
            "port": 0,
            "llm": "scripted",
            "mode": "plan",
            "auto": auto,
        }

    def _wait(self, session: Session, statuses: set[str], timeout: float = 5.0) -> None:
        end = time.time() + timeout
        while time.time() < end:
            if session.snapshot(0)["status"] in statuses:
                return
            time.sleep(0.02)
        self.fail(f"状态没到 {statuses}: {session.snapshot(0)['status']}")

    def test_auto_run_reaches_done(self) -> None:
        session = Session()
        ok, message = session.start(self._config(auto=True))
        self.assertTrue(ok, message)

        self._wait(session, {"done", "error", "cancelled"})
        state = session.snapshot(0)
        self.assertEqual(state["status"], "done")
        self.assertGreater(state["undo_depth"], 0)
        self.assertTrue(any(e["event"] == "plan" for e in state["events"]))
        self.assertTrue(any(e["event"] == "scene" for e in state["events"]))

    def test_check_reports_host(self) -> None:
        session = Session()
        ok, message, info = session.check({"adapter": "fake", "port": 0})
        self.assertTrue(ok, message)
        self.assertEqual(info["host"], "fake-m")
        self.assertEqual(info["count"], 0)

    def test_approval_blocks_until_approved(self) -> None:
        session = Session()
        ok, message = session.start(self._config(auto=False))
        self.assertTrue(ok, message)

        self._wait(session, {"awaiting_approval"})
        ok, message = session.approve(True)
        self.assertTrue(ok, message)

        self._wait(session, {"done", "error", "cancelled"})
        self.assertEqual(session.snapshot(0)["status"], "done")

    def test_start_rejects_invalid_config(self) -> None:
        """面板把表单原样发过来，非法值必须在起线程前挡掉，状态保持 idle。"""
        session = Session()
        cases = [
            ({"goal": "   ", "adapter": "fake", "port": 0}, "目标不能为空"),
            ({"goal": "x", "adapter": "blender", "port": 0}, "未知宿主"),
            ({"goal": "x", "adapter": "fake", "llm": "gpt", "port": 0}, "未知模型"),
            ({"goal": "x", "adapter": "fake", "mode": "chat", "port": 0}, "未知模式"),
            ({"goal": "x", "adapter": "fake", "port": "abc"}, "端口必须是整数"),
        ]
        for config, expected in cases:
            ok, message = session.start(config)
            self.assertFalse(ok, config)
            self.assertIn(expected, message, config)

        self.assertEqual(session.snapshot(0)["status"], "idle")

    def test_second_start_rejected_then_stop_cancels(self) -> None:
        """等待批准时不能再起第二个任务；停止按拒绝处理，且一步都没写。"""
        session = Session()
        ok, message = session.start(self._config(auto=False))
        self.assertTrue(ok, message)
        self._wait(session, {"awaiting_approval"})

        ok, message = session.start(self._config(auto=True))
        self.assertFalse(ok)
        self.assertIn("已有任务在运行", message)

        ok, message = session.stop()
        self.assertTrue(ok, message)
        self._wait(session, {"cancelled"})

        state = session.snapshot(0)
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual(state["undo_depth"], 0)
        scenes = [e for e in state["events"] if e["event"] == "scene"]
        self.assertTrue(all(not e["payload"]["nodes"] for e in scenes))

    def test_undo_and_redo_after_run(self) -> None:
        """面板的撤销/重做按钮直接驱动同一个 UndoStack，深度要一减一加。"""
        session = Session()
        ok, message = session.start(self._config(auto=True))
        self.assertTrue(ok, message)
        self._wait(session, {"done", "error", "cancelled"})

        depth = session.snapshot(0)["undo_depth"]
        self.assertGreater(depth, 0)

        ok, message = session.undo()
        self.assertTrue(ok, message)
        state = session.snapshot(0)
        self.assertEqual(state["undo_depth"], depth - 1)
        self.assertTrue(any(e["event"] == "undo" for e in state["events"]))

        ok, message = session.redo()
        self.assertTrue(ok, message)
        state = session.snapshot(0)
        self.assertEqual(state["undo_depth"], depth)
        self.assertTrue(any(e["event"] == "redo" for e in state["events"]))

    def test_react_mode_reaches_done(self) -> None:
        """ui.html 固定用 react 模式，这条真实执行分支必须能跑完。"""
        config = self._config(auto=True)
        config["mode"] = "react"
        session = Session()
        ok, message = session.start(config)
        self.assertTrue(ok, message)
        self._wait(session, {"done", "error", "cancelled"})

        state = session.snapshot(0)
        self.assertEqual(state["status"], "done")
        self.assertGreater(state["undo_depth"], 0)
        self.assertTrue(any(e["event"] == "scene" for e in state["events"]))

    def test_idle_commands_are_rejected(self) -> None:
        """没有运行时，面板的插话/停止/撤销/重做/清空回收站都只能空转。"""
        session = Session()

        ok, message = session.steer("   ")
        self.assertFalse(ok)
        self.assertIn("插话不能为空", message)

        ok, message = session.steer("改成 1 个")
        self.assertFalse(ok)
        self.assertIn("当前没有在运行", message)

        ok, message = session.stop()
        self.assertFalse(ok)
        self.assertIn("当前没有在运行", message)

        ok, message = session.undo()
        self.assertFalse(ok)
        self.assertIn("还没有可撤销的运行", message)

        ok, message = session.redo()
        self.assertFalse(ok)
        self.assertIn("还没有可重做的运行", message)

        ok, message = session.empty_trash()
        self.assertFalse(ok)
        self.assertIn("不支持清空回收站", message)

        self.assertEqual(session.snapshot(0)["status"], "idle")


if __name__ == "__main__":
    unittest.main()
