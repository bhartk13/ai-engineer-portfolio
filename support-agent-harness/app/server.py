"""HTTP API. Turns stream to the browser as server-sent events."""
from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from pathlib import Path
from typing import AsyncIterator, Callable

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from .agent import Agent
from .config import Settings, load_settings
from .db import connect, init_db
from .llm import LLM, AnthropicLLM, DemoLLM
from .store import SessionStore
from .tools import build_registry

log = logging.getLogger("server")
STATIC = Path(__file__).parent / "static"


class NewSession(BaseModel):
    customer_id: str


class NewMessage(BaseModel):
    text: str = Field(min_length=1)


class Decisions(BaseModel):
    decisions: dict[str, bool]  # tool_use id -> approved?


def create_app(settings: Settings | None = None, llm: LLM | None = None) -> FastAPI:
    settings = settings or load_settings()
    init_db(settings.db_path)
    if llm is None:
        llm = DemoLLM() if settings.demo_mode else AnthropicLLM(settings.api_key, settings.request_timeout_s)
    store = SessionStore(settings.db_path)
    agent = Agent(llm, build_registry(), store, settings)

    app = FastAPI(title="Support agent")
    locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)  # single-process only; see README
    tasks: set[asyncio.Task] = set()

    def require_session(session_id: str):
        session = store.get(session_id)
        if session is None:
            raise HTTPException(404, "Conversation not found.")
        return session

    async def run_turn(session_id: str, events: Callable[[], AsyncIterator[dict]]) -> StreamingResponse:
        lock = locks[session_id]
        if lock.locked():
            raise HTTPException(409, "A turn is already running for this conversation.")
        await lock.acquire()
        queue: asyncio.Queue[dict | None] = asyncio.Queue()

        # The turn runs in its own task. If the browser disconnects mid-turn, tools that
        # already started still finish and the conversation state stays consistent.
        async def worker() -> None:
            try:
                async for event in events():
                    await queue.put(event)
            except Exception:
                log.exception("turn crashed")
                await queue.put({"type": "error", "message": "Something went wrong. Please try again."})
            finally:
                lock.release()
                await queue.put(None)

        task = asyncio.create_task(worker())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

        async def sse() -> AsyncIterator[str]:
            while (event := await queue.get()) is not None:
                yield f"data: {json.dumps(event)}\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/api/config")
    def config() -> dict:
        with connect(settings.db_path) as conn:
            customers = [dict(r) for r in conn.execute("SELECT id, name FROM customers ORDER BY id")]
        return {"model": settings.model, "demo_mode": settings.demo_mode, "customers": customers,
                "approval_threshold_cents": settings.refund_approval_threshold_cents,
                "budget_usd": settings.max_session_cost_usd}

    @app.post("/api/sessions")
    def new_session(body: NewSession) -> dict:
        # Demo sign-in: the caller picks a customer. In production this id comes from your
        # auth layer, never from the request body.
        try:
            session = store.create(body.customer_id)
        except KeyError:
            raise HTTPException(404, "Unknown customer.")
        return {"session_id": session.id, "customer_name": session.customer_name}

    @app.get("/api/sessions/{session_id}")
    def get_session(session_id: str) -> dict:
        s = require_session(session_id)
        return {"session_id": s.id, "customer_id": s.customer_id, "usage": s.usage,
                "pending": s.pending["calls"] if s.pending else [], "messages": s.messages}

    @app.post("/api/sessions/{session_id}/messages")
    async def post_message(session_id: str, body: NewMessage) -> StreamingResponse:
        require_session(session_id)
        if len(body.text) > settings.max_user_message_chars:
            raise HTTPException(413, "Message too long.")
        return await run_turn(session_id, lambda: agent.send(session_id, body.text))

    @app.post("/api/sessions/{session_id}/approvals")
    async def post_approvals(session_id: str, body: Decisions) -> StreamingResponse:
        # In production this endpoint sits behind staff auth, separate from the customer's.
        if not require_session(session_id).pending:
            raise HTTPException(409, "Nothing is waiting for approval.")
        return await run_turn(session_id, lambda: agent.resolve(session_id, body.decisions))

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app


def _configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")


def main() -> None:
    import uvicorn

    _configure_logging()
    uvicorn.run(create_app(), host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
