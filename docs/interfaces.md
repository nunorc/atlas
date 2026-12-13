---
title: "Interfaces"
weight: 40
# The old Interfaces subpages were folded into this one; keep their URLs working.
aliases: ["/interfaces/api/", "/interfaces/web_ui/"]
---

# Interfaces

What talks to ATLAS: the HTTP API and the chat UI that uses it.

---

## 1. HTTP API

Generic routes from [`atlas/server.py`](../atlas/server.py), plus the active backend's own routes
from `build_router`. Default port: `9141`.

### Authentication

One shared password, `ATLAS_PASSWORD`, sent in the `x-atlas-password` header and compared in
constant time; a wrong one returns `401`. Of the generic routes, `/login` and `/chat` need it; a
backend route needs it if the backend uses the `verify_password` it is given.

Open on purpose: the UI shell (`/`, `/ui-config`, `/assets/...`) for the login screen, `/health` for
health checks, and `/plots/{id}.png` (an `<img>` can't send a header; ids are random UUID4s).
FastAPI's `/docs`, `/redoc` and `/openapi.json` are turned off, so the route list isn't public.

Repeated failures from one address are slowed down (after 5 failures in 60 s, up to 5 s per check,
one check at a time), but never locked out. A strong password is the real defence.

### Endpoints

| Method | Path | Password | Does |
|---|---|---|---|
| GET | `/` | no | The chat UI: the backend's `web_dir/index.html`, else the shared page. |
| GET | `/ui-config` | no | The backend's `UiConfig`. |
| GET | `/assets/{name}` | no | A file from the backend's `web_dir`, else `atlas/web`. |
| POST | `/login` | yes | `{ok: true}`, or `{ok: false}` and `401`. |
| POST | `/chat` | yes | One chat turn; see below. |
| GET | `/health` | no | `{ok: true}` plus the client's `health()` fields (always `connected`). |
| GET | `/plots/{id}.png` | no | A rendered chart; `404` if unknown or evicted. |

Sim-Ops-Ng's own routes are listed in [its section](backends.md#sim-ops-ng-things-to-know).

### Chat requests

```sh
$ curl -s localhost:9141/chat \
    -H 'content-type: application/json' \
    -H 'x-atlas-password: atlas' \
    -d '{"message": "What is the battery DoD?", "session_id": "demo"}'
```

`session_id` defaults to `default`. The reply is `{"reply": "..."}` (it may embed a chart as
`![title](plots/<id>.png)`); a `401` or `500` also returns a `reply` with a short message, and the
exception is only logged. There is no streaming.

---

## 2. Chat UI

A single page with inline CSS and JavaScript and no build step,
[`atlas/web/index.html`](../atlas/web/index.html), shared by every backend. It uses relative URLs, so
it works behind a reverse proxy with a path prefix.

### What a backend customises

On load the page fetches `/ui-config`, the backend's [`UiConfig`](../atlas/backends/base.py). It
needs no password, so it holds display text only.

| Field | Used for |
|---|---|
| `title`, `subtitle` | The header and browser tab. |
| `login_title`, `login_text` | The unlock card. |
| `welcome`, `placeholder` | The first message, the message box hint. |
| `background` | An image URL, such as `assets/cover-dark.jpg`. |
| `features` | Optional panels; `"triggers"` polls `/api/triggers` and shows armed triggers and fired-event popups. |
| `extensions` | Scripts from the backend's `web_dir`, loaded before the app starts. |

**Extensions** hook in through `window.ATLAS`: `onHealth(fn)` (called with every `/health`
response), `password()`, `setStatus(text)` and `refreshHealth()`. Sim-Ops-Ng's
[`extension.js`](../atlas/backends/sim_ops_ng/web/extension.js) asks for a new simulator password
when `/health` reports `auth_rejected`.

### Behaviour

- The access password is checked with `/login` and kept in `sessionStorage`; any `401` shows the
  unlock card again.
- Each page load starts a new `session_id`.
- Replies are shown as **plain text**, so model output can't inject HTML. The only exception is a
  markdown image pointing at the server's own `plots/` charts.
- `/health` is polled every 4 s: the dot follows `connected`, the label `status_text`.
