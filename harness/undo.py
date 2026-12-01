"""逆操作栈：harness 自己维护的撤销记录。

注意与宿主的原生 undo 是两层：
- 宿主 undo 只回滚场景；
- 这里的栈还会跟着 harness 自己的状态走，换宿主后行为一致。
"""

from __future__ import annotations

from typing import Any

from .adapter import HostAdapter


class UndoStack:
    def __init__(self, adapter: HostAdapter) -> None:
        self.adapter = adapter
        self._undo: list[tuple[str, dict[str, Any]]] = []
        self._redo: list[tuple[str, dict[str, Any]]] = []

    @property
    def depth(self) -> int:
        return len(self._undo)

    def record(self, label: str, inverse: dict[str, Any] | None) -> None:
        if not inverse:
            return
        self._undo.append((label, inverse))
        self._redo.clear()

    def undo(self, count: int = 1) -> list[str]:
        done: list[str] = []
        for _ in range(count):
            if not self._undo:
                break
            label, inverse = self._undo.pop()
            _, redo_inverse = self.adapter.apply(inverse["op"], dict(inverse.get("args") or {}))
            if redo_inverse:
                self._redo.append((label, redo_inverse))
            done.append(label)
        return done

    def redo(self, count: int = 1) -> list[str]:
        done: list[str] = []
        for _ in range(count):
            if not self._redo:
                break
            label, inverse = self._redo.pop()
            _, undo_inverse = self.adapter.apply(inverse["op"], dict(inverse.get("args") or {}))
            if undo_inverse:
                self._undo.append((label, undo_inverse))
            done.append(label)
        return done
