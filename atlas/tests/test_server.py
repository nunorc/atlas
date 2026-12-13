"""App lifecycle tests against a test-only stub backend with a stubbed agent."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from atlas import server
from atlas.backends import registry
from atlas.backends.base import UiConfig

PASSWORD = "test-pw"
AUTH = {"x-atlas-password": PASSWORD}


@contextmanager
def _env(**values: str):
    saved = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, old in saved.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def _app_env(backend: str):
    return _env(
        ATLAS_BACKEND=backend,
        ATLAS_PASSWORD=PASSWORD,
        ATLAS_LLM_PROVIDER="openrouter",
        OPENROUTER_API_KEY="test-key-not-real",
    )


@contextmanager
def _stub_env():
    """Run the app on the test-only stub backend (`atlas/tests/stub_backend.py`)."""
    with _registered("stub", "atlas.tests.stub_backend"), _app_env("stub"):
        yield


class _StubAgent:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def ainvoke(self, inputs):
        self.calls.append(inputs)
        return {"messages": [AIMessage(content="stub reply")]}


def test_lifecycle_with_stub_backend() -> None:
    with _stub_env(), TestClient(server.app) as http:
        assert server.app.state.backend.name == "stub"
        client = server.app.state.client
        agent = _StubAgent()
        server.app.state.assistant.agent = agent

        # The shared page, branded by the unauthenticated /ui-config.
        page = http.get("/")
        assert page.status_code == 200
        assert page.text == (server.CORE_WEB_DIR / "index.html").read_text()
        ui = http.get("/ui-config").json()
        assert ui["subtitle"] == "Stub"
        assert ui["features"] == ["triggers"] and ui["extensions"] == []
        # Data endpoints need the password; /health stays open.
        assert http.get("/api/triggers").status_code == 401
        assert http.get("/api/state").status_code == 401
        assert http.get("/api/triggers", headers=AUTH).json() == {"triggers": [], "events": []}

        assert http.post("/login").status_code == 401
        assert http.post("/login", headers={"x-atlas-password": "wrong"}).status_code == 401
        ok = http.post("/login", headers={"x-atlas-password": PASSWORD})
        assert ok.status_code == 200 and ok.json() == {"ok": True}

        health = http.get("/health").json()
        assert health["ok"] is True and isinstance(health["connected"], bool)
        assert health["status_text"]

        denied = http.post("/chat", json={"message": "hi"})
        assert denied.status_code == 401 and not agent.calls
        reply = http.post(
            "/chat",
            json={"message": "Is the heater on?", "session_id": "t"},
            headers={"x-atlas-password": PASSWORD},
        )
        assert reply.status_code == 200 and reply.json() == {"reply": "stub reply"}
        assert agent.calls[0]["messages"][-1].content == "Is the heater on?"

        # The backend's own router is mounted.
        assert http.get("/api/state", headers=AUTH).json()["heater_on"] is False

    # Shutdown stopped the client's run loop.
    assert client._stop.is_set()  # pylint: disable=protected-access
    assert client.running is False


class _FailingAgent:
    async def ainvoke(self, inputs):
        raise RuntimeError("upstream said: key sk-secret-123 rejected")


def test_chat_error_hides_exception_details() -> None:
    with _stub_env(), TestClient(server.app) as http:
        server.app.state.assistant.agent = _FailingAgent()
        reply = http.post("/chat", json={"message": "hi"}, headers=AUTH)
        assert reply.status_code == 500
        assert "sk-secret" not in reply.text and "upstream" not in reply.text
        assert reply.json()["reply"].startswith("⚠️ Assistant error")


def test_api_docs_are_not_served() -> None:
    with _stub_env(), TestClient(server.app) as http:
        for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
            assert http.get(path).status_code == 404, path


def test_failed_passwords_slow_down_but_never_lock_out() -> None:
    with _stub_env(), TestClient(server.app) as http:
        # Tiny delays so the test stays fast; the shape is what matters.
        throttle = server.PasswordThrottle(
            free_failures=2, base_delay_s=0.05, max_delay_s=0.1
        )
        server.app.state.password_throttle = throttle
        wrong = {"x-atlas-password": "wrong"}

        def timed(call) -> tuple[int, float]:
            start = time.monotonic()
            status = call().status_code
            return status, time.monotonic() - start

        # The free failures are answered at once...
        for _ in range(2):
            status, took = timed(lambda: http.post("/login", headers=wrong))
            assert status == 401 and took < 0.05
        # ...then checks wait before they run, on backend routes too.
        status, took = timed(lambda: http.get("/api/state", headers=wrong))
        assert status == 401 and took >= 0.05
        assert throttle.recent_failures("testclient") == 3
        # The right password still works from the same address: delayed, never refused.
        for call in (
            lambda: http.post("/login", headers=AUTH),
            lambda: http.get("/api/state", headers=AUTH),
        ):
            status, _ = timed(call)
            assert status == 200
        # A request with no gated check isn't delayed or counted.
        status, took = timed(lambda: http.get("/health"))
        assert status == 200 and took < 0.05
        assert throttle.recent_failures("testclient") == 3


def test_parallel_password_guesses_take_turns() -> None:
    # Parallel guesses from one address run serially, so concurrency can't outrun the throttle.
    async def scenario() -> float:
        throttle = server.PasswordThrottle(free_failures=1, base_delay_s=0.05, max_delay_s=0.05)
        throttle.record_failure("a")  # free failure used up: every check now waits

        async def guess() -> None:
            async with throttle.turn("a"):
                await asyncio.sleep(throttle.delay_for("a"))
                throttle.record_failure("a")

        start = time.monotonic()
        await asyncio.gather(*(guess() for _ in range(4)))
        assert throttle.waiting("a") == 0  # slots are freed with their last user
        return time.monotonic() - start

    assert asyncio.run(scenario()) >= 4 * 0.05


def test_parallel_wrong_passwords_are_serialised_end_to_end() -> None:
    async def scenario() -> float:
        transport = httpx.ASGITransport(app=server.app, client=("10.0.0.9", 1234))
        async with server.app.router.lifespan_context(server.app):
            server.app.state.password_throttle = server.PasswordThrottle(
                free_failures=1, base_delay_s=0.05, max_delay_s=0.05
            )
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
                start = time.monotonic()
                replies = await asyncio.gather(*(
                    http.post("/login", headers={"x-atlas-password": "wrong"})
                    for _ in range(5)
                ))
                took = time.monotonic() - start
                assert all(r.status_code == 401 for r in replies)
                # One failure recorded per request, not two (middleware + route).
                assert server.app.state.password_throttle.recent_failures("10.0.0.9") == 5
                return took

    with _stub_env():
        # 1 free, then 4 checks each waiting 0.05 s in turn.
        assert asyncio.run(scenario()) >= 4 * 0.05


def test_crashed_client_is_logged_and_shutdown_completes() -> None:
    from atlas.tests.stub_backend import StubClient  # pylint: disable=import-outside-toplevel

    async def boom(self) -> None:  # pylint: disable=unused-argument
        raise RuntimeError("client loop died")

    original = StubClient.run
    StubClient.run = boom
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append
    logger = logging.getLogger("atlas.server")
    logger.addHandler(handler)
    try:
        with _stub_env():
            with TestClient(server.app) as http:
                # The crash is logged while the app runs, not only at shutdown.
                deadline = time.monotonic() + 2
                while not _crash_records(records) and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert http.get("/health").json()["connected"] is False
            # Shutdown didn't raise, and the backend's routes were removed.
            assert not any(getattr(r, "path", "") == "/api/state" for r in server.app.routes)
    finally:
        StubClient.run = original
        logger.removeHandler(handler)
    (crash,) = _crash_records(records)
    assert crash.levelno == logging.ERROR and crash.exc_info is not None


def _crash_records(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [r for r in records if "stopped unexpectedly" in r.getMessage()]


def test_throttle_delay_grows_and_expires() -> None:
    throttle = server.PasswordThrottle(
        free_failures=2, window_s=0.05, base_delay_s=1.0, max_delay_s=3.0
    )
    delays = []
    for _ in range(6):
        throttle.record_failure("a")
        delays.append(throttle.delay_for("a"))
    # The delay a *next* check would wait: none until the free failures are used up.
    assert delays == [0.0, 1.0, 2.0, 3.0, 3.0, 3.0]
    assert throttle.delay_for("b") == 0.0
    time.sleep(0.06)
    assert throttle.delay_for("a") == 0.0 and throttle.recent_failures("a") == 0


@contextmanager
def _swapped_backend(backend):
    """Serve the running app's static routes as if `backend` were active."""
    saved = server.app.state.backend
    server.app.state.backend = backend
    try:
        yield
    finally:
        server.app.state.backend = saved


def test_restart_serves_the_new_clients_routes() -> None:
    # A second startup must serve the new client, not stale routes.
    routes_before = len(server.app.router.routes)
    for expected in (1, 2):
        with _stub_env(), TestClient(server.app) as http:
            for _ in range(expected):
                server.app.state.client.triggers.add("t", "temperature_c", ">", "1000")
            listed = http.get("/api/triggers", headers=AUTH).json()["triggers"]
            assert len(listed) == expected
        assert len(server.app.router.routes) == routes_before


def test_sim_ops_ng_assets_and_branding() -> None:
    sim_ops_ng = registry.get_backend("sim-ops-ng")
    with _stub_env(), TestClient(server.app) as http, _swapped_backend(sim_ops_ng):
        assert http.get("/").text == (server.CORE_WEB_DIR / "index.html").read_text()
        ui = http.get("/ui-config").json()
        assert "Spacecraft" in ui["subtitle"] and ui["extensions"] == ["extension.js"]
        # Backend assets come from its own web_dir.
        cover = http.get("/" + ui["background"])
        assert cover.status_code == 200 and cover.headers["content-type"] == "image/jpeg"
        assert "telemetry-password" in http.get("/assets/extension.js").text


def test_static_lookup_order_and_traversal() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        web_dir = Path(tmp) / "web"
        web_dir.mkdir()
        (web_dir / "index.html").write_text("own page")
        secret = Path(tmp) / "secret.txt"
        secret.write_text("secret")
        # A name with no slash that still resolves outside the web directory.
        (web_dir / "escape.txt").symlink_to(secret)

        class _OwnPage:
            ui = UiConfig()

        _OwnPage.web_dir = web_dir
        with _stub_env(), TestClient(server.app) as http, _swapped_backend(_OwnPage()):
            # A backend index.html replaces the shared page...
            assert http.get("/").text == "own page"
            assert http.get("/assets/index.html").text == "own page"
            # ...and nothing outside the web dirs is served (the lookup's own guard).
            for name in ("escape.txt", "%2E%2E"):
                response = http.get("/assets/" + name)
                assert response.status_code == 404, name
                assert response.json() == {"error": "not found"}, name
            assert http.get("/assets/missing.css").json() == {"error": "not found"}
            # The lookup itself refuses traversal, whatever the router lets through.
            assert server._find_static("../secret.txt") is None  # pylint: disable=protected-access
            assert server._find_static("escape.txt") is None  # pylint: disable=protected-access


class _IncompleteBackend:
    """Lacks `ui`, `web_dir` and `build_router`; `build_tools` isn't callable."""

    name = "incomplete"
    system_prompt = "x"
    build_tools = "not a method"

    def create_client(self):
        raise AssertionError("must fail before the client is built")

    def build_middleware(self):
        return []


BACKEND = _IncompleteBackend()


@contextmanager
def _registered(name: str, module_path: str):
    registry._BACKENDS[name] = module_path  # pylint: disable=protected-access
    try:
        yield
    finally:
        del registry._BACKENDS[name]  # pylint: disable=protected-access


def test_incomplete_backend_fails_at_startup() -> None:
    message = ""
    with _registered("incomplete", __name__), _app_env("incomplete"):
        try:
            with TestClient(server.app):
                pass
        except ValueError as exc:
            message = str(exc)
    assert message, "expected startup to fail"
    assert "'incomplete'" in message
    missing = message.split("missing ")[1].split(";")[0]
    assert sorted(missing.split(", ")) == ["build_router", "ui", "web_dir"]
    assert "not callable: build_tools" in message


def test_module_without_backend_fails() -> None:
    with _registered("nothing", "atlas.tests"):
        try:
            registry.get_backend("nothing")
        except ValueError as exc:
            assert "does not define BACKEND" in str(exc)
        else:
            raise AssertionError("expected ValueError")


def test_registered_backends_are_valid() -> None:
    for name in registry._BACKENDS:  # pylint: disable=protected-access
        backend = registry.get_backend(name)
        assert backend.name == name
        assert isinstance(backend.ui, UiConfig)
        assert backend.web_dir is None or isinstance(backend.web_dir, Path)


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
