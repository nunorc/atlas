"""Backend lookup by name: built-ins plus `atlas.backends` entry points, failing loudly."""

from __future__ import annotations

import importlib
from importlib import metadata
from types import ModuleType
from typing import Any

from .base import Backend

# Backend name (as set via ATLAS_BACKEND) -> module providing a `BACKEND` singleton.
_BACKENDS = {
    "sim-ops-ng": "atlas.backends.sim_ops_ng",
}

# Entry point group through which installed packages register backends.
ENTRY_POINT_GROUP = "atlas.backends"


def _entry_points() -> list[metadata.EntryPoint]:
    return list(metadata.entry_points(group=ENTRY_POINT_GROUP))


def _describe(entry_point: metadata.EntryPoint) -> str:
    dist = getattr(entry_point, "dist", None)
    source = f" from {dist.name}" if dist is not None else ""
    return f"{entry_point.value!r}{source}"


def available_backends() -> list[str]:
    """Every backend name ATLAS_BACKEND can take: built-in and installed."""
    return sorted(set(_BACKENDS) | {ep.name for ep in _entry_points()})


def required_members() -> tuple[list[str], list[str]]:
    """The `Backend` protocol's (attributes, methods), read from the protocol itself."""
    attributes = sorted(getattr(Backend, "__annotations__", {}))
    methods = sorted(
        name
        for name, value in vars(Backend).items()
        if callable(value) and not name.startswith("_")
    )
    return attributes, methods


def validate_backend(backend: Any, name: str) -> None:
    """Raise `ValueError` naming every protocol member `backend` lacks."""
    attributes, methods = required_members()
    missing = [m for m in attributes + methods if not hasattr(backend, m)]
    not_callable = [m for m in methods if hasattr(backend, m) and not callable(getattr(backend, m))]
    problems = []
    if missing:
        problems.append(f"missing {', '.join(missing)}")
    if not_callable:
        problems.append(f"not callable: {', '.join(not_callable)}")
    if problems:
        raise ValueError(
            f"Backend {name!r} does not implement the Backend protocol ({'; '.join(problems)})"
        )


def _load_entry_point(name: str, entry_point: metadata.EntryPoint) -> Any:
    try:
        loaded = entry_point.load()
    except Exception as exc:  # noqa: BLE001, pylint: disable=broad-exception-caught
        raise ValueError(
            f"Backend {name!r} (entry point {_describe(entry_point)}) failed to load: {exc}"
        ) from exc
    if isinstance(loaded, ModuleType):
        backend = getattr(loaded, "BACKEND", None)
        if backend is None:
            raise ValueError(f"Backend module {loaded.__name__!r} does not define BACKEND")
        return backend
    return loaded


def get_backend(name: str) -> Backend:
    module_path = _BACKENDS.get(name)
    installed = [ep for ep in _entry_points() if ep.name == name]
    if module_path is not None and installed:
        sources = ", ".join(_describe(ep) for ep in installed)
        raise ValueError(
            f"Backend {name!r} is both built in ({module_path!r}) and registered by "
            f"an installed package ({sources}); uninstall one or rename it"
        )
    if len(installed) > 1:
        sources = ", ".join(_describe(ep) for ep in installed)
        raise ValueError(f"Backend {name!r} is registered by more than one package ({sources})")

    if module_path is not None:
        module = importlib.import_module(module_path)
        backend = getattr(module, "BACKEND", None)
        if backend is None:
            raise ValueError(f"Backend module {module_path!r} does not define BACKEND")
    elif installed:
        backend = _load_entry_point(name, installed[0])
    else:
        known = ", ".join(available_backends())
        raise ValueError(f"Unknown ATLAS_BACKEND {name!r} (known backends: {known})")
    validate_backend(backend, name)
    return backend
