"""Environment-driven configuration for the sim-ops-ng backend."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _derive_ws_url(api_url: str) -> str:
    """Turn an http(s) API base URL into the matching /api/ws WebSocket URL."""
    base = api_url.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return f"{base}/api/ws"


@dataclass
class SimOpsNgConfig:
    sim_api_url: str = "http://127.0.0.1:9111"
    sim_ws_url: str = ""
    user_password: str = "user123"

    @classmethod
    def from_env(cls) -> "SimOpsNgConfig":
        # Defaults come from the dataclass fields so they live in one place.
        d = cls()
        sim_api_url = os.getenv("ATLAS_BACKEND_SIM_API_URL", d.sim_api_url)
        sim_ws_url = os.getenv("ATLAS_BACKEND_SIM_WS_URL") or _derive_ws_url(sim_api_url)
        return cls(
            sim_api_url=sim_api_url,
            sim_ws_url=sim_ws_url,
            user_password=os.getenv("ATLAS_BACKEND_USER_PASSWORD", d.user_password),
        )
