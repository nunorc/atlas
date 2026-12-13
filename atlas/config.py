"""Environment-driven configuration for the ATLAS assistant."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass
class Config:  # pylint: disable=too-many-instance-attributes
    # LLM
    llm_provider: str = "openrouter"
    # Empty = the provider's default model (see atlas/llm.py); ollama/opencode require one.
    llm_model: str = ""
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    ollama_base_url: str = "http://localhost:11434/v1"
    opencode_api_key: str = ""
    opencode_base_url: str = "https://opencode.ai/zen/v1"

    # Which backend to talk to (see atlas/backends/registry.py).
    backend: str = "sim-ops-ng"

    # Password gating access to the ATLAS web UI, chat and data endpoints.
    password: str = "atlas"

    # ATLAS web server
    host: str = "0.0.0.0"
    port: int = 9141

    @classmethod
    def from_env(cls) -> "Config":
        # Defaults come from the dataclass fields so they live in one place.
        d = cls()
        return cls(
            llm_provider=os.getenv("ATLAS_LLM_PROVIDER", d.llm_provider),
            llm_model=os.getenv("ATLAS_LLM_MODEL", d.llm_model),
            openrouter_api_key=os.getenv("OPENROUTER_API_KEY", d.openrouter_api_key),
            openrouter_base_url=os.getenv("OPENROUTER_BASE_URL", d.openrouter_base_url),
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", d.ollama_base_url),
            opencode_api_key=os.getenv("OPENCODE_API_KEY", d.opencode_api_key),
            opencode_base_url=os.getenv("OPENCODE_BASE_URL", d.opencode_base_url),
            backend=os.getenv("ATLAS_BACKEND", d.backend),
            password=os.getenv("ATLAS_PASSWORD", d.password),
            host=os.getenv("ATLAS_HOST", d.host),
            port=int(os.getenv("ATLAS_PORT", str(d.port))),
        )
