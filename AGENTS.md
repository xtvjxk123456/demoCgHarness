# 项目约束：无限之心复刻（最小 Agent Harness）

把「无限之心 OS」的做事方式抽成宿主无关的最小实现：
**说目标 → 出计划 → 人批准 → 在宿主里逐步执行 → 每步可撤销 → 中途可插话**。

第一个宿主是 Maya，后续会接别的宿主。**所有设计都服务于「换宿主只改 `adapters/`」这一条。**

## 硬约束

1. `harness/` 禁止 import 任何宿主 SDK（`bpy`、`maya`、`pymel`、`OpenMaya`、`unreal` 等）。
   宿主相关代码只能出现在 `adapters/`。这条是项目成立的前提，破一次就谈不上多宿主。
2. `harness/` 只用标准库。第三方依赖只能出现在宿主侧或 `adapters/` 里。
   原因：这套东西要能直接拷到离线/内网机器上跑，不能有安装步骤。
3. 单位在边界统一：`apply(op, args)` 的入参和出参一律是**米**和**度**。
   换算只发生在 adapter 内部。禁止把厘米、Blender 单位泄漏进 harness、计划或测试断言。
4. 每个写操作必须返回逆操作 `{"op": ..., "args": {...}}`，否则撤销栈会静默错位。
   读操作返回 `None`。内部操作用 `restore`，它不进工具清单，也不许被模型直接调用。
5. 宿主侧每个写操作必须包 undo chunk（Maya：`undoInfo(openChunk/closeChunk)`），
   保证用户按 Ctrl+Z 也能退一步。harness 的逆操作栈与宿主 undo 是两层，都要维护。
6. 工具名是**语义操作**，不是宿主命令的镜像。`id` 字段必须同时接受 id 和唯一名称。
   新增工具时先自问：这个名字在 Blender / UE 里也成立吗？不成立说明抽象漏了。
7. 默认不联网。真实模型只能通过 `--llm openai` + `HARNESS_LLM_*` 环境变量启用；
   地址、Key、模型名一律不得写死进代码。
8. 未经计划批准不得写入任何东西。`Policy.mode="auto"` 只允许出现在测试和显式 `--auto` 场景。

## 新增一个原子操作

1. `harness/ops.py` 加一条 `ToolSpec`（名字、说明、schema、`mutating`）。
2. `adapters/fake.py` 实现 `_op_<name>`——它是语义的参考实现，其他 adapter 向它对齐。
3. `adapters/maya_server.py` 实现同名操作（`adapters/maya.py` 只负责传输，不实现语义）；
   宿主能力不足时在该 adapter 的 `supports()` 里排除，不要伪造实现。
4. `tests/` 补测试：至少覆盖「执行一次 + 撤销一次」。
5. `python -m unittest discover -s tests` 全绿再提交。

## 测试

- 测试不得依赖 Maya、不得联网、不得依赖 GUI。
- 行为用 `FakeHost` 覆盖；`test_04`（换宿主）是守门测试，任何时候都必须绿。
- 命令：`python -m unittest discover -s tests -v`

## 已知取舍（不是 bug，别顺手「修」）

- 插话只影响剩余步骤；已完成的动作要靠显式 `delete` 回滚。
- 删除后的 redo 未完整实现（`restore` 没有回填逆操作）。
- Maya 的 `material` 无法恢复「原本没有材质」的状态。
- 计划是一次性生成的，尚无逐工具调用的 ReAct 循环。想补的话先改 `harness/llm.py` 的协议，
  不要偷偷在 `loop.py` 里塞一个隐式循环。

## 许可证

参考对象是 Tripo 的 infHeartOS，其分发包为 GPL-3.0：
可以读、可以学行为，**直接复制它的代码会把本项目变成 GPL 衍生作品**。
引入任何一段它的代码前，先确认许可证决策，并在 `README.md` 里记录。

## 代码注释

只写读代码时真正需要的信息：为什么这样取舍、宿主差异、已知陷阱、不可改的约定。
不写「见某文件某函数」式引用，不复述代码本身。
