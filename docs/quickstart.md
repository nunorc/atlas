---
title: "Quickstart"
weight: 10
---

# Quickstart

The default backend connects to the [sim-ops-ng](https://github.com/nunorc/sim-ops-ng) simulator,
so start its stack before you begin.

## 1. Configure

```sh
$ cp .env.example .env
```

Set `OPENROUTER_API_KEY` in `.env` (or pick [another LLM provider](core.md#the-llm)). Point
`ATLAS_BACKEND_SIM_API_URL` at the sim-ops-ng API, **without `/api`** (the client adds it). Before
exposing ATLAS to a network, read [Exposing it](development.md#exposing-it).

---

## 2. Run with Docker

```sh
$ docker compose up --build -d
```

The default in `.env.example`, `http://host.docker.internal:8080`, reaches the sim-ops-ng Docker
stack on the same machine. If the simulator runs elsewhere, change it.

---

## 3. Run manually

On the host, set `ATLAS_BACKEND_SIM_API_URL` to `http://localhost:8080` (sim-ops-ng in Docker) or
`http://127.0.0.1:9111` (its API run directly). Then:

```sh
$ uv sync
$ uv run uvicorn atlas.server:app --host 0.0.0.0 --port 9141
$ uv run python -m atlas.server    # ...or this, which takes the address from ATLAS_HOST / ATLAS_PORT
```

---

## 4. A first conversation

1. Open <http://localhost:9141> and unlock it with `ATLAS_PASSWORD` (default `atlas`).
2. The status dot turns teal and reads **telemetry live** once ATLAS is connected to the simulator.
   If the simulator refuses `ATLAS_BACKEND_USER_PASSWORD`, the UI asks for the right one.
3. Start the simulation from the sim-ops-ng admin panel if it isn't running; ATLAS can't do that.
4. Ask something read-only:

   > What is the current AOCS mode and battery DoD?

5. Send a command. The uplink must be ready first. Bringing it up is the Operations Manager's job in
   the MCS; if it isn't ready, ATLAS tells you what is missing.

   > Set the AOCS mode to SUN.

   The reply contains a line like `TC_AOCS_001: Release: successful, Accept: successful, Execution:
   successful`.
