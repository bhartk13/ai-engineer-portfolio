"""Terminal chat: python -m app.cli [customer_id]. Same agent, no web server."""
from __future__ import annotations

import asyncio
import sys

from .agent import Agent
from .config import load_settings
from .db import init_db
from .llm import AnthropicLLM, DemoLLM
from .store import SessionStore
from .tools import build_registry


async def show(events) -> list[dict]:
    pending: list[dict] = []
    async for e in events:
        if e["type"] == "text_delta":
            print(e["text"], end="", flush=True)
        elif e["type"] == "tool_call":
            print(f"\n  [tool] {e['name']} {e['input']}")
        elif e["type"] == "tool_result":
            print(f"  [{'error' if e['is_error'] else 'ok'} {e['duration_ms']} ms] {e['output'][:160]}")
        elif e["type"] == "approval_required":
            pending = e["calls"]
        elif e["type"] == "error":
            print(f"\n  [stopped] {e['message']}")
        elif e["type"] == "done":
            print()
    return pending


async def main() -> None:
    settings = load_settings()
    init_db(settings.db_path)
    llm = DemoLLM() if settings.demo_mode else AnthropicLLM(settings.api_key, settings.request_timeout_s)
    store = SessionStore(settings.db_path)
    agent = Agent(llm, build_registry(), store, settings)
    session = store.create(sys.argv[1] if len(sys.argv) > 1 else "C-1001")
    print(f"Signed in as {session.customer_name}. "
          f"{'DEMO MODE (scripted, no API key). ' if settings.demo_mode else ''}Ctrl-D to quit.")
    while True:
        try:
            text = input("\nyou> ").strip()
        except EOFError:
            break
        if not text:
            continue
        pending = await show(agent.send(session.id, text))
        while pending:
            decisions = {}
            for call in pending:
                answer = input(f"\n  SUPERVISOR: {call['reason']} Approve? [y/N] ")
                decisions[call["id"]] = answer.strip().lower() == "y"
            pending = await show(agent.resolve(session.id, decisions))
    usage = store.get(session.id).usage
    print(f"\n{usage['model_calls']} model calls, {usage['tool_calls']} tool calls, ${usage['cost_usd']:.4f}")


if __name__ == "__main__":
    asyncio.run(main())
