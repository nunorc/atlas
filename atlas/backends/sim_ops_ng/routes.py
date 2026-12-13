"""FastAPI routes specific to the sim-ops-ng backend."""

from __future__ import annotations

import logging
from typing import Callable

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from atlas.triggers import build_trigger_router

from .client import SimOpsNgClient

logger = logging.getLogger("atlas.backends.sim_ops_ng.routes")


class TelemetryPasswordRequest(BaseModel):
    password: str


def build_router(
    client: SimOpsNgClient, verify_password: Callable[[str | None], bool]
) -> APIRouter:
    router = APIRouter()

    @router.post("/telemetry-password")
    async def telemetry_password(
        req: TelemetryPasswordRequest, x_atlas_password: str = Header(None)
    ) -> JSONResponse:
        """Update the telemetry password; applies on next reconnect, not persisted."""
        if not verify_password(x_atlas_password):
            return JSONResponse({"ok": False}, status_code=401)
        password = req.password.strip()
        if not password:
            return JSONResponse(
                {"ok": False, "error": "Password cannot be empty"}, status_code=400
            )
        client.set_password(password)
        logger.info("Telemetry password updated; reconnecting with new credentials")
        return JSONResponse({"ok": True})

    @router.get("/api/telemetry")
    async def telemetry(
        section: str | None = None, x_atlas_password: str = Header(None)
    ) -> JSONResponse:
        """The live snapshot, including `tc_history`. Gated by the access password."""
        if not verify_password(x_atlas_password):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse(client.snapshot(section))

    router.include_router(build_trigger_router(client.triggers, verify_password))

    return router
