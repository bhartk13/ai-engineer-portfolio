"""Test fixtures. No test touches the network: the model is a scripted fake."""
from __future__ import annotations

import copy

import pytest

from app.agent import Agent
from app.config import Settings
from app.db import init_db
from app.llm import TransientLLMError
from app.store import SessionStore
from app.tools import build_registry

USAGE = {"input_tokens": 1000, "output_tokens": 100,
         "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def tool_use(id: str, name: str, **input) -> dict:
    return {"type": "tool_use", "id": id, "name": name, "input": input}


def reply(*blocks: dict, stop: str | None = None) -> dict:
    stop = stop or ("tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn")
    return {"id": "msg", "model": "claude-sonnet-5-5", "stop_reason": stop,
            "content": list(blocks), "usage": dict(USAGE)}


class ScriptedLLM:
    """Plays back canned assistant messages and records every request it receives."""

    def __init__(self, *script):
        self.script = list(script)
        self.requests: list[dict] = []

    async def stream(self, **request):
        self.requests.append(copy.deepcopy(request))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        for block in step["content"]:
            if block["type"] == "text":
                yield "text", block["text"]
        yield "message", step


@pytest.fixture
def settings(tmp_path) -> Settings:
    path = str(tmp_path / "test.db")
    init_db(path)
    return Settings(api_key=None, db_path=path, retry_base_delay_s=0.0)


@pytest.fixture
def make_agent(settings):
    def _make(*script, **overrides):
        from dataclasses import replace
        cfg = replace(settings, **overrides)
        llm = ScriptedLLM(*script)
        store = SessionStore(cfg.db_path)

        async def no_sleep(_):
            return None

        agent = Agent(llm, build_registry(), store, cfg, sleep=no_sleep)
        session = store.create("C-1001")
        return agent, llm, store, session.id
    return _make


async def collect(aiter) -> list[dict]:
    return [event async for event in aiter]


def of_type(events: list[dict], kind: str) -> list[dict]:
    return [e for e in events if e["type"] == kind]


__all__ = ["ScriptedLLM", "TransientLLMError", "collect", "of_type", "reply", "text", "tool_use"]
