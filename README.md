
![Under Development](https://img.shields.io/badge/status-under%20development-orange)

# atlas

A minimal **LangChain** tool-calling AI agent with a generic core and a **pluggable backend**,
chosen with `ATLAS_BACKEND`. The core provides the agent loop, the server and a shared web chat UI;
a backend provides the client, tools, prompt and UI branding.

ATLAS and its backends are designed specifically for spacecraft operations: the system
prompt, tools, reflection rules, triggers and procedures are built around mission control work
(telemetry, telecommands, passes, simulation time). No model training is involved, so any
supported LLM can be used.

One backend ships with it:

- **`sim-ops-ng`** (default): a spacecraft operator assistant for
  [Sim-Ops-Ng](https://github.com/nunorc/sim-ops-ng). It reads live telemetry over
  WebSocket, sends telecommands over REST, and queries packet history.

Other backends can be added in `atlas/backends/` or shipped as separate packages, registered
through the `atlas.backends` entry point group ([docs/backends.md](docs/backends.md#2-writing-a-backend)).

Documentation: **https://nunorc.github.io/atlas/** (source in [`docs/`](docs/)).

![ATLAS demo: camera on/off telecommands and a net power plot](docs/images/atlas-demo.gif)

## Setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
cp .env.example .env    # then set OPENROUTER_API_KEY (or pick another LLM provider)
```

Main settings (full lists in [docs/development.md](docs/development.md#1-configuration) and
[docs/backends.md](docs/backends.md#sim-ops-ng-settings)):

| Variable | Default | Description |
|---|---|---|
| `ATLAS_LLM_PROVIDER` | `openrouter` | `openrouter`, `ollama` or `opencode` |
| `ATLAS_LLM_MODEL` | `anthropic/claude-haiku-4.5` for `openrouter` | Model id (required for `ollama` / `opencode`) |
| `OPENROUTER_API_KEY` | none | Required for `openrouter` |
| `OPENCODE_API_KEY` | none | Required for `opencode` |
| `ATLAS_BACKEND` | `sim-ops-ng` | `sim-ops-ng`, or an installed backend |
| `ATLAS_PASSWORD` | `atlas` | Password for the UI, chat and data endpoints |
| `ATLAS_BACKEND_SIM_API_URL` | `http://127.0.0.1:9111` (Compose: `http://host.docker.internal:8080`) | sim-ops-ng API base URL (no `/api` suffix) |
| `ATLAS_BACKEND_USER_PASSWORD` | `user123` | sim-ops-ng API user password |

## Running

Start the [simulator](https://github.com/nunorc/sim-ops-ng) separately and point
`ATLAS_BACKEND_SIM_API_URL` at it: `.env.example` has `http://host.docker.internal:8080`, for Docker;
on the host use `http://localhost:8080`. Then run:

```sh
uv run python -m atlas.server
# or with Docker
docker compose up --build -d
```

Open <http://localhost:9141>. Example questions for sim-ops-ng:

- "What is the current AOCS mode and battery DoD?"
- "Set the AOCS mode to SUN."
- "Switch the TTC chain to B and ping the spacecraft."

## Development

```sh
uv run pylint atlas     # lint (CI requires 10/10)
uv run pytest           # run the test suite
```

See [docs/development.md](docs/development.md) for configuration, deployment, linting and testing.

## Acknowledgements

Thanks to David Evans for their help with, and contributions to, the design and behaviour of the agent.

## License

Released under the MIT License, see [LICENSE](LICENSE).
