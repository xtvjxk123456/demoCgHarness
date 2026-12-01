"""模型接入层。

harness 只依赖一个很窄的协议：plan / replan / repair。
这样循环本身与具体模型解耦，也方便离线用规则模型跑通全流程。
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Protocol

from .config import load_llm_config
from .model import Observation, Plan, Step
from .ops import ToolSpec


class LLM(Protocol):
    def plan(
        self,
        *,
        goal: str,
        tools: list[ToolSpec],
        skills: list[dict[str, str]],
        scene: str,
    ) -> Plan: ...

    def replan(
        self,
        *,
        plan: Plan,
        remaining: list[Step],
        feedback: str,
        scene: str,
    ) -> Plan: ...

    def repair(
        self,
        *,
        plan: Plan,
        step: Step,
        error: str,
        scene: str,
    ) -> Plan: ...

    def next_action(
        self,
        *,
        goal: str,
        plan: Plan,
        history: list[Observation],
        feedback: list[str],
        scene: str,
        tools: list[ToolSpec],
    ) -> Step | None: ...


# --------------------------------------------------------------------------- #
# 离线规则模型：不联网、不花钱，用来验证循环本身
# --------------------------------------------------------------------------- #


def _street_plan(goal: str) -> Plan:
    group = Step("建一个容器，把所有街道物件挂进去", "create", {"kind": "group", "name": "street"})
    objects = [
        Step("左侧楼房", "create", {"kind": "mesh", "name": "building_L", "translate": [-3.0, 0.0, 0.0], "scale": [1.0, 3.0, 1.0], "parent": "street"}, "场景左侧出现一栋高楼"),
        Step("右侧楼房", "create", {"kind": "mesh", "name": "building_R", "translate": [3.0, 0.0, 0.0], "scale": [1.0, 3.0, 1.0], "parent": "street"}, "场景右侧出现一栋高楼"),
        Step("自动售货机", "create", {"kind": "mesh", "name": "vending_machine", "translate": [-1.2, 0.0, -2.0], "parent": "street"}, "巷子里出现售货机"),
        Step("路灯", "create", {"kind": "mesh", "name": "street_lamp", "translate": [1.4, 0.0, -1.6], "parent": "street"}, "巷子里出现路灯"),
        Step("垃圾桶", "create", {"kind": "mesh", "name": "trash_bin", "translate": [0.4, 0.0, -2.4], "parent": "street"}, "巷子里出现垃圾桶"),
        Step("给售货机一个金属材质", "material", {"id": "vending_machine", "material": "metal"}, "售货机带上金属材质"),
        Step("最后确认场景", "snapshot", {}, "能看到 6 个物体挂在 street 下"),
    ]
    return Plan(goal=goal, steps=[group, *objects], rationale="先建容器，再批量摆物件，最后上材质并自检。")


def _cube_plan(goal: str) -> Plan:
    return Plan(
        goal=goal,
        steps=[
            Step("建一个立方体", "create", {"kind": "mesh", "name": "cube"}, "场景里出现一个立方体"),
            Step("看场景确认", "snapshot", {}, "能看到 1 个物体"),
        ],
        rationale="目标只有一个物体，单步完成即可。",
    )


def _generic_plan(goal: str) -> Plan:
    steps = [
        Step(f"建物体 {i + 1}", "create", {"kind": "mesh", "name": f"obj_{i + 1}", "translate": [float(i), 0.0, 0.0]})
        for i in range(3)
    ]
    steps.append(Step("看场景确认", "snapshot", {}, "能看到 3 个物体"))
    return Plan(goal=goal, steps=steps, rationale="目标不具体，先摆三个物体占位。")


class ScriptedLLM:
    """按关键词出计划。用于离线演示与测试，不产生网络请求。"""

    def plan(self, *, goal: str, tools: list[ToolSpec], skills: list[dict[str, str]], scene: str) -> Plan:
        if any(k in goal for k in ("街", "巷", "street")):
            return _street_plan(goal)
        if any(k in goal for k in ("立方体", "cube", "盒子")):
            return _cube_plan(goal)
        return _generic_plan(goal)

    def replan(self, *, plan: Plan, remaining: list[Step], feedback: str, scene: str) -> Plan:
        limit = _extract_count(feedback)
        if limit is None:
            return Plan(goal=plan.goal, steps=remaining, rationale="收到反馈但没有数量要求，按原计划继续。")
        creates = [s for s in remaining if s.tool == "create" and s.args.get("kind") == "mesh"]
        keep = creates[:limit]
        tail = [s for s in remaining if s.tool in ("snapshot",)]
        return Plan(
            goal=plan.goal,
            steps=keep + tail,
            rationale=f"按反馈把物体数量改成 {limit} 个。",
        )

    def repair(self, *, plan: Plan, step: Step, error: str, scene: str) -> Plan:
        return Plan(goal=plan.goal, steps=[], rationale=f"步骤失败（{error}），规则模型不自动重试。")

    def next_action(
        self,
        *,
        goal: str,
        plan: Plan,
        history: list[Observation],
        feedback: list[str],
        scene: str,
        tools: list[ToolSpec],
    ) -> Step | None:
        """规则模型：严格按批准的计划顺序走，走完就停。"""
        index = len(history)
        if index >= len(plan.steps):
            return None
        return plan.steps[index]


def _extract_count(text: str) -> int | None:
    match = re.search(r"(\d+)\s*个", text)
    return int(match.group(1)) if match else None


# --------------------------------------------------------------------------- #
# OpenAI 兼容接口（可选，默认不启用）
# --------------------------------------------------------------------------- #

_PLAN_PROMPT = """你是一个 3D 场景 Agent 的规划器。
根据用户目标，输出一个 JSON 计划，格式：
{"rationale": "一句话说明思路",
 "steps": [{"title": "这一步做什么", "tool": "工具名", "args": {...}, "expect": "做完能看到什么"}]}

规则：
- 只能用给定的工具，args 必须符合工具参数定义。
- 新建物体时给它一个有语义的 name；后续步骤可以用 name 引用该物体（不必知道 id）。
- 坐标单位是米，Y 轴向上。
- 步骤要少而明确，做得到的才写进去。"""


_REACT_PROMPT = """你是一个 3D 场景 Agent 的执行器。
已批准的计划、已执行的步骤和当前场景都会给你。
每次只输出一个 JSON 动作：
{"title": "这一步做什么", "tool": "工具名", "args": {...}, "expect": "做完能看到什么"}
如果计划已经完成或无法继续，输出 {"done": true}。

规则：
- 只能用给定的工具，args 必须符合工具参数定义。
- 坐标单位是米，Y 轴向上。
- 先看历史里上一步的结果再决定下一步；失败可以换参数或换工具。
- 不要重复已经成功的步骤。"""


class OpenAICompatLLM:
    """OpenAI 兼容的 Chat Completions（/chat/completions）。

    配置优先级：显式参数 > 环境变量 > harness.local.json。
    环境变量：
        HARNESS_LLM_BASE_URL  例如 https://api.deepseek.com/v1
        HARNESS_LLM_API_KEY
        HARNESS_LLM_MODEL
        HARNESS_LLM_TIMEOUT
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("HARNESS_LLM_BASE_URL", "")).rstrip("/")
        self.api_key = api_key or os.environ.get("HARNESS_LLM_API_KEY", "")
        self.model = model or os.environ.get("HARNESS_LLM_MODEL", "")
        try:
            self.timeout = float(timeout or os.environ.get("HARNESS_LLM_TIMEOUT") or 120)
        except (TypeError, ValueError):
            self.timeout = 120.0
        if not (self.base_url and self.model):
            raise RuntimeError(
                "真实模型还没配置：请在面板的「设置 → 模型」里填写 Base URL、模型名和 API Key，"
                "或设置 HARNESS_LLM_BASE_URL / HARNESS_LLM_API_KEY / HARNESS_LLM_MODEL。"
            )

    @classmethod
    def from_config(cls, path: str | None = None) -> "OpenAICompatLLM":
        conf = load_llm_config(path)
        return cls(
            base_url=str(conf.get("base_url") or ""),
            api_key=str(conf.get("api_key") or ""),
            model=str(conf.get("model") or ""),
            timeout=conf.get("timeout"),
        )

    def ping(self) -> str:
        """发一条最小请求，确认地址、Key、模型名可用。"""
        content, _ = self._request(
            [{"role": "user", "content": "只回复 OK"}],
            max_tokens=8,
        )
        return content.strip() or "（模型返回空内容）"

    def plan(self, *, goal: str, tools: list[ToolSpec], skills: list[dict[str, str]], scene: str) -> Plan:
        tool_doc = "\n".join(f"- {t.name}: {t.summary} 参数={json.dumps(t.schema, ensure_ascii=False)}" for t in tools)
        skill_doc = "\n".join(f"- {s['name']}: {s['description']}" for s in skills) or "（无）"
        user = (
            f"可用工具：\n{tool_doc}\n\n可用 Skills：\n{skill_doc}\n\n"
            f"当前场景：\n{scene or '（空场景）'}\n\n用户目标：{goal}"
        )
        data = self._chat(_PLAN_PROMPT, user)
        try:
            return _parse_plan(data, goal)
        except Exception as exc:
            data = self._chat(
                _PLAN_PROMPT,
                user + f"\n\n上一次计划无效：{exc}\n请修正后只输出合法 JSON。",
            )
            return _parse_plan(data, goal)

    def replan(self, *, plan: Plan, remaining: list[Step], feedback: str, scene: str) -> Plan:
        user = (
            f"原计划：{json.dumps(plan.to_dict(), ensure_ascii=False)}\n"
            f"还没执行的步骤：{json.dumps([s.to_dict() for s in remaining], ensure_ascii=False)}\n"
            f"用户中途插话：{feedback}\n当前场景：{scene}\n"
            "只输出剩下的步骤，格式同计划。"
        )
        data = self._chat(_PLAN_PROMPT, user)
        try:
            return _parse_plan(data, plan.goal)
        except Exception as exc:
            data = self._chat(
                _PLAN_PROMPT,
                user + f"\n\n上一次计划无效：{exc}\n请修正后只输出合法 JSON。",
            )
            return _parse_plan(data, plan.goal)

    def repair(self, *, plan: Plan, step: Step, error: str, scene: str) -> Plan:
        user = (
            f"原计划：{json.dumps(plan.to_dict(), ensure_ascii=False)}\n"
            f"失败的步骤：{json.dumps(step.to_dict(), ensure_ascii=False)}\n错误：{error}\n"
            f"当前场景：{scene}\n给出修正后的剩余步骤；无法修正就返回空 steps。"
        )
        data = self._chat(_PLAN_PROMPT, user)
        try:
            return _parse_plan(data, plan.goal)
        except Exception as exc:
            data = self._chat(
                _PLAN_PROMPT,
                user + f"\n\n上一次计划无效：{exc}\n请修正后只输出合法 JSON。",
            )
            return _parse_plan(data, plan.goal)

    def next_action(
        self,
        *,
        goal: str,
        plan: Plan,
        history: list[Observation],
        feedback: list[str],
        scene: str,
        tools: list[ToolSpec],
    ) -> Step | None:
        tool_doc = "\n".join(
            f"- {t.name}: {t.summary} 参数={json.dumps(t.schema, ensure_ascii=False)}" for t in tools
        )
        user = (
            f"可用工具：\n{tool_doc}\n\n"
            f"已批准的计划：{json.dumps(plan.to_dict(), ensure_ascii=False)}\n"
            f"已执行：{json.dumps([o.to_dict() for o in history], ensure_ascii=False)}\n"
            f"用户插话：{chr(10).join(feedback) or '（无）'}\n"
            f"当前场景：\n{scene or '（空场景）'}\n\n用户目标：{goal}"
        )
        data = self._chat(_REACT_PROMPT, user)
        if data.get("done") or not data.get("tool"):
            return None
        try:
            return Step.from_dict(data)
        except Exception as exc:
            data = self._chat(
                _REACT_PROMPT,
                user + f"\n\n上一次动作无效：{exc}\n请修正后只输出一个合法 JSON 动作。",
            )
            if data.get("done") or not data.get("tool"):
                return None
            return Step.from_dict(data)

    def _chat(self, system: str, user: str) -> dict[str, Any]:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        last_content = ""
        last_error: Exception | None = None
        for _ in range(2):
            last_content, _ = self._request(messages)
            try:
                return json.loads(_strip_fence(last_content))
            except json.JSONDecodeError as exc:
                last_error = exc
                messages.append({"role": "assistant", "content": last_content})
                messages.append(
                    {
                        "role": "user",
                        "content": "上一次输出不是合法 JSON。请只输出一个 JSON 对象，不要 Markdown 代码块、不要解释。",
                    }
                )
        raise RuntimeError(
            f"模型没有返回合法 JSON: {last_error}; 原始输出: {last_content[:300]}"
        )

    def _request(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None = None,
        temperature: float = 0,
    ) -> tuple[str, str]:
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": temperature,
            "messages": messages,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:500]
            raise RuntimeError(f"模型接口返回 {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"连不上模型接口 {self.base_url}: {exc}") from exc
        try:
            message = body["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"模型接口返回格式不完整: {str(body)[:300]}") from exc
        return (
            str(message.get("content") or ""),
            str(message.get("reasoning_content") or ""),
        )


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n", "", text)
        text = re.sub(r"\n```$", "", text)
    return text.strip()


def _parse_plan(data: dict[str, Any], goal: str) -> Plan:
    steps = [Step.from_dict(item) for item in data.get("steps") or []]
    return Plan(goal=goal, steps=steps, rationale=str(data.get("rationale") or ""))
