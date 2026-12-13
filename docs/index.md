---
title: "ATLAS: an AI assistant with pluggable backends"
weight: 1
---

# ATLAS: an AI assistant with pluggable backends

A **LangChain** tool-calling agent with a generic core and a **pluggable backend**, built for
spacecraft operations: telemetry, telecommands, passes, simulation time. No model training is
involved, so any supported LLM can be used.

The default backend, [Sim-Ops-Ng](backends.md#1-sim-ops-ng), sits next to the simulator's Monitoring and
Control System (MCS): it reads the same live telemetry and sends telecommands through the same API. The
operator talks to it in a small web chat. Other systems can be connected by
[writing a backend](backends.md#2-writing-a-backend).

![ATLAS demo: camera on/off telecommands and a net power plot](images/atlas-demo.gif)

To run it, see the [quickstart](quickstart.md).

---

## 1. Pages

- **Core:** [architecture](core.md#1-architecture) (server, agent, LLM),
  [triggers](core.md#2-event-triggers), [reflection](core.md#3-reflection).
- **Backends:** [Sim-Ops-Ng](backends.md#1-sim-ops-ng), [writing a backend](backends.md#2-writing-a-backend).
- **Interfaces:** [HTTP API and chat UI](interfaces.md).
- **Development:** [configuration, deployment, linting and testing](development.md).

---

## 2. Repository layout

```
.
├── atlas/                      Python package (uv)
│   ├── server.py               FastAPI app
│   ├── agent.py                the generic Assistant
│   ├── config.py, llm.py       generic settings, LLM factory
│   ├── plots.py                trend charts, cached in memory
│   ├── reflection.py           generic reflection mechanism
│   ├── triggers.py             generic event triggers
│   ├── web/                    the shared chat UI
│   ├── tests/                  generic core tests
│   └── backends/
│       ├── base.py             Backend and BackendClient protocols
│       ├── registry.py         ATLAS_BACKEND name -> backend
│       └── sim_ops_ng/         the sim-ops-ng backend, with its web/ assets and tests/
├── docs/                       this documentation; site/ holds the Hugo site
├── Dockerfile, docker-compose.yml
└── .env.example                configuration template
```

---

## 3. Example prompts

Some prompts to try with the Sim-Ops-Ng backend while the simulator is running:

- "What is the current AOCS mode and battery DoD?"
- "Switch the TTC chain to B and ping the spacecraft."
- "Run the Dump Onboard Memory procedure."
- "Plot the net power for this pass, including the telecommands sent."
- "When onboard memory drops below 50%, disable memory dump."
