"""Enforce the core/backend import boundary with `ast`."""

from __future__ import annotations

import ast
from pathlib import Path

ATLAS_DIR = Path(__file__).resolve().parent.parent
BACKENDS_DIR = ATLAS_DIR / "backends"
# Modules of `atlas.backends` that belong to the core, not to a backend.
CORE_BACKEND_MODULES = {"base", "registry"}


def _module_name(path: Path) -> str:
    rel = path.relative_to(ATLAS_DIR.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def imported_modules(source: str, module: str, is_package: bool = False) -> set[str]:
    """Absolute names of every module `source` imports."""
    package = module if is_package else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base_parts = package.split(".")
                base_parts = base_parts[: len(base_parts) - (node.level - 1)]
                base = ".".join(base_parts + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


def _backend_package(name: str) -> str | None:
    """The concrete backend package `name` belongs to, if any."""
    parts = name.split(".")
    if len(parts) >= 3 and parts[:2] == ["atlas", "backends"]:
        if parts[2] not in CORE_BACKEND_MODULES:
            return parts[2]
    return None


def _imports_of(path: Path) -> set[str]:
    return imported_modules(
        path.read_text(encoding="utf-8"), _module_name(path), path.name == "__init__.py"
    )


def _core_files() -> list[Path]:
    return sorted(ATLAS_DIR.glob("*.py")) + sorted(BACKENDS_DIR.glob("*.py"))


def _backend_packages() -> list[Path]:
    return sorted(p for p in BACKENDS_DIR.iterdir() if (p / "__init__.py").is_file())


def test_core_does_not_import_a_concrete_backend() -> None:
    violations = [
        f"{path.relative_to(ATLAS_DIR.parent)} imports {name}"
        for path in _core_files()
        for name in sorted(_imports_of(path))
        if _backend_package(name)
    ]
    assert not violations, "core imports a concrete backend:\n" + "\n".join(violations)


def test_backends_do_not_import_each_other() -> None:
    violations = []
    for package in _backend_packages():
        for path in sorted(package.rglob("*.py")):
            for name in sorted(_imports_of(path)):
                other = _backend_package(name)
                if other and other != package.name:
                    violations.append(f"{path.relative_to(ATLAS_DIR.parent)} imports {name}")
    assert not violations, "backend imports another backend:\n" + "\n".join(violations)


def test_scan_covers_the_core_and_every_backend() -> None:
    core = {p.relative_to(ATLAS_DIR).as_posix() for p in _core_files()}
    assert {"agent.py", "server.py", "backends/registry.py"} <= core
    assert {"sim_ops_ng"} <= {p.name for p in _backend_packages()}


def test_detects_violations() -> None:
    def flagged(source: str, module: str = "atlas.server") -> set[str | None]:
        return {_backend_package(n) for n in imported_modules(source, module)} - {None}

    assert flagged("from .backends.sim_ops_ng.client import X") == {"sim_ops_ng"}
    assert flagged("from .backends import sim_ops_ng") == {"sim_ops_ng"}
    assert flagged("import atlas.backends.other") == {"other"}
    assert flagged("from ..other import BACKEND", "atlas.backends.sim_ops_ng.x") == {"other"}
    assert not flagged("from .backends.base import Backend\nfrom .backends import registry")


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
