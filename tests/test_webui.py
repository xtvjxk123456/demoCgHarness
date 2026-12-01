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


if __name__ == "__main__":
    unittest.main()
