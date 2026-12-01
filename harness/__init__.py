"""宿主无关的 Agent harness。

分层边界（换宿主时只改 adapters/）：
    adapters/<host>.py  -> 场景原子操作（apply/op）
    harness/ops.py      -> 工具契约（名字、参数、是否写操作）
    harness/registry.py -> 把 adapter 能力变成 LLM 可调用的工具
    harness/undo.py     -> 逆操作栈
    harness/loop.py     -> 计划 -> 批准 -> 执行 -> 观察
"""

__all__ = ["model", "ops", "adapter", "undo", "registry", "policy", "skills", "llm", "loop"]
