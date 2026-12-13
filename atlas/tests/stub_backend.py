"""A test-only backend with no external service, for the generic server tests."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from langchain_core.tools import StructuredTool

from atlas.backends.base import BaseBackend, UiConfig
from atlas.triggers import TriggerManager, build_trigger_router


class StubClient:
    def __init__(self, interval: float = 1.0):
        self.interval = interval
        self.running = False
        self.state: dict[str, Any] = {"ts": 0.0, "temperature_c": 20.0, "heater_on": False}
        self.triggers = TriggerManager(clock=lambda state: state["ts"])
        self._stop = asyncio.Event()

    async def run(self) -> None:
        self.running = True
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
                except TimeoutError:
                    self.state["ts"] += self.interval
                    self.triggers.evaluate(self.state)
        finally:
            self.running = False

    def stop(self) -> None:
        self._stop.set()

    def health(self) -> dict[str, Any]:
        return {"connected": self.running, "status_text": "stub running"}


class StubBackend(BaseBackend):
    name = "stub"
    system_prompt = "You are a test stub."
    ui = UiConfig(subtitle="Stub", features=("triggers",))

    def create_client(self) -> StubClient:
        return StubClient()

    def build_tools(self, client: StubClient) -> list[StructuredTool]:  # pylint: disable=unused-argument
        return []

    def build_router(
        self,
        client: StubClient,
        verify_password: Callable[[str | None], bool],
    ) -> APIRouter:
        router = APIRouter()

        @router.get("/api/state")
        async def state(x_atlas_password: str = Header(None)) -> JSONResponse:
            if not verify_password(x_atlas_password):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return JSONResponse(dict(client.state))

        router.include_router(build_trigger_router(client.triggers, verify_password))
        return router


BACKEND = StubBackend()
