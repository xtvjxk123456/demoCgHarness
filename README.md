# 无限之心复刻 · 最小 Agent Harness

把「无限之心 OS」的做事方式抽出来做成宿主无关的最小实现：

**说目标 → 出计划 → 人批准 → 在宿主里逐步执行 → 每步可撤销 → 中途可插话**

第一个宿主是 Maya，后续会接别的宿主。换宿主只改 `adapters/`，`harness/` 一行不动。

---

## 一、先跑起来：三分钟验证

### 0. 环境

- Python **3.10 及以上**（Windows 上 `python --version` 确认）
- **零第三方依赖**，不需要 pip install
- 所有命令都在**项目根目录**执行（就是有 `README.md` 和 `run_tests.py` 的那层）

```powershell
cd C:\code\无限之心复刻
```

### 1. 跑测试（最先做这个）

```powershell
python run_tests.py
```

预期看到结尾是：

```
Ran 36 tests in 0.0xx s

OK

全部通过：36 / 36
```

看到 `全部通过` 就说明环境没问题，可以往下走。**如果这一步不过，后面都不用试。**

> 为什么不用 `python -m unittest`：unittest 把结果写到 stderr，PowerShell 会把它当成错误，
> 刷一屏红色 `NativeCommandError`，即使全过也像挂了。`run_tests.py` 把输出改到 stdout，干净。

### 2. 跑一次完整流程（不打断你）

```powershell
python -m harness.cli demo --auto
```

`--auto` 表示跳过人工批准。预期看到：

1. `计划（8 步）` 和 8 条待办
2. 每步执行时打 `✓`，比如 `✓ building_L (mesh) @(-3, 0, 0)`
3. `撤销栈深度：7`（8 步里有 1 步是只读的 snapshot，不记账）
4. 一段 `撤销 3 步…` 的演示（material 会先占一条，随后少掉 2 个物体），再重做回来
5. 最后 `换宿主验证`，两行对比

### 3. 跑一次带人工批准

```powershell
python -m harness.cli demo
```

它会停在 `批准这个计划吗？[y/N]`。输入 `y` 回车才动手；
输入别的（或不输入直接回车）就取消，**场景里什么都不会写入**——这就是第 1 条验收标准。

### 4. 看「中途插话」

```powershell
python -m harness.cli demo --auto --steer-at 1 --steer "改成 3 个物体"
```

执行完第 1 步后会看到 `↳ 中途插话：['改成 3 个物体']`，
然后计划从 8 步重排成 4 步，最终只有 3 个 mesh。

### 5. 看逐工具 ReAct

```powershell
python -m harness.cli demo --auto --mode react
```

`--mode react` 会一步一步问模型「下一步做什么」，每步都能看到上一步的真实结果。
离线规则模型只是按计划顺序走；要看真正的自适应，需要 `--llm openai` 接真实模型。
插话在 ReAct 模式下会作为反馈传给模型，而不是重排整份计划。

### 6. 打开 Maya 原生工作台（推荐）

在 Maya 的 Script Editor（Python 标签）里执行一次：

```python
import sys
sys.path.insert(0, r"D:\Code\demoCgHarness")
from adapters.maya_web_panel import show
show()
```

会得到一个可停靠的「无限之心 · Maya」面板。它做三件事：

1. 在 Maya 主线程启动 bridge（默认 `7002`）
2. 用外部 Python 3.10 启动本地后端（默认 `8765`）
3. 用 QtWebEngine 载入聊天式工作台，并通过 QWebChannel 提供「选中/定位」能力

**harness 循环、LLM、撤销栈全部在 Maya 进程外面跑**，Maya 只负责停靠、bridge 和主线程执行。
这样既避开 Maya 的线程限制，也不用把核心代码降到 Maya 2022 的 Python 3.7。

想用 `Alt+\`` 打开，再执行：

```python
from adapters.maya_web_panel import install_hotkey
install_hotkey()
```

如果面板提示找不到 Python 3.10，设置环境变量 `HARNESS_PYTHON` 指向
`python.exe`，或把 Python 3.10 加入 PATH。

#### 接真实模型

打开右上角 **⚙ → 模型**：

- Base URL：`https://api.deepseek.com/v1`
- 模型名：`deepseek-chat`
- API Key：你的 DeepSeek Key

点「测试模型」确认后保存。Key 写在项目根目录的 `harness.local.json`，
该文件已被 `.gitignore` 排除；也可以用 `HARNESS_LLM_*` 环境变量覆盖。
不填 Key 时仍可用「离线规则（演示）」跑通流程，但计划是关键词固定的。

#### 浏览器版（备用）

```powershell
python -m harness.webui
```

浏览器打开 `http://127.0.0.1:8765/`。页面和 Maya 内是同一套 `harness/ui.html`，
适合改 UI 或没有 Maya 时调试。浏览器模式连 Maya 需要你先在 Maya 里执行
`start_bridge(7002)`；Maya 内的面板会自动做这一步。

工作台目前包含：

- 聊天式目标输入，Agent 回计划卡
- 计划逐条批准/驳回，执行中可插话、可停止
- 每步状态、结果和场景列表；点场景物体可在 Maya 中选中，⌖ 可定位
- 撤销/重做、清空回收站
- 模型设置与连接测试

工作台默认是**计划批准后逐步观察执行**，不把 `plan / react` 暴露成技术开关；
CLI 里仍保留 `--mode`，只用于开发和对比实验。

默认宿主仍是 `fake`（内存场景），**不会修改 Maya**。要改 Maya，选 `Maya bridge`，
并确认 bridge 在你正在看的那个 Maya 里。Maya 内的面板会自动把宿主固定为 Maya。

---

## 二、终端显示不对时

| 现象 | 原因 | 处理 |
|---|---|---|
| 满屏红色 `NativeCommandError` | 直接用了 `python -m unittest` | 改用 `python run_tests.py` |
| 中文变成 `����` | 终端代码页不是 UTF-8 | 先执行 `chcp 65001`，或在 Windows Terminal 里跑 |
| `No module named harness` | 不在项目根目录 | `cd C:\code\无限之心复刻` 再跑 |
| `No module named maya` | 在普通 Python 里跑了 `maya_server.py` | 它只能在 Maya 内部执行，见下一节 |
| Maya 场景没变化 | 用了 fake / 计划没批准 / bridge 不在当前 Maya | 面板点「测试连接」；选 Maya bridge 并批准执行 |
| 面板提示找不到 Python 3.10 | 外部后端需要系统 Python 3.10+ | 设置 `HARNESS_PYTHON` 指向 `python.exe` |
| Maya 面板空白/一直加载 | 后端启动失败或 8765 被占用 | 看项目根目录 `.harness_backend.log` |

---

## 三、接 Maya

循环在 Maya **外面**跑，Maya 里只放一个很薄的 bridge。

### 第 1 步：在 Maya 里先做自检（**不要跳过**）

打开 Maya → 底部 Script Editor → 切到 **Python** 标签 → 执行：

```python
exec(open(r"C:\code\无限之心复刻\adapters\maya_server.py", encoding="utf-8").read())
run_selftest()
```

它不起网络，直接在 Maya 里跑 9 项检查：创建、变换+逆操作、材质读写+逆操作、
父子保持世界位置、复制、快照、删除+恢复+重做、清空回收站、撤销块。预期结尾：

```
=== harness Maya 自检 ===
  PASS  create
  ...
=== 9 / 9 ===
```

自检结束会把自己建的东西删干净，不会弄脏你的场景。
**如果这里是 FAIL，先别往下走**——问题在 Maya 侧操作，跟网络无关。

### 第 2 步：启动 bridge

同一个 Script Editor 里再执行：

```python
start_bridge(7002)
```

成功会打印 `[infHeart-harness] bridge listening on 127.0.0.1:7002`。

### 第 3 步：连通性检查（别直接跑 demo）

在**项目根目录**另开一个终端：

```powershell
python -c "from adapters.maya import MayaHost; print(MayaHost().apply('snapshot', {})[0][:3])"
```

能看到 Maya 当前场景里的物体（一个列表）就说明链路通了。
报 `连不上 Maya bridge` 就先回第 2 步确认端口。

也可以直接开面板 `python -m harness.webui`，点「测试连接」；它会显示连到的 host
和当前场景的物体数，比命令行更直观。

### 第 4 步：跑完整 demo

```powershell
python -m harness.cli demo --adapter maya --port 7002 --auto
```

### 第 5 步：确认 Ctrl+Z 也能退

在 Maya 里按 Ctrl+Z，应该能一步步退回 demo 建的东西。
（Agent 自己的撤销栈和 Maya 的 undo 是两层，都在维护。）

> ✅ 已在 Maya 2022 上验证：自检 9/9、bridge + `demo --auto` 8 步、
> harness 撤销/重做全部通过。`delete` 现在是软删除，物体移进隐藏回收站，
> 撤销后仍是同一个节点。第一次跑仍建议用空场景，方便观察每一步结果。

---

## 四、目录结构

```
harness/           宿主无关的部分（要复用的「思路」都在这）
  model.py         Node / Step / Plan / Observation 四个数据类
  ops.py           动作空间：8 个原子操作，定义每个操作是否写场景
  adapter.py       宿主契约：apply(op, args) -> (结果, 逆操作)
  registry.py      能力协商 + 工具注册 + 写操作自动记账进撤销栈
  undo.py          逆操作栈（undo / redo）
  policy.py        权限闸门：auto / approve_writes / approve_each
  skills.py        渐进式加载的 SKILL.md
  loop.py          计划/ReAct → 批准 → 执行 → 观察；失败可修复、可插话
  llm.py           模型接口 + 离线规则模型 + OpenAI 兼容实现（plan / next_action）
  config.py        本地模型配置（harness.local.json，已 gitignore）
  cli.py           命令行演示
  webui.py         本地 Web 后端 + 会话 API
  ui.html          聊天式工作台前端（无构建步骤）

adapters/          换宿主只动这里
  fake.py          内存场景，测试和跨宿主对照用
  maya.py          Maya 客户端（只负责传输）
  maya_server.py   Maya 内部 bridge（主线程执行 + undo chunk）
  maya_web_panel.py Maya 原生停靠壳（QtWebEngine + QWebChannel）

skills/            领域知识，可开关
  scene-health-check/SKILL.md
  batch-place/SKILL.md

tests/             36 个测试
run_tests.py       测试入口（绕开 PowerShell 的红字问题）
```

---

## 五、如何换一个新宿主

接一个新宿主 = 在 `adapters/` 加一个类，实现 `harness/adapter.py:23` 的 `HostAdapter` 协议。
harness 的语义层不认宿主，只认 `apply(op, args)` 这个边界；要额外动的是「选哪个 adapter」（见下）。

**adapters/ 里要提供什么**（照 `adapters/fake.py` 写语义，跨进程可参考 `adapters/maya.py` + `maya_server.py`）：

- `name`、`units_per_meter`、`apply(op, args) -> (结果, 逆操作)`、`supports() -> set[str]`。
- 每个操作对应一个 `_op_<name>`：进程内直接分派（`adapters/fake.py:35`），或转发给宿主进程（`adapters/maya.py:32` → `maya_server.py:308`）；宿主单位不许出现在参数或返回值里。
- 单位在边界统一为**米/度**，`units_per_meter` 是米→宿主单位的系数（Maya=100），
  换算只在 adapter 内部做（`harness/adapter.py:39` 的 `to_host_vec` / `to_meters_vec`）。
- `mutating=True` 的写操作**必须**返回逆操作 `{"op": ..., "args": {...}}`，`inspect` / `snapshot` 返回 `None`；
  漏返回不报错，只会让撤销栈静默漏记（`harness/registry.py:66`）。
- `id` 必须同时接受 id 和唯一名称（`adapters/fake.py:56`）；`supports()` 只列真做得到的操作，
  `harness/registry.py:25` 会据此裁掉工具——做不到的不要伪造。
- 8 个语义操作：create / delete / transform / material / parent / duplicate / inspect / snapshot；
  逆操作 `restore` 是内部操作，不在 `harness/ops.py` 的工具清单里。
- 宿主侧写操作包一个 undo chunk（Maya：`adapters/maya_server.py:333`），让 Ctrl+Z 也能一步退掉。
- 回收站不是协议的一部分：`empty_trash()` 是可选扩展，`harness/webui.py:333` 用 `hasattr` 探测。

**怎么被 CLI / 后端选中**：`python -m harness.cli demo --adapter <name>`，名字走硬编码白名单而不是注册机制：
候选在 `harness/cli.py:147` 的 `choices`，构造在 `harness/cli.py:28` 的 `make_adapter`；
Web 后端在 `harness/webui.py:79`、`229`、`311`，`harness/cli.py:173`、`176` 还按名字决定跑不跑撤销/换宿主演示。
新增宿主时这几处都要补。

**为什么其余 harness/ 代码不用动**：工具清单、批准闸门、执行循环、逆操作栈都只依赖 `apply` 和 `supports`，
`harness/loop.py:68` 唯一的宿主调用是 `snapshot`；`test_04` 用同一份计划在 `units_per_meter=1` 和 `100`
上各跑一遍，断言对外坐标一致、内部各按宿主单位存；`tests/test_boundaries.py` 守住「不 import 宿主 SDK / 只用标准库」。

---

## 六、改代码之前先看这个

**新增一个原子操作**要改 4 个地方，顺序不能乱：

1. `harness/ops.py` 加一条 `ToolSpec`
2. `adapters/fake.py` 实现 `_op_<name>`（它是语义的参考实现）
3. `adapters/maya_server.py` 实现同名操作
4. `tests/` 补一条「执行一次 + 撤销一次」的测试

跑 `python run_tests.py` 全绿再提交。完整规则见 `AGENTS.md`，
其中两条已经被 `tests/test_boundaries.py` 变成会失败的检查：
harness 不许 import 宿主 SDK、harness 只许用标准库。

---

## 七、验收标准与对应测试

| 标准 | 测试 |
|---|---|
| 未批准前不写任何东西 | `test_01` / `test_12` |
| 每步可撤销、可重做 | `test_02` / `test_09` |
| 回收站可永久清空 | `test_15` |
| 中途插话能改变后续执行 | `test_03` / `test_14` |
| 换宿主只换 adapter | `test_04` |
| Skill 可加载、可关闭 | `test_05` |
| 计划里有不存在的工具不会崩 | `test_06` / `test_11` |
| ReAct 能看到结果再决定下一步 | `test_10` |
| ReAct 有步数上限 | `test_13` |
| 停止后不再执行剩余步骤 | `test_03b` |
| 模型配置读写、环境变量覆盖 | `test_config` |
| Web 面板会话语义（自动/审批/连接检查） | `test_webui` |
| Maya 传输协议不依赖 Maya | `test_maya_transport` |
| harness 不碰宿主 SDK / 不用第三方库 | `test_boundaries` |

---

## 八、为什么这么设计

**动作空间是语义化的，不是 API 的镜像。**
只有 8 个操作，`id` 字段同时接受 id 和唯一名称——因为模型按名字思考，
「给售货机上材质」比 `setAttr shadingEngine1.surfaceShader` 更像人话。

**单位在边界统一成米。**
Maya 内部是厘米、Blender 是米；换算只发生在 adapter 里。
demo 最后两行就是证据：同一份计划，`units_per_meter=1` 时内部存 `-3`，
`=100` 时内部存 `-300`，而对外永远报 `-3 米`。

**撤销是两层。**
宿主 undo 只回滚场景；harness 自己的逆操作栈才是 Agent 状态的真相，
所以换宿主后撤销行为一致。

**先计划、再批准、后执行。**
CLI 默认 `plan` 模式不给模型自由循环，是为了让人能审、能拦、能插话。
工作台默认「计划批准后逐步观察执行」；`--mode react` 仍保留给开发和对比实验。

**框架推迟引入。**
现在是裸 Python，为的是先验证动作空间和撤销语义。
跑顺之后再换 LangGraph 之类只花半天，而且换得有理有据。

---

## 九、已知限制（不是 bug）

- 插话只影响**剩余步骤**；已经建好的东西要改，得显式删除。
  在 `plan` 模式下会重排剩余计划；在 `react` 模式下会作为反馈传给模型的下一步。
- Maya 的 `delete` 是软删除：物体移进隐藏组 `__harness_trash__`，不释放内存和文件体积；
  撤销会移回原处。回收站里的名字仍被占用，重新创建同名物体会得到 `name1`；
  需要真正清理时用 `demo --purge-trash`（或 Maya 里 `empty_trash()`），清理后对应撤销会失效。
- 默认 `plan` 模式仍是一次性计划；工作台默认用 `react`（计划批准后逐步观察），
  CLI 的 `--mode` 只用于开发和对比实验。
- 工作台只绑 `127.0.0.1`、单会话、无登录；不要直接暴露到公网。
- 工作台不是自由聊天：交互是「目标 → 计划 → 批准 → 执行 → 插话」，不是多轮对话。

---

## 十、下一步

1. ~~在真 Maya 上跑通 create → undo → snapshot。~~（已在 Maya 2022 上完成）
2. ~~补逐工具调用：让模型看到每步结果再决定下一步。~~（已加 `--mode react`）
3. ~~加交互面板做瘦客户端。~~（已做 Maya QtWebEngine 停靠工作台 + 浏览器备用）
4. 接真实 LLM（DeepSeek / OpenAI 兼容），把计划质量拉起来。
5. 接第二个宿主（Houdini / Blender / UE），用 `test_04` 验证边界没漏。
