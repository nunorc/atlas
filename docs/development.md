---
title: "Development"
weight: 50
# The old Development subpages were folded into this one; keep their URLs working.
aliases: ["/development/configuration/", "/development/deployment/", "/development/testing/"]
---

# Development

Configuring, deploying, linting and testing ATLAS.

---

## 1. Configuration

Everything is configured with environment variables, usually in a `.env` file at the repo root,
read by both `load_dotenv()` and Docker Compose:

```sh
$ cp .env.example .env
```

Generic settings, from [`atlas/config.py`](../atlas/config.py):

| Variable | Default | Description |
|---|---|---|
| `ATLAS_LLM_PROVIDER` | `openrouter` | `openrouter`, `ollama` or `opencode` ([the LLM](core.md#the-llm)). |
| `ATLAS_LLM_MODEL` | `anthropic/claude-haiku-4.5` for `openrouter` | Model id. **Required** for `ollama` and `opencode`. |
| `OPENROUTER_API_KEY` / `OPENCODE_API_KEY` | none | **Required** for that provider. |
| `OPENROUTER_BASE_URL`, `OPENCODE_BASE_URL` | the providers' public endpoints | Endpoint overrides. |
| `OLLAMA_BASE_URL` | `http://localhost:11434/v1` | From Docker, `http://host.docker.internal:11434/v1`. |
| `ATLAS_BACKEND` | `sim-ops-ng` | Backend to load. An unknown name stops startup. |
| `ATLAS_PASSWORD` | `atlas` | Password for the UI, chat and data endpoints. |
| `ATLAS_HOST` / `ATLAS_PORT` | `0.0.0.0` / `9141` | Bind address for `python -m atlas.server`. |

Each backend reads its own variables; for Sim-Ops-Ng see [its settings](backends.md#sim-ops-ng-settings).

---

## 2. Deployment

### Docker

```sh
$ docker compose up --build -d
```

- `.env` is passed to the container whole, so a backend's variables need no compose change.
- Compose sets defaults for the generic settings and the Sim-Ops-Ng API URL, which `.env` or a shell value overrides:
  `ATLAS_BACKEND=<name> docker compose up -d` switches backend.
- It publishes `ATLAS_PORT`; the image checks `/health` every 30 s (up, not necessarily connected).
- There are no volumes: ATLAS keeps everything in memory.

### Exposing it

ATLAS is built for a local or trusted network. Before exposing it:

- Change `ATLAS_PASSWORD` (startup warns while it is the default) and the backend's passwords.
- Put it behind a reverse proxy for TLS; the password travels in a header.
- Let uvicorn trust the proxy's forwarded headers (`FORWARDED_ALLOW_IPS`), or every client shares
  the proxy's address for password throttling.
- Remember: anyone with the password can command the spacecraft, and triggers send commands without
  confirmation.

---

## 3. Linting

```sh
$ uv sync
$ uv run pylint atlas                                   # CI requires 10/10
```

Keep it at 10/10: fix new findings, or add a disable with a reason next to it.

---

## 4. Testing

```sh
$ uv run pytest                                         # all tests; no simulator or LLM needed
$ uv run python -m atlas.tests.test_agent               # one module, through its _main() runner
```

Tests are plain `test_*` functions using `assert`, with no fixtures. Core tests live in
`atlas/tests/` and must not depend on a particular backend (the server tests use
[`stub_backend.py`](../atlas/tests/stub_backend.py)); each backend keeps its tests in its own
`tests/` package.

---

## 5. CI

GitHub Actions in [`.github/workflows/`](../.github/workflows/): `ci.yml` runs `pytest` (Python 3.11
and 3.12) and `pylint` on every push and pull request, with `uv sync --locked`; `docs.yml` builds
these docs with Hugo and publishes them to `gh-pages` on changes to `docs/` on `main`.

---

## 6. The docs

Plain markdown in [`docs/`](../docs/), built into a Hugo site by [`docs/site/`](../docs/site/) with
the Hextra theme (a submodule):

```sh
$ git submodule update --init
$ hugo server --config docs/site/hugo.toml     # from the repo root
```

Each page is one top-bar section. A new page needs `title` and `weight` front matter, its filename
in the `docs` mount's `files` list in `docs/site/hugo.toml`, and a `[[menu.main]]` entry there to
appear in the top bar.
