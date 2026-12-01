# 无限之心复刻 · 最小 Agent Harness

把「无限之心 OS」那套做事方式抽出来，做成宿主无关的最小实现：
**说目标 → 出计划 → 人批准 → 在宿主里逐步执行 → 每步可撤销 → 中途可插话**。

当前第一个宿主是 **Maya**（进程外循环 + Maya 内 bridge），架构上也已经能接别的宿主——
换宿主只改 `adapters/`，`harness/` 一行不动（`tests/test_04` 就是这条证据）。

## 现在能跑什么

```bash
# 离线跑通全链路（规则模型，不联网、不花钱）
python -m harness.cli demo --auto

# 带人工批准
python -m harness.cli demo

# 执行到第 1 步后插话「改成 3 个物体」
python -m harness.cli demo --auto --steer-at 1 --steer "改成 3 个物体"

# 验收测试
python -m unittest discover -s tests -v
```

需要真实模型时（OpenAI 兼容接口，地址不写死）：

```bash
set HARNESS_LLM_BASE_URL=https://api.example.com/v1
set HARNESS_LLM_API_KEY=sk-...
set HARNESS_LLM_MODEL=some-model
python -m harness.cli demo --llm openai
```

## 接 Maya

1. 打开 Maya，在 Script Editor（Python 标签）里执行：

   ```python
   exec(open(r"C:\code\无限之心复刻\adapters\maya_server.py", encoding="utf-8").read())
   start_bridge(7002)
   ```

2. 另开一个终端：

   ```bash
   python -m harness.cli demo --adapter maya --port 7002
   ```

3. 先在空场景里跑一次 `snapshot` 确认链路，再跑完整 demo。

> `adapters/maya_server.py` 尚未在真 Maya 上验证，所有操作都包了 undo chunk，
> 出错会原样把异常带回客户端，不会静默失败。

## 结构

```
harness/           宿主无关（这块是可复用的「思路」）
  model.py         Node / Step / Plan
  ops.py           动作空间：8 个原子操作 + 是否写操作
  adapter.py       宿主契约：apply(op, args) -> (结果, 逆操作)
  registry.py      能力协商 + 工具注册 + 记账（写操作自动进撤销栈）
  undo.py          逆操作栈（undo/redo）
  policy.py        权限闸门（auto / approve_writes / approve_each）
  skills.py        渐进式加载的 SKILL.md
  loop.py          计划 → 批准 → 执行 → 观察；失败可修复、可插话
  llm.py           模型接口 + 离线规则模型 + OpenAI 兼容实现
  cli.py           命令行演示
adapters/          换这里就换宿主
  fake.py          内存场景（测试与跨宿主对照）
  maya.py          Maya 客户端
  maya_server.py   Maya 内 bridge（主线程执行 + undo chunk）
skills/            领域知识（可开关）
tests/             8 条验收测试
```

## 验收对照

| 标准 | 测试 |
|---|---|
| 未批准前不写任何东西 | `test_01` |
| 每步可撤销、可重做 | `test_02` |
| 中途插话能改变后续执行 | `test_03` |
| 换宿主只换 adapter | `test_04` |
| Skill 可加载、可关闭 | `test_05` |
| 计划里有不存在的工具不会崩 | `test_06` |

## 几个刻意的设计选择

**动作空间是语义化的，不是 API 的镜像。** 只有 8 个操作（create/delete/transform/material/parent/duplicate/inspect/snapshot），
且 `id` 字段同时接受 id 和唯一名称——因为模型天然按名字思考。

**单位在边界统一成米。** Maya 内部是厘米，Blender 是米；adapter 负责换算，
harness 和模型永远只谈米。这是「换宿主」真正成立的地方，不是改个类名。

**撤销是两层。** 宿主 undo 只回滚场景；harness 自己的逆操作栈才是 Agent 状态的真相，
所以换宿主后撤销行为一致。Maya bridge 额外给每个操作包 undo chunk，让用户按 Ctrl+Z 也能退。

**先计划、再批准、后执行。** 不给模型自由循环，是为了让人能审、能拦、能插话。
`--steer-at` 演示的就是执行中途改主意：它只能改「剩下的步骤」，已经建好的东西要改就得显式删除。

**框架推迟引入。** 现在这套是裸 Python，为了验证动作空间和撤销语义；
跑顺之后再换 LangGraph 之类只花半天，而且换得有理有据。

## 已知限制

- 插话只影响剩余步骤，不会自动回滚已完成的动作（那是显式 delete 的职责）。
- 删除后的重做暂不完整（`restore` 的逆操作没有回填到 redo 栈）。
- Maya 的 `material` 只能恢复「原有材质」，无法恢复「原本没有材质」。
- 真实模型接入只做了计划生成，没有做逐工具调用的流式 ReAct。

## 下一步

1. 在真 Maya 上跑通 create → undo → snapshot。
2. 把「逐工具调用」补上：让模型看到每步结果再决定下一步，而不是一次性出完计划。
3. 加视口内面板（PySide6）做瘦客户端，循环仍留在进程外。
4. 第二个宿主（Blender 或 Fusion/UE），用 `test_04` 的方式验证边界没漏。
