"""Smoke tests for the assembled sim-ops-ng backend."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.agent import Assistant
from atlas.config import Config
from atlas.backends.registry import get_backend
from atlas.backends.sim_ops_ng import BACKEND
from atlas.backends.sim_ops_ng.client import SimOpsNgClient


def test_registry_resolves_sim_ops_ng() -> None:
    assert get_backend("sim-ops-ng") is BACKEND
    assert BACKEND.name == "sim-ops-ng"


def test_ui_assets_exist() -> None:
    # The chat page is the shared one; the backend only ships its assets.
    assert not (BACKEND.web_dir / "index.html").exists()
    assert BACKEND.ui.background == "assets/cover-dark.jpg"
    assert (BACKEND.web_dir / "cover-dark.jpg").is_file()
    for name in BACKEND.ui.extensions:
        assert (BACKEND.web_dir / name).is_file()
    assert "triggers" in BACKEND.ui.features


def test_data_routes_need_the_access_password() -> None:
    client = SimOpsNgClient("ws://x", "http://x", "pw")
    app = FastAPI()
    app.include_router(BACKEND.build_router(client, verify_password=lambda pw: pw == "ok"))
    http = TestClient(app)
    for path in ("/api/telemetry", "/api/triggers"):
        assert http.get(path).status_code == 401, path
        assert http.get(path, headers={"x-atlas-password": "bad"}).status_code == 401, path
        assert http.get(path, headers={"x-atlas-password": "ok"}).status_code == 200, path


def test_health_has_generic_and_own_fields() -> None:
    client = SimOpsNgClient("ws://x", "http://x", "pw")
    assert client.health() == {
        "connected": False,
        "status_text": "telemetry offline",
        "telemetry_connected": False,
        "auth_rejected": False,
    }
    client.connected = True
    health = client.health()
    assert health["connected"] is True and health["telemetry_connected"] is True
    assert health["status_text"] == "telemetry live"


def test_assistant_construction_with_sim_ops_ng_backend() -> None:
    config = Config(openrouter_api_key="test-key-not-real")
    client = SimOpsNgClient(
        "ws://127.0.0.1:9111/api/ws", "http://127.0.0.1:9111", "user123"
    )
    assistant = Assistant(config, BACKEND, client)
    assert assistant.agent is not None
    assert not assistant._histories  # pylint: disable=protected-access


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
