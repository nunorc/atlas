"""LLM provider factory: openrouter, ollama or opencode, all via ChatOpenAI."""

from __future__ import annotations

from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from .config import Config

SUPPORTED_PROVIDERS = ("openrouter", "ollama", "opencode")

# Used when ATLAS_LLM_MODEL is unset. Providers missing here require it.
_DEFAULT_MODELS = {"openrouter": "anthropic/claude-haiku-4.5"}

_MODEL_EXAMPLES = {"ollama": "qwen3:8b", "opencode": "qwen3-coder"}


def _provider(config: Config) -> str:
    provider = config.llm_provider.lower()
    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported ATLAS_LLM_PROVIDER {config.llm_provider!r} "
            f"(supported: {', '.join(SUPPORTED_PROVIDERS)})"
        )
    return provider


def resolve_model(config: Config) -> str:
    """The model id to use: ``ATLAS_LLM_MODEL``, else the provider's default."""
    provider = _provider(config)
    model = config.llm_model or _DEFAULT_MODELS.get(provider, "")
    if not model:
        raise RuntimeError(
            f"ATLAS_LLM_MODEL is required for the {provider} provider "
            f"(e.g. {_MODEL_EXAMPLES[provider]})."
        )
    return model


def build_llm(config: Config) -> ChatOpenAI:
    provider = _provider(config)
    model = resolve_model(config)

    if provider == "openrouter":
        if not config.openrouter_api_key:
            raise RuntimeError(
                "OPENROUTER_API_KEY is not set (required for the openrouter provider)."
            )
        base_url, api_key = config.openrouter_base_url, config.openrouter_api_key
    elif provider == "ollama":
        # Ollama ignores the key, but the OpenAI client refuses an empty one.
        base_url, api_key = config.ollama_base_url, "ollama"
    else:  # opencode
        if not config.opencode_api_key:
            raise RuntimeError(
                "OPENCODE_API_KEY is not set (required for the opencode provider)."
            )
        base_url, api_key = config.opencode_base_url, config.opencode_api_key

    return ChatOpenAI(
        model=model, base_url=base_url, api_key=SecretStr(api_key), temperature=0
    )
