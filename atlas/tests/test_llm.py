"""Tests for the LLM provider factory."""

from __future__ import annotations

from langchain_openai import ChatOpenAI

from atlas.config import Config
from atlas.llm import build_llm, resolve_model


def _expect(exc_type, fn, *args) -> str:
    try:
        fn(*args)
    except exc_type as exc:
        return str(exc)
    raise AssertionError(f"expected {exc_type.__name__}")


def _api_key(llm: ChatOpenAI) -> str:
    # pydantic field: pylint infers FieldInfo rather than SecretStr.
    return llm.openai_api_key.get_secret_value()  # pylint: disable=no-member


def test_openrouter_default_model() -> None:
    llm = build_llm(Config(openrouter_api_key="k"))
    assert isinstance(llm, ChatOpenAI)
    assert llm.model_name == "anthropic/claude-haiku-4.5"
    assert llm.openai_api_base == "https://openrouter.ai/api/v1"
    assert _api_key(llm) == "k"


def test_openrouter_requires_key() -> None:
    assert "OPENROUTER_API_KEY" in _expect(RuntimeError, build_llm, Config())


def test_ollama_needs_no_key() -> None:
    llm = build_llm(Config(llm_provider="ollama", llm_model="qwen3:8b"))
    assert llm.model_name == "qwen3:8b"
    assert llm.openai_api_base == "http://localhost:11434/v1"


def test_ollama_custom_base_url() -> None:
    config = Config(
        llm_provider="Ollama", llm_model="m", ollama_base_url="http://host:11434/v1"
    )
    assert build_llm(config).openai_api_base == "http://host:11434/v1"


def test_opencode() -> None:
    config = Config(llm_provider="opencode", llm_model="qwen3-coder", opencode_api_key="z")
    llm = build_llm(config)
    assert llm.model_name == "qwen3-coder"
    assert llm.openai_api_base == "https://opencode.ai/zen/v1"
    assert _api_key(llm) == "z"


def test_opencode_requires_key() -> None:
    config = Config(llm_provider="opencode", llm_model="qwen3-coder")
    assert "OPENCODE_API_KEY" in _expect(RuntimeError, build_llm, config)


def test_model_required_without_default() -> None:
    for provider in ("ollama", "opencode"):
        config = Config(llm_provider=provider, opencode_api_key="z")
        assert "ATLAS_LLM_MODEL" in _expect(RuntimeError, resolve_model, config)
        assert "ATLAS_LLM_MODEL" in _expect(RuntimeError, build_llm, config)


def test_explicit_model_overrides_default() -> None:
    assert resolve_model(Config(llm_model="openai/gpt-4o-mini")) == "openai/gpt-4o-mini"


def test_unknown_provider() -> None:
    msg = _expect(ValueError, build_llm, Config(llm_provider="nope"))
    assert "ollama" in msg and "opencode" in msg


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
