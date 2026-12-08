# 多宿主抽象就绪度审计

- 审计对象：`D:\Code\demoCgHarness`，分支 `main`（审计时 HEAD `0873445`），Windows + Python 3.10。
- 审计方式：先读 `AGENTS.md` / `README.md`，再用 `read` / `grep` / 只读 Python 探针核对实际代码；**未修改任何现有文件**。
- 环境说明：审计开始时工作区是干净的，`run_tests.py` 为 **31 / 31 OK**；审计过程中检测到 `README.md`、`tests/test_webui.py` 出现未提交的并行修改（新增 5 个 webui 测试），结束时为 **36 / 36 OK**。这两个文件不是本审计改的，本审计也没有碰 `harness/`、`adapters/` 之外的代码行。下文的 `harness/`、`adapters/` 行号对应未修改的代码。
- Maya 运行环境说明：本机没有 Maya，涉及 Maya 运行期的结论来自代码阅读、AST 核对和 `run_selftest()` 的源码，**没有实际在 Maya 中执行**。建议在真 Maya 里补跑 `run_selftest()` 和 `python -m harness.cli demo --adapter maya --auto` 复核第 5、6 条。

## 汇总表

| # | 硬约束 | 结论 | 关键证据 |
|---|---|---|---|
| 1 | `harness/` 禁止 import 宿主 SDK；宿主相关代码只在 `adapters/` | **部分满足** | `tests/test_boundaries.py:35-38` 通过（无 `bpy`/`maya`/`pymel`/`OpenMaya`/`unreal`）；但 `harness/cli.py:16,34`、`harness/webui.py:22,233,316` 反向 import 具体 adapter，`harness/cli.py:28-37`、`harness/webui.py:311-318` 枚举宿主 |
| 2 | `harness/` 只用标准库 | **满足** | `tests/test_boundaries.py:40-49` 通过；逐个 `.py` 检查 import，只有标准库/`harness`/`adapters`；`harness/ui.html` 无外部脚本或样式表 |
| 3 | `apply(op, args)` 边界统一米/度；换算只在 adapter；无厘米/Blender 单位泄漏 | **部分满足** | `harness/adapter.py:6,25,39-44`、`harness/model.py:3`、`adapters/maya.py:21` 符合；但 `adapters/fake.py:109,152-153` 把 rotate 当长度乘除 `units_per_meter`（实测内部 4500°，应 45°），`tests/test_harness.py:129` 断言内部 200.0 厘米 |
| 4 | 写操作返回逆操作；读操作返回 `None`；`restore` 不进工具清单、模型不可直接调用 | **部分满足** | 8 个操作实测逆操作齐全；`harness/ops.py:39-150` 无 `restore`，`registry.names()` 无 `restore`，`registry.call("restore")` 抛 `UnknownTool`；但 `harness/registry.py:65-67` 对缺失逆操作不报错，坏 adapter 实测后撤销深度仍为 0；Maya bridge 可直调 `restore` |
| 5 | 宿主侧写操作包 undo chunk；harness 逆操作栈与宿主 undo 两层都维护 | **部分满足** | `adapters/maya_server.py:320,323-339` 对非只读操作开/关 `cmds.undoInfo`，`:452-456` 自检；但 `harness/undo.py:36-40` 在逆操作失败前已 `pop`，实测清空回收站后 undo 深度 2→1 且丢记录；Maya `create` 先建节点后解析 parent，失败时无 harness 逆操作 |
| 6 | 工具名是语义操作而非宿主命令镜像；`id` 同时接受 id 和唯一名称 | **满足** | `harness/ops.py:39-149` 八个语义工具；FakeHost 对 create.parent/delete/transform/material/parent/duplicate/inspect 逐个用 name 与 id 实测均通过；Maya 所有带 id/parent 的 `_op_*` 都经 `_resolve`（AST 逐一核对） |
| 7 | 默认不联网；真实模型只能 `--llm openai` + `HARNESS_LLM_*`；地址/Key/模型名不写死 | **部分满足** | CLI 默认 `scripted`（`harness/cli.py:149`），配置默认空（`harness/config.py:18-23`），Key 无写死；但 `harness/ui.html:442-445` 模型默认选中 `openai`，`:491,496,1145-1146` 写死 DeepSeek URL/模型名，`harness/webui.py:326` 走本地 JSON 而非 `--llm openai` + env |
| 8 | 未经计划批准不得写入；`Policy.mode="auto"` 只出现在测试和显式 `--auto` | **部分满足** | 默认策略 `approve_writes`（`harness/policy.py:17`）；`harness/loop.py:89-99,189-199` 批准前只读；`tests/test_harness.py:64-68,231-237` 覆盖；但 webui 的 UI 复选框也进入 `auto`（`harness/ui.html:446` → `harness/webui.py:71,327`），且 `bool("false")` 会把字符串当成真（`harness/webui.py:71,436`） |

---

## 1. harness/ 禁止 import 宿主 SDK；宿主相关代码只在 adapters/

**结论：部分满足。**

满足的部分：

- `tests/test_boundaries.py:17` 定义了宿主 SDK 集合，`:35-38` 对 `harness/*.py` 做 AST 检查；本次 `run_tests.py` 通过，说明 `harness/` 没有 import `bpy`、`maya`、`pymel`、`OpenMaya`、`unreal` 等。
- `harness/` 里没有出现 `cmds.`、`maya.`、`bpy.` 之类的宿主调用；宿主 API 只存在于 `adapters/maya.py`、`adapters/maya_server.py`、`adapters/maya_web_panel.py`。

缺口：

- `harness/cli.py:16` 直接 `from adapters.fake import FakeHost`；`harness/cli.py:34` 在 `make_adapter()` 里 `from adapters.maya import MayaHost`。
- `harness/webui.py:22` 直接 `from adapters.fake import FakeHost`；`harness/webui.py:233`、`harness/webui.py:316` 在运行时 `from adapters.maya import MayaHost`。
- 宿主选择是硬编码白名单：`harness/cli.py:28-37`、`harness/cli.py:147`（`choices`）、`harness/webui.py:79`、`harness/webui.py:229`、`harness/webui.py:311-318`；前端宿主列表也写死在 `harness/ui.html:437-440`。

影响：

- 字面上的「禁止 import 宿主 SDK」是满足的，但「宿主相关代码只能出现在 adapters/」和多宿主目标「换宿主只改 adapters/」没有完全做到。新增 Blender/UE 宿主时，除了写 `adapters/`，还要改 `harness/cli.py`、`harness/webui.py`、`harness/ui.html` 的枚举和分支。
- 当前 Maya/fake 运行不受影响；这是就绪度问题，不是当场功能故障。

修复建议：

- 在 `adapters/` 提供一个宿主工厂/注册表（例如 `adapters/registry.py` 的 `create_host(name, **config)`），`harness/cli.py` 和 `harness/webui.py` 只拿协议对象，不再写具体类名。
- 宿主列表从后端配置或 `/api/hosts` 返回，前端不再硬编码 `<option>`。
- `harness/` 只依赖 `harness/adapter.py:23` 的 `HostAdapter` 协议。

---

## 2. harness/ 只用标准库

**结论：满足。**

证据：

- `tests/test_boundaries.py:40-49` 对 `harness/*.py` 的每个 import 检查 `sys.stdlib_module_names`；`tests/test_boundaries.py:18` 允许 `harness`、`adapters` 两个自身包。
- 本次 `run_tests.py` 通过，等价于逐个文件检查通过。
- 抽查实际 import：`harness/ops.py:9-10`（`dataclasses`/`typing`）、`harness/loop.py:9-18`（`dataclasses`/`typing` + 自身包）、`harness/webui.py:12-20`（`argparse`/`json`/`threading`/`time`/`webbrowser`/`http.server`/`pathlib`/`typing`/`urllib.parse`）、`harness/llm.py:9-18`（`json`/`os`/`re`/`urllib`/`typing` + 自身包），没有第三方库。
- `harness/ui.html:7` 只有一个 `data:` 内联 favicon；页面没有外部 `<script src>`、外部样式表或 CDN。

说明：

- `harness/cli.py`、`harness/webui.py` import 了 `adapters.fake`/`adapters.maya`，这是项目自身包，不是第三方依赖；但它引出了第 1 条的反向依赖问题。

---

## 3. 单位在 apply 边界统一为米/度；换算只在 adapter；无厘米/Blender 单位泄漏

**结论：部分满足。**

满足的部分：

- 契约文档明确：`harness/adapter.py:6`「apply 的入参和出参统一用米/度；adapter 内部自己换算」；`harness/adapter.py:25` 定义 `units_per_meter`；`:39-44` 提供 `to_host_vec`/`to_meters_vec`。
- `harness/model.py:3` 声明内部一律米/度；`harness/model.py:21-23` 的 translate/rotate/scale 是抽象字段。
- Maya 侧：`adapters/maya.py:21` `units_per_meter = 100.0`；`adapters/maya_server.py:27,43-50` 只对 translate 做厘米换算；`adapters/maya_server.py:203`、`:257` 的 rotate 直接按度传给 `cmds.xform`，没有乘单位系数。
- 计划层：`harness/llm.py:160,172` 的提示词明确「坐标单位是米」；`skills/batch-place/SKILL.md` 的尺度参考也用米。
- `demo --auto` 实测对外坐标始终是米：`units_per_meter=1` 时内部 `-3`，`units_per_meter=100` 时内部 `-300`，对外都是 `-3`（`harness/cli.py:126-132`）。

违反/缺口：

1. **FakeHost 把旋转角当长度换算**：`adapters/fake.py:109` 创建时 `rotate=tuple(self._in(rotate or ...))`；`adapters/fake.py:152-153` 修改旋转时先 `self._out(node.rotate)` 再 `self._in(rotate)`。`_in/_out` 是长度换算（乘/除 `units_per_meter`），旋转是度，不应该乘。实测 `FakeHost(units_per_meter=100)`：
   - `create(rotate=[45,0,0])` → 对外 `45`，内部 `(4500.0, 0.0, 0.0)`；
   - `transform(rotate=[10,0,0])` → 对外 `10`，内部 `(1000.0, 0.0, 0.0)`。
   对外结果被 `_emit` 的 `_out` 除回来了，所以普通用户看不出来；但任何直接读内部 rotate 的逻辑（调试、未来宿主对齐、换算校验）都会差 100 倍。Maya 侧没有这个问题（`adapters/maya_server.py:203,257`）。
2. **测试断言里的厘米值**：`tests/test_harness.py:125-129` 注释写「内部按宿主单位存：第 3 个物体 2 米 -> 200 厘米」，并 `assertAlmostEqual(..., 200.0)`。这是有意的边界守门测试，但字面上违反了「禁止把厘米泄漏进测试断言」；AGENTS 没有把这条测试列为例外。
3. **演示参数里的宿主单位**：`harness/cli.py:32`、`:179` 出现 `units_per_meter=100.0` / `100.0`。它是构造 adapter 的系数，不是业务坐标，影响较小，但严格看仍是 harness 文件里的宿主单位常量。
4. **旋转单位没有写进 schema/提示词**：`harness/ops.py:50`（create 的 `rotate`）和 `harness/ops.py:76`（transform 的 `rotate`）只有 `VEC3`，没有说明「度」；`harness/llm.py:160,172` 只说了「坐标单位是米」。真实模型可能按弧度或随意数值输出。

影响：

- FakeHost 的 rotate 内部值错误是隐藏的单位 bug；在 `fake-cm`（`units_per_meter=100`）下最明显，`units_per_meter=1` 时看不出。
- 对外的 `apply` 结果目前仍是度，所以还没有污染 harness 的公开返回值；但内部状态已经不符合「内部一律米/度」的约定，未来接第二个宿主时容易把错误当成基准。
- 测试断言和演示常量让「无厘米泄漏」这条不能算完全满足。

修复建议：

- `adapters/fake.py:109,152-153` 的 rotate 改为 `tuple(float(v) for v in rotate)` / 直接存 float，不经过 `_in/_out`；`scale` 已经正确，不需要换算。
- `tests/test_harness.py` 增加 rotate 的跨单位断言：同一个 `rotate=[45,0,0]` 在 `units_per_meter=1` 和 `100` 下，对外和内部都应是 45；同时把 200.0 的断言注释为「宿主内部单位校验」，或在 AGENTS 明确这是允许的例外。
- `harness/ops.py:50,76` 给 `rotate` 加 `description: "欧拉角，单位度"`；`harness/llm.py:160,172` 补一句「旋转单位是度」。

---

## 4. 写操作返回逆操作；读操作返回 None；restore 不在工具清单、模型不可直接调用

**结论：部分满足。**

满足的部分（逐个操作实测，不是抽样）：

| 操作 | 写/读 | FakeHost 逆操作 | Maya 逆操作 |
|---|---|---|---|
| `create` | 写 | `delete`（`adapters/fake.py:114`） | `delete`（`adapters/maya_server.py:213`） |
| `delete` | 写 | `restore`（`adapters/fake.py:121`） | `restore`（`adapters/maya_server.py:224`） |
| `transform` | 写 | `transform`（`adapters/fake.py:158`） | `transform`（`adapters/maya_server.py:261`） |
| `material` | 写 | `material`（`adapters/fake.py:165`） | `material`（`adapters/maya_server.py:268`） |
| `parent` | 写 | `parent`（`adapters/fake.py:175`） | `parent`（`adapters/maya_server.py:280`） |
| `duplicate` | 写 | `delete`（`adapters/fake.py:191`） | `delete`（`adapters/maya_server.py:287`） |
| `inspect` | 读 | `None`（`adapters/fake.py:193-194`） | `None`（`adapters/maya_server.py:290-291`） |
| `snapshot` | 读 | `None`（`adapters/fake.py:196-205`） | `None`（`adapters/maya_server.py:294-305`） |

- `harness/ops.py:39-150` 的 `OPS` 只有 8 个工具，没有 `restore`；`harness/ops.py:152` 的 `MUTATING_OPS` 也不含它。
- `harness/registry.py:25-26` 只把 `adapter.supports()` 里的操作放进工具清单；`registry.names()` 实测为 `create/delete/transform/material/parent/duplicate/inspect/snapshot`，没有 `restore`；`registry.call("restore", ...)` 实测抛 `UnknownTool`。
- `restore` 只在 adapter 内部实现（`adapters/fake.py:123-128`、`adapters/maya_server.py:227-241`），作为 `delete` 的逆操作使用。

缺口：

1. **registry 不强制写操作返回逆操作**：`harness/registry.py:65-67` 只有在 `spec.mutating and inverse` 都为真时才 `undo.record`；`harness/undo.py:25-27` 对 `None` 也直接 `return`。实测一个「声称 mutating 但返回 `(result, None)`」的 adapter，`registry.call` 正常返回，`undo.depth` 仍为 0，没有任何异常。这正是 AGENTS 第 4 条要防的「撤销栈静默错位」。
2. **bridge 层可直接调用 `restore`**：`adapters/maya_server.py:308-318` 的 `_OPS` 包含 `restore`，`:323-339` 的 `_dispatch` 不做工具空间白名单，`:531-545` 的客户端处理直接执行 `message["op"]`。模型通过 `registry` 不能调用 `restore`，但任何能连上 `127.0.0.1:7002` 的本地进程都可以发送 `{"op":"restore",...}` 或 `{"op":"__empty_trash__",...}`（见 bug B7）。

影响：

- 当前 fake/Maya 实现都返回了逆操作，所以正常路径的撤销是完整的；但防线在「实现约定」而不是代码，未来接新宿主时漏一个 `return inverse` 不会报错，只会让撤销栈少一步。
- bridge 的 `restore`/`__empty_trash__` 绕过 harness 的批准和工具清单，属于宿主侧权限缺口，不是模型直接调用，但同样需要防。

修复建议：

- `harness/registry.py:65-67`：对 `spec.mutating` 断言 `inverse` 是 `dict` 且包含 `op`/`args`，否则抛 `AdapterError`（或 `ValueError`）；`harness/undo.py:25-27` 同样不要静默吞掉 mutating 的 `None`。
- Maya bridge：为 `_dispatch` 增加 op 白名单，把 `restore` 和 `__empty_trash__` 从普通请求路径移除，或加一次性 token/握手，只允许 harness 客户端调用维护操作。

---

## 5. 宿主侧写操作包 undo chunk；两层撤销都维护

**结论：部分满足。**

满足的部分：

- `adapters/maya_server.py:320` 定义 `_READ_ONLY = {"inspect", "snapshot"}`；`:323-339` 的 `_dispatch` 对所有非只读 op 执行 `cmds.undoInfo(openChunk=True, chunkName=f"agent:{op}")`，并在 `finally` 里 `closeChunk`。`create/delete/restore/transform/material/parent/duplicate` 都走这个入口。
- `adapters/maya_server.py:452-456` 的 `undo_chunk_works` 自检：创建一个 `st_undo`，调用一次 `cmds.undo()`，断言节点消失，证明「一个 chunk = 一次 Ctrl+Z」。
- harness 层：`harness/undo.py:15-53` 维护 `_undo`/`_redo`；`harness/registry.py:65-67` 在写操作成功后记录逆操作；`harness/loop.py:170` 输出撤销栈深度；`harness/undo.py:37-39` 通过 `adapter.apply` 执行逆操作。
- `__empty_trash__` 在 `adapters/maya_server.py:324-327` 明确不开 chunk、不可撤销，这是设计取舍。

缺口：

1. **逆操作失败时先 `pop` 后执行**：`harness/undo.py:36-40` 先 `self._undo.pop()`，再 `self.adapter.apply(...)`。如果 adapter 抛异常（例如节点已被外部删除、回收站被清空），这一条逆操作已经从栈里消失，`_redo` 也没有记录。实测：
   - `create("gone")` → `delete("gone")`，撤销深度 2；
   - 直接 `empty_trash()` 永久删除；
   - `undo(1)` 抛 `AdapterError: 找不到物体`，深度从 2 变成 1，delete 的逆操作永久丢失。
   README 已说明「清空回收站后对应撤销会失效」，但「失效」不应等于「栈项被静默 pop 掉」；失败后应保留该条或标记为 dead。
2. **Maya 的 create 可能部分写入且无 harness 逆操作**：`adapters/maya_server.py:190` 先创建节点（`cmds.polyCube`/`group`/`light`/`camera`），`:208-210` 才解析并设置 parent。如果 parent 名字不存在，`_resolve(parent)` 抛错，节点已经留在场景里；`_dispatch` 会关闭 undo chunk，宿主 Ctrl+Z 可以退掉，但 `registry.call` 因异常没有拿到逆操作，harness 撤销栈不会记录这一步。对比 `adapters/fake.py:103`，FakeHost 是先 `_resolve(parent)` 再创建节点，不会留下半成品。

影响：

- 正常成功路径两层都在维护；异常路径下 harness 栈可能与宿主场景不一致，用户按「撤销」按钮和按 Maya Ctrl+Z 会得到不同结果。
- Maya create 的「先建后解析 parent」是真实的半写入风险，尤其在模型给出错误 parent 名字时。

修复建议：

- `harness/undo.py:31-41`：先 `peek` 最后一条，`adapter.apply` 成功后再 `pop`；失败时保留该条并向上抛错，或把它移到 dead-letter 列表，保证栈深度不会无故减少。
- `adapters/maya_server.py:180-213`：在创建节点前先 `_resolve(parent)`；或者把创建/parent/材质放在 try/except 中，失败时 `cmds.delete` 已建节点再抛错。

---

## 6. 工具名语义化；id 同时接受 id 和唯一名称

**结论：满足。**

证据：

- `harness/ops.py:39-150` 的 8 个工具是 `create/delete/transform/material/parent/duplicate/inspect/snapshot`，都是语义操作，不是 `cmds.polyCube`、`cmds.xform` 之类宿主命令的镜像；`harness/ops.py:42,59,69,85,99,113,127,138` 的 summary 也是面向行为的描述。
- FakeHost 的 `_resolve`（`adapters/fake.py:56-74`）先按 id 查 `_nodes`，再按唯一 `name` 匹配；重名时明确报「名字不唯一，请用 id」。每个带 `id`/`parent` 的操作都走它：
  - `create` 的 parent：`adapters/fake.py:103`
  - `delete`：`:118`
  - `restore`：`:125`
  - `transform`：`:146`
  - `material`：`:161`
  - `parent`（id 与 parent）：`:168,170`
  - `duplicate`：`:178`
  - `inspect`：`:194`
- 实测逐个用 name 和 id 调用：`create(parent="G")`、`create(parent=<id>)`、`delete(id="Box2")`、`transform(id="Box")`、`material(id="Box")`、`parent(id="Box", parent="G")`、`duplicate(id="Box")`、`inspect(id="Box")`、`inspect(id=<id>)` 全部成功，且 name 与 id 解析到同一节点。
- Maya 的 `_resolve`（`adapters/maya_server.py:87-113`）同时支持 long name 和唯一 short name；AST 逐个核对 `_op_*`：`_op_create`（parent）、`_op_delete`、`_op_restore`、`_op_transform`、`_op_material`、`_op_parent`、`_op_duplicate`、`_op_inspect` 都调用 `_resolve`；`_op_snapshot` 没有 id 参数，不需要。
- 能力协商：`harness/registry.py:25-26` 只暴露 adapter `supports()` 的操作，`harness/ops.py:152` 的 `MUTATING_OPS` 只用于权限判断，没有把宿主命令泄漏进工具名。

注意：

- `duplicate` 的 summary 写「复制一个物体（含子物体）」（`harness/ops.py:114`），但 FakeHost 只复制节点自身（`adapters/fake.py:177-191`），Maya 也只是 `cmds.duplicate(node)` 不带 `-rr`（`adapters/maya_server.py:283-287`）。这是语义行为 bug（见 B4），不是 id/名称解析问题，所以本条仍判满足。

---

## 7. 默认不联网；真实模型只能 --llm openai + HARNESS_LLM_*；地址/Key/模型名不写死

**结论：部分满足。**

满足的部分：

- CLI 默认离线：`harness/cli.py:149` 的 `--llm` 默认 `"scripted"`；`harness/cli.py:44` 只有在 `args.llm == "openai"` 时才构造 `OpenAICompatLLM()`。
- `OpenAICompatLLM` 的地址、Key、模型默认都从环境变量取，缺省为空：`harness/llm.py:195-197`；`:202-206` 在 base_url/model 为空时直接报错，不会偷偷回退到某个公网地址。
- `harness/config.py:18-23` 的 `DEFAULTS` 是空字符串；`:25-30` 只从 `HARNESS_LLM_*` 覆盖；`:16` 的本地配置是项目根 `harness.local.json`，且 `.gitignore:8` 已排除。
- webui 后端在收到请求但没给 `llm` 时默认 `"scripted"`：`harness/webui.py:69`。
- 代码里没有写死 API Key；`tests/test_config.py` 里的 `sk-test` 只是测试夹具。

违反/缺口：

1. **前端写死地址和模型名**：`harness/ui.html:491` 的 placeholder 是 `https://api.deepseek.com/v1`，`:496` 是 `deepseek-chat`；`:1145-1146` 在读取配置后还会用这两个值兜底：
   ```js
   $("#baseUrl").value = config.base_url || "https://api.deepseek.com/v1";
   $("#modelName").value = config.model || "deepseek-chat";
   ```
   这直接违反「地址、Key、模型名一律不得写死进代码」。
2. **前端默认选中真实模型**：`harness/ui.html:442-445` 的 `<select id="model">` 第一项是 `openai`，第二项才是 `scripted`，没有 `selected` 或其他脚本改默认；发送时 `harness/ui.html:1073` 用 `llm: $("#model").value`。所以打开面板直接输入目标发送，默认走 `openai`，不是离线规则。
3. **webui 的真实模型启用路径不是 `--llm openai` + env**：`harness/webui.py:326` 在 `llm == "openai"` 时用 `OpenAICompatLLM.from_config()`，读的是 `harness.local.json`（`harness/config.py:16`），不是 CLI 的 `--llm openai`；`harness/webui.py:163-182` 的「测试模型」也会直接发请求。

触发条件与影响：

- 打开 `python -m harness.webui`，不切模型，直接输入目标并发送：`llm` 默认是 `openai`。
  - 如果 `harness.local.json` 里已有配置：计划生成阶段（在用户批准之前）就会向该地址发请求。
  - 如果没有配置：`OpenAICompatLLM.from_config()` 抛 `RuntimeError`，该次运行直接失败，用户会以为离线规则也不可用。
- 这同时违反「默认不联网」和「真实模型只能通过 `--llm openai` + `HARNESS_LLM_*`」两条字面要求；后端默认值本身是离线的，问题集中在前端默认值和兜底地址。

修复建议：

- `harness/ui.html:442-445` 把 `scripted` 设为第一项或加 `selected`；`harness/ui.html:491,496` 改成空 placeholder；`:1145-1146` 去掉 `|| "https://..."`/`|| "deepseek-chat"`，只用配置值。
- 如果 webui 允许本地 JSON 配置，就在 AGENTS 第 7 条明确「面板显式保存配置」也是一种允许的启用方式；否则让 webui 的 openai 路径也要求 `--llm openai` 或 `HARNESS_LLM_*`。

---

## 8. 未经计划批准不得写入；auto 只在测试和显式 --auto

**结论：部分满足。**

满足的部分：

- `harness/policy.py:17` 默认 `mode = "approve_writes"`；`:26` 只有 `mode == "auto"` 才跳过计划批准。
- `harness/loop.py:89-99` 的顺序是：`llm.plan` → `emit("plan")` → `needs_plan_approval()` 且 `approve(plan)` 为真才继续；`harness/loop.py:189-199` 的 ReAct 路径同样先批准。
- 批准前唯一的宿主调用是 `scene_summary` 的 `snapshot`（`harness/loop.py:68`），是只读操作；没有 create/delete/transform 等写调用。
- `tests/test_harness.py:64-68`（test_01）和 `tests/test_harness.py:231-237`（test_12）验证「拒绝批准后场景仍为空」；`tests/test_webui.py:49-59` 验证面板在 `auto=False` 时停在 `awaiting_approval`，批准后才完成。

缺口：

1. **webui 的第三条 auto 路径**：`harness/ui.html:446` 有一个「自动批准计划」复选框（默认未勾选），发送时 `harness/ui.html:1076` 把它放进 `auto`；`harness/webui.py:71` 读取 `auto`，`:107` 放进 cfg，`:327` 构造 `Policy(mode="auto" if cfg["auto"] else "approve_writes")`。这是用户显式勾选，默认安全，但不是约束文字里的「测试 + 显式 `--auto`」。
2. **布尔强转**：`harness/webui.py:71` 是 `auto = bool(config.get("auto"))`；`:436` 是 `self.session.approve(bool(body.get("approved")))`。如果 HTTP 客户端发 JSON 字符串 `"false"`，`bool("false")` 为 `True`，会被当成「自动批准」或「批准」。UI 自己发的是布尔值，所以正常 UI 路径没问题；但本地 API 是公开的，这是一个真实的输入校验缺口。

影响：

- 默认路径安全：CLI 不带 `--auto`、webui 不勾选时都必须批准；批准前不写。
- 但「auto 只出现在测试和显式 --auto」的字面被 webui 复选框打破；布尔强转可能让一个本意拒绝的 API 调用变成批准/自动执行，属于约束 8 相关的安全边界问题。

修复建议：

- 要么删除面板的 auto 复选框，要么在 AGENTS 第 8 条把「面板显式勾选自动批准」列为允许场景，并保持默认关闭。
- `harness/webui.py:71,436` 用一个严格的布尔解析函数（只接受 `True`/`False`，或 `"true"`/`"false"`/`1`/`0`），拒绝其他类型；不要直接用 `bool()`。

---

## 真 bug 列表（只记录，未修复）

| ID | 严重度 | 文件:行号 | 触发条件 | 影响 | 建议 |
|---|---|---|---|---|---|
| B1 | 高 | `adapters/fake.py:109`、`adapters/fake.py:152-153` | `FakeHost(units_per_meter=100)` 下 create/transform 传 `rotate=[45,0,0]` 或 `[10,0,0]` | 内部存 4500/1000（度被乘 100），对外被 `_out` 除回 45/10，隐藏 100 倍单位错误；Maya 侧正确 | rotate 不经过 `_in/_out`，直接存 float；test_04 增加 rotate 跨单位断言 |
| B2 | 高 | `harness/registry.py:65-67`、`harness/undo.py:25-27` | 任何 `mutating=True` 的 adapter 操作返回 `(result, None)` | `registry.call` 正常返回，撤销栈静默不记录（实测 depth 0），违反「写操作必须返回逆操作」的防线 | registry 对 mutating 断言 inverse 是含 `op`/`args` 的 dict；不要静默 `return` |
| B3 | 中 | `harness/undo.py:36-40` | create→delete→`empty_trash()`→`undo(1)` | `_undo.pop()` 在 `adapter.apply` 之前执行；逆操作抛 `AdapterError` 后该条永久丢失（实测深度 2→1） | 先 peek，apply 成功后再 pop；失败保留或移入 dead-letter |
| B4 | 中 | `harness/ops.py:114`、`adapters/fake.py:177-191`、`adapters/maya_server.py:283-287` | 对带子物体的 group 执行 `duplicate` | summary 说「含子物体」，实际只复制节点自身；实测副本 `children=[]` | 实现子树复制（Maya `cmds.duplicate(..., rr=True)` 或递归），或把 summary 改成「只复制单个物体」 |
| B5 | 中 | `adapters/maya_server.py:180-207`、`harness/ops.py:44-55`、`adapters/fake.py:93-114` | 计划给 `create` 传 `material`（Maya 支持，schema/fake 不支持） | FakeHost 抛 `TypeError: ... unexpected keyword argument 'material'`；同一计划在 Maya 成功、在 fake 失败 | 要么把 `material` 加入 ops schema 并让 fake 实现，要么从 Maya create 移除该参数 |
| B6 | 中-高 | `harness/ui.html:442-445,491,496,1073,1145-1146`、`harness/webui.py:326` | 打开面板，保持默认模型（openai），输入目标发送 | 若 `harness.local.json` 有配置，计划阶段在批准前联网；若没有配置，直接 `RuntimeError`；地址/模型名写死 | 默认 `scripted`；去掉 DeepSeek URL/模型兜底；明确 webui 的启用方式 |
| B7 | 中 | `adapters/maya_server.py:308-318,323-339,531-545` | 本机任意进程连接 `127.0.0.1:7002`，发送 `{"op":"restore"...}` 或 `{"op":"__empty_trash__"...}` | 绕过 harness 批准、工具清单和 registry，直接改场景/清回收站 | `_dispatch` 加 op 白名单，维护操作单独鉴权；bridge 加 token/握手 |
| B8 | 中 | `adapters/maya_server.py:190,208-210`（对比 `adapters/fake.py:103`） | `create` 的 `parent` 指向不存在的名字 | Maya 先创建节点再解析 parent，解析失败后节点留在场景；harness 因异常没有逆操作记录，只有宿主 Ctrl+Z 能退 | 创建前先 `_resolve(parent)`；或失败时删除已建节点并抛错 |
| B9 | 中 | `harness/webui.py:71`、`harness/webui.py:436` | HTTP 客户端发送 `{"auto":"false"}` 或 `{"approved":"false"}` | `bool("false")` 为 `True`，导致意外自动批准/批准 | 严格布尔解析，只接受 `true/false/1/0` 或原生布尔 |
| B10 | 低 | `harness/cli.py:127` | 在 `portability_demo` 中换成没有 `_nodes` 私有字段的 adapter | `AttributeError`，demo 的「换宿主验证」失效；暴露 harness 对 adapter 私有状态的依赖 | adapter 提供只读调试接口，或去掉对 `_nodes` 的直接访问 |

补充（不是独立 bug，已并入第 3 条）：`harness/llm.py:160,172` 与 `harness/ops.py:50,76` 没有说明旋转单位是度，真实模型可能输出弧度。

---

## 实际执行过的验证命令与结果

| 命令 | 结果 |
|---|---|
| `git status --porcelain` / `git branch --show-current` | 审计开始时为空、`main`；审计过程中出现 `M README.md`、`M tests/test_webui.py`（并行修改，本审计未触碰） |
| `python run_tests.py`（审计开始） | `Ran 31 tests ... OK`，`全部通过：31 / 31` |
| `python run_tests.py`（审计结束，当前工作区） | `Ran 36 tests ... OK`，`全部通过：36 / 36` |
| `python -m harness.cli demo --auto` | 8 步全部执行；撤销栈深度 7；撤销 3 步/重做 2 步正常；`units_per_meter=1` 样本内部 `-3`，`=100` 内部 `-300`，对外都是 `-3` 米 |
| `audit_probe.py`（临时只读探针） | 8 个 op 的 name/id 解析通过；`restore` 不在 `registry.names()`，`registry.call("restore")` 抛 `UnknownTool`；坏 adapter 返回 `None` 逆操作后 `undo.depth == 0` |
| `audit_probe2.py` | `duplicate` 带子 group 的副本 `children=[]`；`create(material=...)` 在 FakeHost 抛 `TypeError` |
| `audit_probe3.py` | `FakeHost(units=100)` create rotate 内部 `4500.0`、transform rotate 内部 `1000.0`；清空回收站后 `undo` 深度 `2 -> 1` 并抛 `AdapterError` |
| `grep`/AST 检查 | `harness/*.py` 无宿主 SDK import；`harness/ui.html` 无外部 `<script src>`/样式表；`ui.html` 的 DeepSeek URL/模型名命中硬编码位置 |

> 本审计没有 commit，也没有修改 `harness/`、`adapters/`、`README.md`、`tests/` 的现有内容；唯一新增文件是 `AUDIT.md`。
