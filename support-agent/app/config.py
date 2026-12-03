"""Runtime settings. Everything tunable comes from the environment."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# USD per million tokens: (input, output, 5-minute cache write, cache read).
# Prices change. Check https://platform.claude.com/docs/en/about-claude/pricing
# before trusting the cost numbers this app reports.
PRICING: dict[str, tuple[float, float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 5.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
}


@dataclass(frozen=True)
class Settings:
    api_key: str | None = None
    model: str = "claude-sonnet-5-5"
    max_tokens: int = 2048
    db_path: str = "support.db"

    # Agent loop guards
    max_iterations: int = 8            # model calls per user turn
    max_session_cost_usd: float = 0.50  # hard budget per conversation
    tool_result_max_chars: int = 6000
    max_user_message_chars: int = 4000

    # Model call resilience
    request_timeout_s: float = 60.0
    max_retries: int = 3
    retry_base_delay_s: float = 0.5

    # Tool behaviour
    strict_tools: bool = True                # constrained decoding for tool inputs
    prompt_caching: bool = True
    refund_approval_threshold_cents: int = 5000
    refund_window_days: int = 30

    @property
    def demo_mode(self) -> bool:
        return not self.api_key


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    return default if raw is None else raw.strip().lower() in {"1", "true", "yes", "on"}


def _load_env_file(path: Path) -> None:
    """Read KEY=VALUE lines from a .env file. Variables already set in the environment win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def load_settings() -> Settings:
    _load_env_file(Path(__file__).resolve().parent.parent / ".env")
    d = Settings()
    return Settings(
        api_key=os.getenv("ANTHROPIC_API_KEY") or None,
        model=os.getenv("AGENT_MODEL", d.model),
        max_tokens=int(os.getenv("AGENT_MAX_TOKENS", d.max_tokens)),
        db_path=os.getenv("AGENT_DB_PATH", d.db_path),
        max_iterations=int(os.getenv("AGENT_MAX_ITERATIONS", d.max_iterations)),
        max_session_cost_usd=float(os.getenv("AGENT_MAX_SESSION_COST_USD", d.max_session_cost_usd)),
        request_timeout_s=float(os.getenv("AGENT_REQUEST_TIMEOUT_S", d.request_timeout_s)),
        max_retries=int(os.getenv("AGENT_MAX_RETRIES", d.max_retries)),
        strict_tools=_bool("AGENT_STRICT_TOOLS", d.strict_tools),
        prompt_caching=_bool("AGENT_PROMPT_CACHING", d.prompt_caching),
        refund_approval_threshold_cents=int(
            os.getenv("REFUND_APPROVAL_THRESHOLD_CENTS", d.refund_approval_threshold_cents)
        ),
    )


def cost_usd(model: str, usage: dict) -> float:
    """Cost of one model call. Unknown models cost 0 and are flagged by the caller."""
    price = PRICING.get(model)
    if price is None:
        return 0.0
    inp, out, cache_write, cache_read = price
    return (
        usage.get("input_tokens", 0) * inp
        + usage.get("output_tokens", 0) * out
        + usage.get("cache_creation_input_tokens", 0) * cache_write
        + usage.get("cache_read_input_tokens", 0) * cache_read
    ) / 1_000_000
