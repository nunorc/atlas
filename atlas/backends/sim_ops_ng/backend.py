"""Assembles the sim-ops-ng `Backend` singleton for the backend registry."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter
from langchain_core.tools import StructuredTool

from atlas.backends.base import UiConfig

from .client import SimOpsNgClient
from .config import SimOpsNgConfig
from .middleware import build_reflection_middleware
from .prompt import SYSTEM_PROMPT
from .routes import build_router
from .tools import build_tools


class SimOpsNgBackend:
    name = "sim-ops-ng"
    system_prompt = SYSTEM_PROMPT
    ui = UiConfig(
        title="ATLAS",
        subtitle="Sim-Ops-Ng · Spacecraft Operator Assistant",
        login_title="ATLAS · Operator Assistant",
        login_text="Enter the password to access the Sim-Ops-Ng AI assistant.",
        welcome=(
            "ATLAS online. Ask me about the spacecraft state or tell me to send a "
            "telecommand."
        ),
        placeholder="Ask about telemetry or issue a command… e.g. 'set AOCS mode to SUN'",
        background="assets/cover-dark.jpg",
        features=("triggers",),
        extensions=("extension.js",),
    )
    # Background image and telemetry re-auth extension.
    web_dir = Path(__file__).resolve().parent / "web"

    def create_client(self) -> SimOpsNgClient:
        config = SimOpsNgConfig.from_env()
        return SimOpsNgClient(config.sim_ws_url, config.sim_api_url, config.user_password)

    def build_tools(self, client: SimOpsNgClient) -> list[StructuredTool]:
        return build_tools(client)

    def build_middleware(self) -> list[Any]:
        return [build_reflection_middleware()]

    def build_router(
        self, client: SimOpsNgClient, verify_password: Callable[[str | None], bool]
    ) -> APIRouter:
        return build_router(client, verify_password)


BACKEND = SimOpsNgBackend()
