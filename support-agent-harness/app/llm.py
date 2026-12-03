"""Model clients behind one small interface.

`stream(**request)` yields ("text", str) chunks as they arrive, then exactly
one ("message", dict) with the complete assistant message. The agent loop only
knows this interface, which is what lets the tests run without a network.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, AsyncIterator, Protocol


class TransientLLMError(Exception):
    """Worth retrying: rate limit, overload, timeout, dropped connection."""

    def __init__(self, message: str, retry_after_s: float | None = None):
        super().__init__(message)
        self.retry_after_s = retry_after_s


class FatalLLMError(Exception):
    """Not worth retrying: bad request, bad key, permission."""


class LLM(Protocol):
    def stream(self, **request: Any) -> AsyncIterator[tuple[str, Any]]: ...


def _block_to_dict(block: Any) -> dict:
    """Plain-dict form of a content block, safe to store and to send back."""
    if block.type == "text":
        return {"type": "text", "text": block.text}
    if block.type == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    return block.model_dump(exclude_none=True)  # e.g. thinking blocks: pass through untouched


class AnthropicLLM:
    def __init__(self, api_key: str, timeout_s: float = 60.0, http_client: Any = None):
        import anthropic

        self._anthropic = anthropic
        # Retries are handled by the agent loop so they are logged and budgeted in one place.
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key, timeout=timeout_s, max_retries=0, http_client=http_client)

    async def stream(self, **request: Any) -> AsyncIterator[tuple[str, Any]]:
        a = self._anthropic
        try:
            async with self._client.messages.stream(**request) as stream:
                async for text in stream.text_stream:
                    yield "text", text
                final = await stream.get_final_message()
        except (a.RateLimitError, a.APIConnectionError, a.InternalServerError) as exc:
            retry_after = None
            response = getattr(exc, "response", None)
            if response is not None:
                try:
                    retry_after = float(response.headers.get("retry-after", ""))
                except ValueError:
                    pass
            raise TransientLLMError(f"{type(exc).__name__}: {exc}", retry_after) from exc
        except a.APIStatusError as exc:
            if exc.status_code in (408, 409) or exc.status_code >= 500:
                raise TransientLLMError(f"HTTP {exc.status_code}: {exc.message}") from exc
            raise FatalLLMError(f"HTTP {exc.status_code}: {exc.message}") from exc

        u = final.usage
        yield "message", {
            "id": final.id,
            "model": final.model,
            "stop_reason": final.stop_reason,
            "content": [_block_to_dict(b) for b in final.content],
            "usage": {
                "input_tokens": u.input_tokens or 0,
                "output_tokens": u.output_tokens or 0,
                "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
                "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
            },
        }


class DemoLLM:
    """Keyword-driven stand-in used when no ANTHROPIC_API_KEY is set.

    It is NOT a language model. It exists so the server, UI, approval flow and
    tools can be exercised end to end without a key. It emits the same message
    shapes Claude does (text, parallel tool_use, stop reasons).
    """

    async def stream(self, **request: Any) -> AsyncIterator[tuple[str, Any]]:
        messages = request["messages"]
        last = messages[-1]["content"]
        blocks = last if isinstance(last, list) else [{"type": "text", "text": last}]
        results = [b for b in blocks if b.get("type") == "tool_result"]
        text = " ".join(b.get("text", "") for b in blocks if b.get("type") == "text")

        calls: list[tuple[str, dict]] = []
        reply = ""
        if results and not text:
            reply, calls = self._after_tools(messages, results)
        else:
            low = text.lower()
            order = re.search(r"ORD-\d{4,}", text, re.I)
            oid = order.group(0).upper() if order else None
            if "refund" in low and oid:
                calls = [("get_order", {"order_id": oid}),
                         ("check_refund_eligibility", {"order_id": oid})]
            elif "cancel" in low and oid:
                calls = [("cancel_order", {"order_id": oid, "reason": "Customer asked to cancel."})]
            elif oid:
                calls = [("get_order", {"order_id": oid})]
            elif any(w in low for w in ("human", "agent", "person", "manager", "warranty")):
                calls = [("escalate_to_human",
                          {"summary": f"Customer asked for a human. Their message: {text[:300]}",
                           "priority": "normal"})]
            elif any(w in low for w in ("policy", "return", "shipping", "how long", "refund")):
                calls = [("search_knowledge_base", {"query": text[:200]})]
            elif "order" in low:
                calls = [("list_orders", {"status": "any", "limit": 5})]
            else:
                reply = ("Demo mode: I can look up an order (try \"Where is ORD-5002?\"), refund one "
                         "(\"Refund ORD-5001\"), cancel one, or search store policy.")

        content: list[dict] = []
        if reply:
            for word in re.findall(r"\S+\s*", reply):
                yield "text", word
            content.append({"type": "text", "text": reply})
        for name, args in calls:
            content.append({"type": "tool_use", "id": f"toolu_demo_{uuid.uuid4().hex[:12]}",
                            "name": name, "input": args})
        yield "message", {
            "id": f"msg_demo_{uuid.uuid4().hex[:8]}",
            "model": request["model"],
            "stop_reason": "tool_use" if calls else "end_turn",
            "content": content,
            "usage": {"input_tokens": 0, "output_tokens": 0,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        }

    @staticmethod
    def _after_tools(messages: list[dict], results: list[dict]) -> tuple[str, list]:
        names = {b["id"]: b["name"] for m in messages if m["role"] == "assistant"
                 for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_use"}
        parsed = {}
        for r in results:
            try:
                parsed[names.get(r["tool_use_id"], "?")] = json.loads(r["content"])
            except (ValueError, TypeError):
                parsed[names.get(r["tool_use_id"], "?")] = r.get("content")
        elig = parsed.get("check_refund_eligibility")
        if isinstance(elig, dict) and elig.get("eligible"):
            return "", [("issue_refund", {"order_id": elig["order_id"],
                                          "amount_cents": elig["max_refundable_cents"],
                                          "reason": "Customer requested a refund."})]
        summary = "; ".join(f"{k}: {json.dumps(v) if not isinstance(v, str) else v}"
                            for k, v in parsed.items())
        return f"Demo mode summary of tool results. {summary}", []
