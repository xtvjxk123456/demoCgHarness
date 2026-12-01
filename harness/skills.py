"""Skills：写给 Agent 的操作手册。

采用渐进式加载：系统提示里只放 name + description，Agent 需要时用 use_skill 取全文。
这样一个 200 行的检查清单不会在每次对话里都占上下文。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str
    path: str = ""


def _parse_front_matter(text: str) -> tuple[dict[str, str], str]:
    """极简 front matter 解析，只支持 name/description 两个键。"""
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    meta: dict[str, str] = {}
    for line in parts[1].splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip().strip('"').strip("'")
    return meta, parts[2].lstrip("\n")


class SkillSet:
    def __init__(self, skills: list[Skill] | None = None) -> None:
        self._skills = {s.name: s for s in skills or []}
        self._disabled: set[str] = set()

    def __len__(self) -> int:
        return len(self._skills)

    def names(self) -> list[str]:
        return list(self._skills)

    def disable(self, name: str) -> None:
        self._disabled.add(name)

    def enable(self, name: str) -> None:
        self._disabled.discard(name)

    def active(self) -> list[Skill]:
        return [s for s in self._skills.values() if s.name not in self._disabled]

    def catalog(self) -> list[dict[str, str]]:
        """给系统提示用的一行式目录。"""
        return [{"name": s.name, "description": s.description} for s in self.active()]

    def use(self, name: str) -> str:
        skill = self._skills.get(name)
        if skill is None or name in self._disabled:
            raise KeyError(f"没有可用的 skill: {name}（可用: {[s.name for s in self.active()]}）")
        return skill.body


def load_skills(root: str | Path) -> SkillSet:
    root = Path(root)
    skills: list[Skill] = []
    for skill_md in sorted(root.glob("*/SKILL.md")):
        meta, body = _parse_front_matter(skill_md.read_text(encoding="utf-8"))
        name = meta.get("name") or skill_md.parent.name
        skills.append(
            Skill(
                name=name,
                description=meta.get("description", ""),
                body=body.strip(),
                path=str(skill_md),
            )
        )
    return SkillSet(skills)
