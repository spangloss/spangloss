"""The LLM-as-judge model list: eval/llm-judge.models.toml.

Claude models are listed by id (their settings are in anthropic_judge.CLAUDE_MODELS);
the others as OpenAI-compatible entries. The file holds no keys, only the .env
variable names. Models run in file order, so cheap ones come first and the budget
cap cuts the expensive ones.

Owner decision, 2026-11-20: real-session calls go to Anthropic, Jev and the local
open-weights model only, so a hosted OpenAI-compatible entry may not set
real_sessions.
"""

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from spangloss.backends.anthropic_judge import CLAUDE_MODELS
from spangloss.backends.judge import DEFAULT_BUDGET_USD, Prices
from spangloss.backends.openai_compat import OpenAICompatConfig

MODELS_FILE = Path("eval/llm-judge.models.toml")
ENTRY_KEYS = {
    "name", "base_url", "model", "note", "key_variable", "prices", "real_sessions",
    "json_mode", "extra_body", "token_param",
}  # fmt: skip


@dataclass(frozen=True, slots=True)
class JudgeModels:
    budget_usd: float
    claude: tuple[str, ...]
    openai_compatible: tuple[OpenAICompatConfig, ...]


def load_models(path: Path = MODELS_FILE) -> JudgeModels:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    claude = tuple(_claude(e, path) for e in raw.get("claude", []))
    others = tuple(_entry(e, path) for e in raw.get("openai_compatible", []))
    names = [c.name for c in others]
    if len(names) != len(set(names)):
        raise ValueError(f"{path}: openai_compatible names must be unique")
    budget = float(raw.get("budget_usd", DEFAULT_BUDGET_USD))
    if budget <= 0:
        raise ValueError(f"{path}: budget_usd must be positive")
    return JudgeModels(budget, claude, others)


def _claude(entry: dict[str, Any], path: Path) -> str:
    model = entry.get("model")
    if model not in CLAUDE_MODELS:
        raise ValueError(f"{path}: no settings for Claude model {model!r}")
    return model


def _entry(entry: dict[str, Any], path: Path) -> OpenAICompatConfig:
    if unknown := set(entry) - ENTRY_KEYS:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    for key in ("name", "base_url", "model", "note"):
        if not isinstance(entry.get(key), str) or not entry[key]:
            raise ValueError(f"{path}: an openai_compatible entry needs {key}")
    prices = entry.get("prices")
    config = OpenAICompatConfig(
        name=entry["name"],
        base_url=entry["base_url"],
        model=entry["model"],
        note=entry["note"],
        key_variable=entry.get("key_variable"),
        prices=Prices(float(prices["input"]), float(prices["output"]))
        if prices
        else None,
        real_sessions=bool(entry.get("real_sessions", False)),
        json_mode=entry.get("json_mode", "json_schema"),
        extra_body=dict(entry.get("extra_body", {})),
        token_param=entry.get("token_param", "max_tokens"),
    )
    if config.token_param not in ("max_tokens", "max_completion_tokens"):
        raise ValueError(f"{path}: unknown token_param {config.token_param!r}")
    if not config.local and config.prices is None:
        raise ValueError(f"{path}: {config.name} is hosted, so it needs prices")
    if not config.local and config.real_sessions:
        raise ValueError(
            f"{path}: {config.name} is hosted; real sessions go only to Anthropic,"
            " Jev and the local open-weights model"
        )
    return config
