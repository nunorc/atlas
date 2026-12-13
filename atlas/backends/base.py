"""The Backend/BackendClient protocols the generic core talks to."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from fastapi import APIRouter
from langchain_core.tools import StructuredTool


@dataclass(frozen=True)
class UiConfig:  # pylint: disable=too-many-instance-attributes
    """Display text for the shared chat UI; served unauthenticated, so no secrets."""

    title: str = "ATLAS"
    subtitle: str = "AI Assistant"
    login_title: str = "ATLAS"
    login_text: str = "Enter the password to access the assistant."
    welcome: str = "ATLAS online. How can I help?"
    placeholder: str = "Ask me something…"
    # Background image URL relative to the page (e.g. "assets/cover.jpg"), or None.
    background: str | None = None
    # Optional UI panels, e.g. "triggers" (needs `build_trigger_router`).
    features: tuple[str, ...] = ()
    # Scripts from `web_dir` loaded by the page; they hook in via `window.ATLAS`.
    extensions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["features"] = list(self.features)
        data["extensions"] = list(self.extensions)
        return data


class BackendClient(Protocol):
    """A live connection to the backend's system, owned for the lifetime of the app."""

    async def run(self) -> None:
        """Long-running lifecycle task (e.g. a connection loop)."""
        ...

    def stop(self) -> None:
        """Signal the lifecycle task to shut down."""
        ...

    def health(self) -> dict[str, Any]:
        """Fields for /health: must include `connected: bool`, may include `status_text`."""
        ...


class Backend(Protocol):
    """A pluggable backend: prompt, tools, middleware, client, routes, UI."""

    name: str
    system_prompt: str
    # Branding and optional panels for the shared chat UI.
    ui: UiConfig
    # Assets served at `/assets/{name}`; an `index.html` here replaces the page. None if none.
    web_dir: Path | None

    def create_client(self) -> BackendClient:
        """Build this backend's client, loading its own env-driven config."""
        ...

    def build_tools(self, client: BackendClient) -> list[StructuredTool]:
        """The LangChain tools exposed to the LLM for this backend."""
        ...

    def build_middleware(self) -> list[Any]:
        """Agent middleware (e.g. reflection/self-critique hooks) for this backend."""
        ...

    def build_router(
        self,
        client: BackendClient,
        verify_password: Callable[[str | None], bool],
    ) -> APIRouter:
        """This backend's domain-specific FastAPI routes, mounted onto the app."""
        ...


class BaseBackend:
    """Optional base class defaulting web_dir, build_middleware() and build_router()."""

    web_dir: Path | None = None

    def build_middleware(self) -> list[Any]:
        return []

    def build_router(
        self,
        client: BackendClient,  # pylint: disable=unused-argument
        verify_password: Callable[[str | None], bool],  # pylint: disable=unused-argument
    ) -> APIRouter:
        return APIRouter()
