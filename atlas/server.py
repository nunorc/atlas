"""FastAPI server: serves the chat UI and drives the assistant."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from . import plots
from .agent import Assistant
from .config import Config
from .llm import resolve_model
from .backends.base import Backend, BackendClient
from .backends.registry import get_backend

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("atlas.server")

# The shared chat UI, used by every backend that doesn't ship its own index.html.
CORE_WEB_DIR = Path(__file__).resolve().parent / "web"

# Per-address password throttle: checks run serially, with a capped doubling delay, no lockout.
FREE_PASSWORD_FAILURES = 5
PASSWORD_FAILURE_WINDOW_S = 60.0
PASSWORD_FAILURE_BASE_DELAY_S = 0.5
PASSWORD_FAILURE_MAX_DELAY_S = 5.0
_MAX_TRACKED_CLIENTS = 10_000

# Per-request auth state shared with `_verify_password` (address, failure recorded, result).
_request_auth: ContextVar[dict | None] = ContextVar("atlas_request_auth", default=None)


class PasswordThrottle:
    """Per-address sliding window of failed password checks (in memory)."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        free_failures: int = FREE_PASSWORD_FAILURES,
        window_s: float = PASSWORD_FAILURE_WINDOW_S,
        base_delay_s: float = PASSWORD_FAILURE_BASE_DELAY_S,
        max_delay_s: float = PASSWORD_FAILURE_MAX_DELAY_S,
    ) -> None:
        self.free_failures = free_failures
        self.window_s = window_s
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s
        self._failures: dict[str, deque[float]] = {}
        # addr -> [lock, users]: serialises an address's checks; freed with its last user.
        self._turns: dict[str, list] = {}

    @asynccontextmanager
    async def turn(self, addr: str):
        """Hold `addr`'s check slot, so its checks (and their delays) run one at a time."""
        entry = self._turns.setdefault(addr, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                del self._turns[addr]

    def waiting(self, addr: str) -> int:
        """Checks from `addr` holding or queued for its slot."""
        entry = self._turns.get(addr)
        return entry[1] if entry else 0

    def recent_failures(self, addr: str) -> int:
        failures = self._failures.get(addr)
        if failures is None:
            return 0
        cutoff = time.monotonic() - self.window_s
        while failures and failures[0] < cutoff:
            failures.popleft()
        if not failures:
            del self._failures[addr]
        return len(failures)

    def delay_for(self, addr: str) -> float:
        """Seconds a check from `addr` waits before it runs, given recent failures."""
        # The check after `free_failures` recent failures is the first to wait.
        excess = self.recent_failures(addr) - self.free_failures + 1
        if excess <= 0:
            return 0.0
        return min(self.max_delay_s, self.base_delay_s * 2 ** (excess - 1))

    def record_failure(self, addr: str) -> None:
        if addr not in self._failures and len(self._failures) >= _MAX_TRACKED_CLIENTS:
            # Drop the longest-tracked address rather than grow without bound.
            del self._failures[next(iter(self._failures))]
        self._failures.setdefault(addr, deque()).append(time.monotonic())


class ChatRequest(BaseModel):
    message: str
    session_id: str = "default"


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    config = Config.from_env()
    backend = get_backend(config.backend)
    client = backend.create_client()
    assistant = Assistant(config, backend, client)

    fastapi_app.state.config = config
    fastapi_app.state.backend = backend
    fastapi_app.state.client = client
    fastapi_app.state.assistant = assistant
    fastapi_app.state.password_throttle = PasswordThrottle()

    if not config.password:
        logger.warning("ATLAS_PASSWORD is empty: every password check will fail")
    elif config.password == Config.password:
        logger.warning(
            "ATLAS_PASSWORD is the default %r; set your own before exposing ATLAS "
            "beyond localhost",
            Config.password,
        )

    # Backend routes are removed on shutdown so a restart doesn't keep stale, stopped-client routes.
    core_routes = list(fastapi_app.router.routes)
    fastapi_app.include_router(backend.build_router(client, verify_password=_verify_password))

    stopping = False

    def _on_client_exit(task: asyncio.Task) -> None:
        # Surface a crashed client now; otherwise it's only seen at shutdown.
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Backend %s client stopped unexpectedly", backend.name, exc_info=exc
            )
        elif not stopping:
            logger.error("Backend %s client run() returned unexpectedly", backend.name)

    client_task = asyncio.create_task(client.run())
    client_task.add_done_callback(_on_client_exit)
    logger.info(
        "ATLAS started: LLM %s/%s, backend %s",
        config.llm_provider,
        resolve_model(config),
        backend.name,
    )
    try:
        yield
    finally:
        stopping = True
        client.stop()
        client_task.cancel()
        try:
            await client_task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001, pylint: disable=broad-exception-caught
            pass  # already logged by _on_client_exit; finish shutting down
        finally:
            fastapi_app.router.routes[:] = core_routes


# No Swagger UI, ReDoc or OpenAPI schema: they would list every route without a password.
app = FastAPI(
    title="ATLAS Assistant",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def _throttle_password_checks(request: Request, call_next):
    """Check the password before the handler, serialised and delayed per address (no lockout)."""
    auth: dict = {"addr": request.client.host if request.client else "", "failed": False}
    password = request.headers.get("x-atlas-password")
    if password:
        throttle: PasswordThrottle = app.state.password_throttle
        async with throttle.turn(auth["addr"]):
            delay = throttle.delay_for(auth["addr"])
            if delay:
                await asyncio.sleep(delay)
            # Inside the turn, so the next check sees this one's failure.
            auth["checked"] = (password, _check_and_record(password, auth))
    token = _request_auth.set(auth)
    try:
        return await call_next(request)
    finally:
        _request_auth.reset(token)


def _password_matches(password: str | None) -> bool:
    config: Config = app.state.config
    return bool(password) and secrets.compare_digest(
        password.encode(), config.password.encode()
    )


def _check_and_record(password: str | None, auth: dict | None) -> bool:
    """Constant-time check; records at most one failure per request."""
    ok = _password_matches(password)
    if not ok and auth is not None and not auth["failed"]:
        auth["failed"] = True
        throttle: PasswordThrottle = app.state.password_throttle
        throttle.record_failure(auth["addr"])
    return ok


def _verify_password(password: str | None) -> bool:
    """The access-password check for routes; reuses the middleware's throttled result."""
    auth = _request_auth.get()
    checked = auth.get("checked") if auth is not None else None
    if checked is not None and checked[0] == password:
        return checked[1]
    return _check_and_record(password, auth)


def _web_dirs() -> list[Path]:
    """Where static files are looked up: the backend's directory, then the core's."""
    backend: Backend = app.state.backend
    dirs = [backend.web_dir] if backend.web_dir is not None else []
    return [*dirs, CORE_WEB_DIR]


def _find_static(name: str) -> Path | None:
    for web_dir in _web_dirs():
        root = web_dir.resolve()
        path = (root / name).resolve()
        if path.is_relative_to(root) and path.is_file():
            return path
    return None


@app.get("/")
async def index() -> Response:
    """The backend's own `index.html` if it has one, otherwise the shared page."""
    path = _find_static("index.html")
    if path is None:
        return JSONResponse({"error": "no chat UI"}, status_code=404)
    return FileResponse(path)


@app.get("/ui-config")
async def ui_config() -> JSONResponse:
    """Branding and enabled panels for the chat UI (unauthenticated)."""
    backend: Backend = app.state.backend
    return JSONResponse(backend.ui.to_dict())


@app.post("/login")
async def login(x_atlas_password: str = Header(None)) -> JSONResponse:
    """Validate the access password so the UI can unlock the assistant."""
    if not _verify_password(x_atlas_password):
        return JSONResponse({"ok": False}, status_code=401)
    return JSONResponse({"ok": True})


@app.get("/assets/{name}")
async def asset(name: str) -> Response:
    """Serve a static asset from the backend's web directory, else the core's."""
    path = _find_static(name)
    if path is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path)


@app.get("/plots/{plot_id}.png")
async def plot_image(plot_id: str) -> Response:
    """Serve a chart stored in `atlas.plots`."""
    png = plots.fetch(plot_id)
    if png is None:
        return JSONResponse({"error": "plot not found"}, status_code=404)
    return Response(content=png, media_type="image/png")


@app.get("/health")
async def health() -> JSONResponse:
    client: BackendClient = app.state.client
    return JSONResponse({"ok": True, **client.health()})


@app.post("/chat")
async def chat(req: ChatRequest, x_atlas_password: str = Header(None)) -> JSONResponse:
    if not _verify_password(x_atlas_password):
        return JSONResponse(
            {"reply": "⚠️ Unauthorized: password required."}, status_code=401
        )
    assistant: Assistant = app.state.assistant
    try:
        reply = await assistant.chat(req.message, req.session_id)
        return JSONResponse({"reply": reply})
    except Exception:  # noqa: BLE001, pylint: disable=broad-exception-caught
        # Generic error to the UI; details (may name providers, URLs, keys) only in the log.
        logger.exception("Chat error")
        return JSONResponse(
            {"reply": "⚠️ Assistant error: see the server log for details."},
            status_code=500,
        )


def main() -> None:
    config = Config.from_env()
    uvicorn.run("atlas.server:app", host=config.host, port=config.port, reload=False)


if __name__ == "__main__":
    main()
