"""Backend registry tests: entry-point backends and name clashes."""

from __future__ import annotations

import importlib
import os
import sys
import tempfile
import textwrap
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from atlas import server
from atlas.backends import registry

# A complete, minimal backend living outside the atlas package.
BACKEND_SOURCE = textwrap.dedent(
    '''
    from fastapi import APIRouter
    from atlas.backends.base import UiConfig


    class Client:
        async def run(self):
            pass

        def stop(self):
            pass

        def health(self):
            return {"connected": True, "status_text": "example ok"}


    class ExampleBackend:
        name = "example"
        system_prompt = "You are an example."
        ui = UiConfig(subtitle="Out-of-tree Example")
        web_dir = None

        def create_client(self):
            return Client()

        def build_tools(self, client):
            return []

        def build_middleware(self):
            return []

        def build_router(self, client, verify_password):
            router = APIRouter()

            @router.get("/api/example")
            async def example():
                return {"hello": "world"}

            return router


    BACKEND = ExampleBackend()
    '''
)

# The least a backend needs on top of `BaseBackend`.
MINIMAL_SOURCE = textwrap.dedent(
    '''
    from atlas.backends.base import BaseBackend, UiConfig


    class Client:
        async def run(self):
            pass

        def stop(self):
            pass

        def health(self):
            return {"connected": True}


    class MinimalBackend(BaseBackend):
        name = "minimal"
        system_prompt = "You are minimal."
        ui = UiConfig(subtitle="Minimal")

        def create_client(self):
            return Client()

        def build_tools(self, client):
            return []


    BACKEND = MinimalBackend()
    '''
)


def _write_dist(root: Path, dist: str, entry_points: dict[str, str]) -> None:
    info = root / f"{dist.replace('-', '_')}-0.1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist}\nVersion: 0.1\n")
    lines = [f"[{registry.ENTRY_POINT_GROUP}]"]
    lines += [f"{name} = {target}" for name, target in entry_points.items()]
    (info / "entry_points.txt").write_text("\n".join(lines) + "\n")


@contextmanager
def _installed(*dists: tuple[str, dict[str, str]]):
    """Make `atlas_example_backend` and the given distributions importable."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        package = root / "atlas_example_backend"
        package.mkdir()
        (package / "__init__.py").write_text(BACKEND_SOURCE)
        (root / "atlas_minimal_backend.py").write_text(MINIMAL_SOURCE)
        (root / "atlas_not_a_backend.py").write_text("X = 1\n")
        for dist, entry_points in dists:
            _write_dist(root, dist, entry_points)
        sys.path.insert(0, tmp)
        importlib.invalidate_caches()
        try:
            yield
        finally:
            sys.path.remove(tmp)
            for module in ("atlas_example_backend", "atlas_minimal_backend", "atlas_not_a_backend"):
                sys.modules.pop(module, None)
            importlib.invalidate_caches()


def _error(name: str) -> str:
    try:
        registry.get_backend(name)
    except ValueError as exc:
        return str(exc)
    raise AssertionError(f"expected get_backend({name!r}) to fail")


def test_entry_point_backend_loads_by_name() -> None:
    entry_points = {
        "example": "atlas_example_backend",  # a module defining BACKEND
        "example-object": "atlas_example_backend:BACKEND",  # the object itself
    }
    with _installed(("atlas-example-backend", entry_points)):
        assert {"example", "example-object", "sim-ops-ng"} <= set(registry.available_backends())
        backend = registry.get_backend("example")
        assert backend.ui.subtitle == "Out-of-tree Example"
        assert registry.get_backend("example-object") is backend
    assert "example" not in registry.available_backends()


@contextmanager
def _server_env(backend: str):
    env = {
        "ATLAS_BACKEND": backend,
        "ATLAS_PASSWORD": "pw",
        "ATLAS_LLM_PROVIDER": "openrouter",
        "OPENROUTER_API_KEY": "test-key-not-real",
    }
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        yield
    finally:
        for key, old in saved.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def test_entry_point_backend_runs_in_the_server() -> None:
    with _server_env("example"):
        with _installed(("atlas-example-backend", {"example": "atlas_example_backend"})):
            with TestClient(server.app) as http:
                assert http.get("/ui-config").json()["subtitle"] == "Out-of-tree Example"
                assert http.get("/health").json()["status_text"] == "example ok"
                assert http.get("/api/example").json() == {"hello": "world"}
                assert http.get("/").status_code == 200  # the shared page


def test_base_class_backend_needs_only_client_tools_prompt_and_ui() -> None:
    with _server_env("minimal"):
        with _installed(("atlas-minimal-backend", {"minimal": "atlas_minimal_backend"})):
            backend = registry.get_backend("minimal")  # passes protocol validation
            assert backend.web_dir is None and backend.build_middleware() == []
            with TestClient(server.app) as http:
                assert http.get("/").status_code == 200  # the shared page
                assert http.get("/ui-config").json()["subtitle"] == "Minimal"
                assert http.get("/health").json() == {"ok": True, "connected": True}


def test_name_clashing_with_builtin_fails() -> None:
    with _installed(
        ("atlas-clash", {"sim-ops-ng": "atlas_example_backend:BACKEND"}),
        ("atlas-example-backend", {"example": "atlas_example_backend"}),
    ):
        message = _error("sim-ops-ng")
        assert "'sim-ops-ng'" in message and "both built in" in message
        assert "atlas-clash" in message
        # Other names are unaffected.
        assert registry.get_backend("example").ui.subtitle == "Out-of-tree Example"


def test_name_registered_by_two_packages_fails() -> None:
    target = {"example": "atlas_example_backend"}
    with _installed(("atlas-one", target), ("atlas-two", target)):
        message = _error("example")
        assert "more than one package" in message
        assert "atlas-one" in message and "atlas-two" in message


def test_broken_entry_points_fail_clearly() -> None:
    entry_points = {
        "missing": "atlas_no_such_module",
        "no-backend": "atlas_not_a_backend",
        "incomplete": "atlas_not_a_backend:X",
    }
    with _installed(("atlas-broken", entry_points)):
        assert "failed to load" in _error("missing")
        assert "does not define BACKEND" in _error("no-backend")
        assert "does not implement the Backend protocol" in _error("incomplete")


def test_unknown_name_lists_installed_backends() -> None:
    with _installed(("atlas-example-backend", {"example": "atlas_example_backend"})):
        message = _error("nope")
    assert "Unknown ATLAS_BACKEND 'nope'" in message
    assert "example" in message and "sim-ops-ng" in message


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
