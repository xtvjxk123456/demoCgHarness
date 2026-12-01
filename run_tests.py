"""跑全部测试。

为什么需要这个文件：Python 的 unittest 把结果写到 stderr，
PowerShell 会把它当成错误、刷一屏红色 NativeCommandError，
即使测试全过也像是失败了。这里强制走 stdout，输出干净。

用法：python run_tests.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parent
    sys.path.insert(0, str(root))

    # 管道/重定向时 Windows 默认用 GBK，中文会变乱码；统一成 UTF-8
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    suite = unittest.TestLoader().discover(
        str(root / "tests"), pattern="test_*.py", top_level_dir=str(root)
    )
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)

    total = result.testsRun
    failed = len(result.failures) + len(result.errors)
    print()
    if result.wasSuccessful():
        print(f"全部通过：{total} / {total}")
        return 0
    print(f"失败：{total - failed} 通过，{failed} 失败")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
