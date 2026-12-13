---
title: "Backends"
weight: 30
# The Sim-Ops-Ng page (and the per-topic pages folded into it) and Core's backend guide became sections of this one; keep their URLs working.
aliases: ["/sim-ops-ng/", "/core/backends/", "/sim-ops-ng/telemetry/", "/sim-ops-ng/tools/", "/sim-ops-ng/commanding/", "/sim-ops-ng/history/", "/sim-ops-ng/procedures/"]
---

# Backends

A backend holds everything specific to one system: the agent's instructions, its tools, the live
connection behind them, and the chat UI's branding. This page covers the one that ships with ATLAS,
then how to [write your own](#2-writing-a-backend).

---

## 1. Sim-Ops-Ng

The default backend, in [`atlas/backends/sim_ops_ng/`](../atlas/backends/sim_ops_ng/). It makes
ATLAS an operator assistant for the [sim-ops-ng](https://github.com/nunorc/sim-ops-ng) mission control
simulator, talking to its API like the MCS does: a telemetry WebSocket (`/api/ws`), direct
telecommands (`/api/tc-stack/send`) and the packet store (`/api/obj-store`). See the simulator's
[documentation](https://nunorc.github.io/sim-ops-ng/) for its side.

### Sim-Ops-Ng settings

| Variable | Default | Description |
|---|---|---|
| `ATLAS_BACKEND_SIM_API_URL` | `http://127.0.0.1:9111` (Compose: `http://host.docker.internal:8080`) | sim-ops-ng API base URL, **without `/api`**. |
| `ATLAS_BACKEND_SIM_WS_URL` | derived from the API URL | Override the telemetry WebSocket URL. |
| `ATLAS_BACKEND_USER_PASSWORD` | `user123` | The simulator's user password. Can be reset from the UI if rejected (until restart). |

From the host use `http://localhost:8080` (sim-ops-ng Docker stack) or `http://127.0.0.1:9111`
(its API run directly); from ATLAS's container, replace `localhost` or `127.0.0.1` with
`host.docker.internal`.

### Sim-Ops-Ng tools

The docstrings in [`tools.py`](../atlas/backends/sim_ops_ng/tools.py) are the reference; the
system prompt in [`prompt.py`](../atlas/backends/sim_ops_ng/prompt.py) says when to use each.

| Tool | Does |
|---|---|
| `get_telemetry` | Latest state, optionally one section (`aocs`, `eps`, `ground_station`, `tc_history`, ...). |
| `get_ground_station_status` | Ground-station state and whether the uplink is ready. |
| `send_telecommand` | Execute one command directly. |
| `get_packet_history` | Stored TM/TC packets in a window. |
| `get_passes` | Contact windows found in stored telemetry. |
| `plot_telemetry_trend` | Chart of numeric fields, optionally with command markers. |
| `get_procedure` | List the procedures in [`procedures.py`](../atlas/backends/sim_ops_ng/procedures.py), or get one's steps. |
| `add_event_trigger`, `list_event_triggers`, `remove_event_trigger` | [Triggers](#sim-ops-ng-triggers); an action is a telecommand. |

### Sim-Ops-Ng triggers

Sim-Ops-Ng's choices for the [generic triggers](core.md#2-event-triggers):

- **Evaluated** on every telemetry broadcast.
- **Field lookup:** the spacecraft, then the ground station, then the top level.
- **Clock:** simulation time, `ts`.
- **Action:** a telecommand, sent **automatically, without confirmation** and without the prompt's
  checks.

The action is `TC_ACTION` in [`sim_ops_ng/triggers.py`](../atlas/backends/sim_ops_ng/triggers.py);
firing is `_check_triggers` in [`client.py`](../atlas/backends/sim_ops_ng/client.py).

### Sim-Ops-Ng reflection rules

The [reflection](core.md#3-reflection) rules in
[`middleware.py`](../atlas/backends/sim_ops_ng/middleware.py), tested in
[`test_middleware.py`](../atlas/backends/sim_ops_ng/tests/test_middleware.py), catch fabricated
telecommand acknowledgements, requests wrongly declined as "already in that state", and unverified
claims about past events.

### Sim-Ops-Ng things to know

- **The TC stack is bypassed.** The simulator's stack is one shared queue, so `send_tc` uses
  `POST /api/tc-stack/send`, which runs exactly the given command. Never go back to push + execute.
- **`send_tc` never raises.** Failures come back as `error`: `Not sent: …` (nothing ran) or
  `Outcome unknown: …` (it may have run; check `tc_history`, don't re-send).
- **Simulation time only.** Every timestamp the agent uses comes from the simulator's clock. The
  exception is `tc_history[].ts`, which is wall-clock.
- **Uplink and catalogue checks are prompt rules**, not code: neither `send_tc` nor trigger actions
  check them; the simulator's ack or error shows what happened.
- **Procedures are run by the LLM**, step by step, following the system prompt. There is no engine.
- **Own routes** ([`routes.py`](../atlas/backends/sim_ops_ng/routes.py)): `GET /api/telemetry`,
  `GET /api/triggers`, `POST /telemetry-password`, all password-protected.

---

## 2. Writing a backend

The core talks to a backend only through the `Backend` and `BackendClient` protocols in
[`atlas/backends/base.py`](../atlas/backends/base.py). [`sim_ops_ng/`](../atlas/backends/sim_ops_ng/)
is the complete reference.

### The minimum

Subclass `BaseBackend` and provide a name, a prompt, a `UiConfig`, a client and tools:

```python
class MyBackend(BaseBackend):
    name = "my-system"                      # the ATLAS_BACKEND value
    system_prompt = "You are ..."
    ui = UiConfig(subtitle="My System")     # display text only: /ui-config needs no password

    def create_client(self): return MyClient()
    def build_tools(self, client): return build_tools(client)   # LangChain StructuredTools

BACKEND = MyBackend()                       # exposed by the package's __init__.py
```

`BaseBackend` defaults `build_middleware()` to `[]`, `build_router(client, verify_password)` to an
empty `APIRouter()` and `web_dir` to `None`. It is optional: any object with all the protocol members
works, and the registry checks them at startup.

**The client** owns the live connection:

| Member | Does |
|---|---|
| `run()` | Long-running async task, started at startup and cancelled at shutdown. |
| `stop()` | Signal `run()` to finish. |
| `health()` | Fields for `/health`. **Must include `connected: bool`** (the UI's status dot); may include `status_text`. |

Tips: the LLM reads each tool's docstring, so say what it returns; return what actually happened,
not what was asked for; and since tool results aren't kept between turns, tell the prompt to read
before answering.

Put tests in `atlas/backends/<name>/tests/`.

### Registering it

In-tree, add it to `_BACKENDS` in [`registry.py`](../atlas/backends/registry.py):

```python
_BACKENDS = {
    "sim-ops-ng": "atlas.backends.sim_ops_ng",
    "my-system": "atlas.backends.my_system",
}
```

Or ship it as a separate package with an entry point in the `atlas.backends` group, and install it
in the same environment:

```toml
[project.entry-points."atlas.backends"]
greenhouse = "atlas_greenhouse"                 # a module defining BACKEND
# or: greenhouse = "atlas_greenhouse.backend:BACKEND"
```

A name registered twice, an entry point that fails to import, or a module without `BACKEND` stops
startup. [`test_registry.py`](../atlas/tests/test_registry.py) has a complete minimal example. The
Docker image only installs ATLAS's own dependencies.

### Optional pieces

| Piece | How |
|---|---|
| **Event triggers** | See [adding triggers to a backend](core.md#adding-triggers-to-a-backend). |
| **Reflection rules** | `build_middleware()` returns `[build_reflection_middleware(RULES)]` ([reflection](core.md#3-reflection)). |
| **Own routes** | `build_router` returns an `APIRouter`; use the `verify_password` it gets for protected routes. |
| **UI assets** | A `web_dir` served at `/assets/{name}`: a `ui.background` image or `ui.extensions` scripts ([chat UI](interfaces.md#2-chat-ui)). An `index.html` there replaces the shared page. |
| **Own settings** | A config class read from the environment in `create_client()`; `atlas/config.py` stays generic. |
| **Charts** | Render with matplotlib, store the PNG with [`atlas.plots.store`](../atlas/plots.py), return `![title](plots/<id>.png)`. |

The protocol was designed around one real backend, so expect changes when a second is connected.
