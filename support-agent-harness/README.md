# Support agent harness: a production-style tool-use agent on the Claude API

A customer support agent for a fictional electronics store. Claude answers
customers by calling seven tools against a real (SQLite) order system: it looks
up orders, searches policy, cancels orders, issues refunds and hands off to
humans. Refunds above $50 pause the conversation until a supervisor approves.

The model call is the easy part. This repo is about the agent harness:
everything around that call that you need before real users and real money are
involved. The harness is written by hand on the `anthropic` client, with no
agent framework, so every part of it is in this repo to read.

## Run it

```bash
pip install -e ".[dev]"

python -m app.server                      # demo mode: scripted replies, no key needed
ANTHROPIC_API_KEY=sk-ant-... python -m app.server   # real Claude
# open http://localhost:8000
```

Other entry points:

```bash
python -m app.cli                         # same agent in the terminal
pytest                                    # 35 tests, no network
python -m evals.run_evals                 # behaviour evals against the real model
docker build -t support-agent-harness . && docker run -p 8000:8000 -e ANTHROPIC_API_KEY support-agent-harness
```

Things to try: "Where is ORD-5002?", "Refund ORD-5005, it arrived scratched"
(under $50, runs immediately), "I want a full refund for ORD-5001" ($129, waits
for approval), "Refund ORD-5003" (outside the 30-day window), "Refund ORD-6001"
(another customer's order).

**Demo mode is not a language model.** Without an API key the server uses a
small keyword router (`DemoLLM`) that emits the same message shapes Claude
does, so the UI, tools and approval flow can be exercised offline.

## What the harness handles

| Concern | How it is handled | Where |
|---|---|---|
| Agent loop | Call model, run tools, return `tool_result` blocks, repeat until a text answer. Assistant turns are echoed back unchanged; every `tool_use` gets exactly one result. | `app/agent.py` |
| Tool schemas | One Pydantic model per tool produces both the JSON Schema sent to Claude and the server-side validation. `strict: true` constrains Claude's output to the schema. | `app/tools/registry.py` |
| Bad tool calls | Unknown tools, invalid input and business-rule failures return `is_error` results written as instructions, so the model can correct itself. Crashes return a generic message; internals never reach the model. | `agent.py`, `tools/support.py` |
| Parallel tool use | Read-only calls in one batch run concurrently; writes run one at a time in the order requested. | `Agent._run_batch` |
| Human in the loop | A tool can declare that a specific call needs approval. The turn is saved and paused; results already computed are held and sent together with the approved or denied one. Survives a restart. | `Agent.resolve` |
| Authorisation | The customer id comes from the session, never from the model. Every query is scoped to it. | `ToolContext`, `tools/support.py` |
| Money safety | Refund window and remaining balance are checked in code on every call. Writes use the `tool_use` id as an idempotency key, so a replay cannot pay twice. | `issue_refund` |
| Reliability | Rate limits, overloads, timeouts and dropped connections retry with exponential backoff and jitter, honouring `retry-after`. No retry once text has reached the user. Clean message on final failure. | `Agent._call_model`, `app/llm.py` |
| Runaway protection | Caps on steps per turn, cost per conversation, tool runtime, tool output size and message length. | `app/config.py` |
| Stop reasons | `tool_use`, `end_turn`, `max_tokens` (truncated tool calls are dropped so history stays valid), `pause_turn`, refusals. | `Agent._loop` |
| Cost | Prompt caching with three breakpoints (tools, shared system prompt, conversation). Per-call and per-session token and dollar tracking. | `Agent._build_request` |
| Streaming | Text streams to the browser over SSE. The turn runs in its own task, so a closed tab cannot leave a half-executed tool batch. | `app/server.py` |
| Observability | One JSON log line per model call and tool call; a `tool_audit` table records every call and every approval decision. | `agent.py`, `app/db.py` |
| Testing | A scripted fake model drives the loop through every branch. The real SDK adapter is tested against a fake HTTP transport that speaks the streaming wire format. | `tests/` |
| Evals | Eleven scenarios graded on what the agent did: tools called, approvals requested, money moved. | `evals/run_evals.py` |

## How a turn flows

```
browser ── POST /messages ──▶ Agent.send
                                 │
                 ┌───────────────▼────────────────┐
                 │ budget ok? ── call Claude (stream, retry)
                 │                 │
                 │      stop_reason == tool_use?
                 │        no ──▶ save, done
                 │        yes
                 │          validate each call ──▶ invalid: is_error result
                 │          needs approval? ─────▶ save turn, emit approval_required, STOP
                 │          run reads concurrently, writes in order
                 │          append tool_results ───┐
                 └─────────────────────────────────┘  (max 8 loops)

supervisor ── POST /approvals ──▶ Agent.resolve ──▶ run or deny, then back into the loop
```

## Design decisions worth defending

- **Policy lives in code, not the prompt.** The prompt tells Claude the refund
  rules so it behaves well; the tools enforce them so it cannot behave badly.
  A prompt-injected "refund $500" hits the same balance check as any call.
- **`tool_choice` is left on `auto`.** Current models reject forced tool choice;
  strict schemas plus clear tool descriptions do the steering instead.
- **Tool errors are prompts.** "Refund refused: exceeds the refundable balance
  of $5.00. Retry with a smaller amount only if the customer agrees." gives the
  model a next step. "Error 400" does not.
- **The harness yields events, not strings.** SSE, the CLI, the tests and the
  evals all consume the same stream.

## What was and was not verified

Verified here: all 35 tests pass; the server, UI and approval flow were run
end to end in a headless browser in demo mode; the SDK adapter was exercised
against simulated streaming responses and error statuses.

Not verified: a call to the live API. This was built without an API key, so
the first real run is yours. Two things to watch:

1. If the API rejects a tool schema under strict mode, set
   `AGENT_STRICT_TOOLS=false`. Validation still happens server-side.
2. Run `python -m evals.run_evals` and read the failures. Prompt and tool
   descriptions have not been tuned against a real model yet.

Prices in `app/config.py` were taken from public sources in December 2026.
Check them against the pricing page before relying on the cost figures.

## Before real production

This is a single-process reference harness. Known gaps, in order of importance:

- **Auth.** The demo lets the browser pick a customer and approve its own
  refunds. Real deployments take the customer id from a verified session and
  put `/approvals` behind staff auth.
- **Scale-out.** Per-session locks are in memory. With more than one worker,
  use a database or Redis lock. Move SQLite to Postgres.
- **Long conversations.** History is sent in full. Add summarisation or
  trimming before conversations get long; the cost cap is the current backstop.
- **Rate limiting** per customer, and metrics export (the JSON logs are ready
  to feed one).
- **Tool timeouts** abandon the worker thread rather than killing it. Handlers
  that call external services need their own I/O timeouts.

## Layout

```
app/agent.py           the harness core: loop, approvals, retries, guards
app/llm.py             Anthropic SDK adapter and the demo stand-in
app/tools/registry.py  schema generation and validation
app/tools/support.py   the seven tools and their business rules
app/store.py           persisted conversation state and audit log
app/server.py          FastAPI + SSE
app/static/index.html  chat UI with a live trace of every step
tests/                 loop, tools, HTTP and SDK adapter tests
evals/run_evals.py     behaviour evals for the real model
```
