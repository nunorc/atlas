---
title: "Core"
weight: 20
# The old Core subpages (and earlier pages folded into them) were merged into this one; keep their URLs working.
# /core/backends/ now lives on the Backends page.
aliases: ["/core/architecture/", "/core/agent/", "/core/triggers/", "/core/reflection/", "/sim-ops-ng/triggers/", "/sim-ops-ng/reflection/"]
---

# Core

The generic part of ATLAS, which knows nothing about any backend: the server, the agent, and the
trigger and reflection mechanisms backends use. Writing a backend is on the
[Backends](backends.md#2-writing-a-backend) page.

---

## 1. Architecture

One process: a FastAPI server with an agent, one backend, and that backend's live client.

### Core and backend

```
Browser chat UI (atlas/web/index.html, branded by the backend's /ui-config)
        │  POST /chat
        ▼
FastAPI server (atlas/server.py)
        ├── Assistant (atlas/agent.py)   generic LangChain tool-calling agent,
        │                                driven by the backend's prompt, tools and middleware
        └── Backend (atlas/backends/registry.py, chosen by ATLAS_BACKEND)
                └── its client           the live connection, e.g. SimOpsNgClient

Generic helpers backends use: atlas/triggers.py, atlas/reflection.py, atlas/plots.py
```

**The generic core never imports a concrete backend**, and backends don't import each other.
[`agent.py`](../atlas/agent.py) and [`server.py`](../atlas/server.py) only know the protocols in
[`backends/base.py`](../atlas/backends/base.py); if the core needs something new from a backend, add
it to the protocol ([writing a backend](backends.md#2-writing-a-backend)). [`test_boundary.py`](../atlas/tests/test_boundary.py) checks both rules.

### Startup and a chat turn

At startup the server's `lifespan` loads `Config.from_env()`, finds the backend with
`get_backend(config.backend)` (an unknown name, a duplicate name or a missing protocol member raises
`ValueError`, with no fallback), builds the client, builds the `Assistant` (a bad LLM setting stops
startup here), mounts the backend's router and starts `client.run()` as a background task.

A chat turn: `POST /chat` checks the password, the agent loops between the LLM and the tools until
the LLM answers without a tool call, the backend's middleware may send that answer back for one more
pass ([reflection](#3-reflection)), and the reply is returned as `{"reply": ...}`.

The agent is LangChain's `create_agent` with the backend's `system_prompt`, `build_tools(client)` and
`build_middleware()`, preceded by the core's `tool_errors_as_results`: an exception inside a tool is
returned to the LLM as an error result, so the turn carries on.

### What is in memory

There is no database and nothing is written to disk. **All of this is lost on restart:**

| State | Bound |
|---|---|
| Conversation history, per `session_id` | 20 messages per session, 100 sessions (LRU) |
| Triggers and fired events | No limit on triggers, 50 events |
| Rendered charts | 50 images (LRU) |
| Failed password checks | 60 s window per address |
| The backend's live state | Up to the backend |

**History keeps only the operator's messages and the final replies**, not tool calls or results, so
in a later turn the LLM can't see what it read or sent. Prompts must forbid answering from memory.
Turns in one session run one at a time; different sessions run in parallel. The web UI starts a new
session on each page load.

### The LLM

`build_llm` in [`atlas/llm.py`](../atlas/llm.py) maps `ATLAS_LLM_PROVIDER` to a `ChatOpenAI`
(temperature 0). The model must support tool calling.

| Provider | Key | Model |
|---|---|---|
| `openrouter` | `OPENROUTER_API_KEY` | defaults to `anthropic/claude-haiku-4.5` |
| `ollama` (local) | none | required, e.g. `qwen3:8b` |
| `opencode` (OpenCode Zen) | `OPENCODE_API_KEY` | required, e.g. `qwen3-coder`; chat-completions models only |

For Ollama, raise the context window (e.g. `OLLAMA_CONTEXT_LENGTH=16384 ollama serve`): the default
silently cuts the system prompt and tool schemas.

To add a provider, add it to `SUPPORTED_PROVIDERS` and give it a branch in `build_llm`.

---

## 2. Event triggers

User-defined watches on a backend's live state, such as "when onboard memory drops below 50%,
disable memory dump". `TriggerManager`, the LLM tools and `GET /api/triggers` are generic, in
[`atlas/triggers.py`](../atlas/triggers.py). Triggers are in memory and **reset on restart**.

They are evaluated whenever the backend calls `evaluate`. A backend replaces the defaults it
needs (Sim-Ops-Ng's choices are in [its section](backends.md#sim-ops-ng-triggers)):

| | Default | Changed with |
|---|---|---|
| Field lookup | Top level of the state | `resolve=` |
| Clock | Wall clock | `clock=` |
| Action | None (alert-only) | `action=`, a `TriggerAction` |

### Conditions

A trigger compares one `field` with a `threshold` using `<`, `<=`, `>`, `>=`, `==` or `!=`:
numerically if both parse as numbers, otherwise as trimmed, case-insensitive strings (`==`/`!=`
only). The field name isn't checked, so a misspelled one never fires.

Firing is **edge-triggered with hysteresis**: it fires once when the condition becomes true, then
re-arms only after it becomes false again. A condition that can't be evaluated changes nothing. A
trigger whose condition is already true when created starts disarmed (`add_event_trigger` returns a
`note` saying so).

### Events

The latest 50 fired events are kept, with the trigger's description, condition and action, the
`value` that tripped it, `ts` (backend clock) and `wall_ts`, a `status` (`info`, `sending`, `sent`
or `failed`), and the action's `ack`/`detail`. They are shown by the tools and in the
[chat UI](interfaces.md#2-chat-ui).

### Adding triggers to a backend

1. **Create a manager** on the client, overriding only what the defaults don't cover:
   `TriggerManager(resolve=..., clock=..., action=...)`, e.g.
   `TriggerManager(clock=lambda state: state["ts"])` for an alert-only backend.
2. **Evaluate it** when the state changes: `manager.evaluate(state)` returns the fired
   `(trigger, event)` pairs. For a trigger with a `payload`, run the action and update the event's
   `status`, `ack` and `detail` (see Sim-Ops-Ng's `_check_triggers` in
   [`client.py`](../atlas/backends/sim_ops_ng/client.py)).
3. **Add the tools**: `*build_trigger_tools(manager, field_help=..., examples=...)` in
   `build_tools`. `field_help` tells the LLM which fields exist; `template=` and
   `list_description=` replace the generic wording.
4. **Serve the panel**: `router.include_router(build_trigger_router(manager, verify_password))` in
   `build_router`, and add `"triggers"` to `ui.features`.

**An action** is a `TriggerAction(params, build, help)`: extra string arguments for
`add_event_trigger`; `build(**params)` returns `(payload, label)`, or `(None, None)` for alert-only,
and raises `ValueError` to refuse; `help` is shown to the LLM.

Only touch the manager from `async` tools: LangChain runs those on the event loop, and the manager
isn't thread-safe.

---

## 3. Reflection

An `after_model` hook that catches known LLM mistakes in a final draft answer and sends the model
back for one more pass. The mechanism is generic, in [`atlas/reflection.py`](../atlas/reflection.py);
a backend supplies ordered rules to `build_reflection_middleware(rules)` and returns it from
`build_middleware()`.

### Rules

A rule is a `ReflectionRule(name, applies, prompt)`. `applies` gets a `ReflectionContext` with
`answer` (the draft), `request` (the user's message), `turn` (this turn's messages) and
`called(names)` (whether any of these tools ran this turn). Rules are checked in order and the first
match injects its prompt.

```python
RULES = (
    ReflectionRule("fabricated_ack", _fabricated_ack, FABRICATED_ACK_PROMPT),
    ...
)
```

Keep predicates cheap, with no I/O, and only write rules for mistakes actually seen: each match costs
a model call.

For a working set, see [Sim-Ops-Ng's rules](backends.md#sim-ops-ng-reflection-rules).
