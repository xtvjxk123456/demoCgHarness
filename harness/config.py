"""本地模型配置。

优先级：显式参数 > 环境变量 > 本地 JSON > 空值。
地址、Key、模型名不写死；面板把配置写进项目根目录的 harness.local.json，
该文件已被 .gitignore 排除。部署时仍可用 HARNESS_LLM_* 覆盖。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = ROOT / "harness.local.json"

DEFAULTS: dict[str, Any] = {
    "base_url": "",
    "api_key": "",
    "model": "",
    "timeout": 120,
}

_ENV_KEYS = {
    "base_url": "HARNESS_LLM_BASE_URL",
    "api_key": "HARNESS_LLM_API_KEY",
    "model": "HARNESS_LLM_MODEL",
    "timeout": "HARNESS_LLM_TIMEOUT",
}


def config_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    override = os.environ.get("HARNESS_LLM_CONFIG")
    return Path(override) if override else DEFAULT_CONFIG_PATH


def _read_file(target: Path) -> dict[str, Any]:
    data = dict(DEFAULTS)
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        if isinstance(raw, dict):
            for key in DEFAULTS:
                if key in raw and raw[key] is not None:
                    data[key] = raw[key]
    return data


def load_llm_config(path: str | Path | None = None) -> dict[str, Any]:
    """读取配置，返回一份可直接传给 OpenAICompatLLM 的字典。"""
    data = _read_file(config_path(path))

    for key, env_name in _ENV_KEYS.items():
        value = os.environ.get(env_name)
        if value:
            data[key] = value

    try:
        data["timeout"] = int(data.get("timeout") or 120)
    except (TypeError, ValueError):
        data["timeout"] = 120
    return data


def save_llm_config(config: dict[str, Any], path: str | Path | None = None) -> Path:
    """只写入已知字段；api_key 为空时保留旧值，避免面板留空误删。

    只读取文件里的旧值，不把环境变量覆盖值写回磁盘。
    """
    target = config_path(path)
    merged = _read_file(target)
    for key in DEFAULTS:
        if key not in config:
            continue
        value = config[key]
        if key == "api_key" and value == "":
            continue
        merged[key] = value
    try:
        merged["timeout"] = int(merged.get("timeout") or 120)
    except (TypeError, ValueError):
        merged["timeout"] = 120
    target.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target
