"""架构边界测试：把 AGENTS.md 的两条硬约束变成会失败的测试。

1. harness/ 不许 import 宿主 SDK —— 否则「换宿主只改 adapters/」立刻失效。
2. harness/ 只许用标准库 —— 否则没法原样拷到离线机器。
"""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "harness"

HOST_SDKS = {"bpy", "maya", "pymel", "OpenMaya", "maya_utils", "unreal", "unreal_engine"}
OWN_PACKAGES = {"harness", "adapters"}


def imports_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
    return found


class BoundaryTest(unittest.TestCase):
    def test_harness_never_imports_host_sdk(self) -> None:
        for path in sorted(HARNESS.glob("*.py")):
            leaked = imports_of(path) & HOST_SDKS
            self.assertFalse(leaked, f"{path.name} 引入了宿主 SDK: {sorted(leaked)}")

    def test_harness_only_uses_stdlib(self) -> None:
        for path in sorted(HARNESS.glob("*.py")):
            for module in imports_of(path):
                if module in OWN_PACKAGES:
                    continue
                self.assertIn(
                    module,
                    sys.stdlib_module_names,
                    f"{path.name} 引入了非标准库依赖: {module}",
                )

    def test_ops_have_single_source_of_truth(self) -> None:
        """工具契约只能定义在 harness/ops.py，adapter 不许自己造工具。"""
        from harness.ops import OPS

        for path in sorted((ROOT / "adapters").glob("*.py")):
            source = path.read_text(encoding="utf-8")
            if "_op_" not in source:
                continue
            for name in OPS:
                self.assertIn(f"_op_{name}", source, f"{path.name} 缺少 ops.py 里的操作: {name}")


if __name__ == "__main__":
    unittest.main()
