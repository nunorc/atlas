"""Smoke tests for atlas.agent and atlas.config."""

from __future__ import annotations

import asyncio
from pathlib import Path

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool

import atlas.agent
from atlas import server
from atlas.agent import MAX_SESSIONS, Assistant, content_text
from atlas.config import Config
from atlas.backends.registry import get_backend


def test_import_agent_module() -> None:
    assert hasattr(atlas.agent, "Assistant")
    assert atlas.agent.Assistant is Assistant


def test_config_defaults() -> None:
    config = Config()
    assert config.llm_provider == "openrouter"
    assert config.backend == "sim-ops-ng"
    assert config.port == 9141


def _fake_config() -> Config:
    return Config(openrouter_api_key="test-key-not-real")


class _FakeBackend:
    name = "fake"
    system_prompt = "You are a fake test backend."
    web_dir = Path(".")

    def build_tools(self, client):  # pylint: disable=unused-argument
        return []

    def build_middleware(self):
        return []


def test_assistant_construction_with_fake_backend() -> None:
    config = _fake_config()
    assistant = Assistant(config, _FakeBackend(), client=None)
    assert assistant.agent is not None
    assert not assistant._histories  # pylint: disable=protected-access


def test_unknown_backend_raises() -> None:
    try:
        get_backend("no-such-backend")
    except ValueError:
        return
    raise AssertionError("expected ValueError for an unknown backend")


class _FakeAgent:
    async def ainvoke(self, _inputs):
        return {"messages": [AIMessage(content="ok")]}


def test_session_histories_are_lru_capped() -> None:
    assistant = Assistant(_fake_config(), _FakeBackend(), client=None)
    assistant.agent = _FakeAgent()

    async def run():
        for i in range(MAX_SESSIONS + 5):
            await assistant.chat("hi", session_id=f"s{i}")
        await assistant.chat("again", session_id="s5")  # refresh an old session

    asyncio.run(run())
    sessions = list(assistant._histories)  # pylint: disable=protected-access
    assert len(sessions) == MAX_SESSIONS
    assert "s0" not in sessions and sessions[-1] == "s5"


def test_content_text_flattens_blocks() -> None:
    assert content_text("plain") == "plain"
    assert content_text(None) == "" and content_text([]) == ""
    blocks = [
        {"type": "reasoning", "reasoning": "hidden"},
        {"type": "text", "text": "Battery "},
        "DoD is ",
        {"type": "text", "text": "12%."},
    ]
    assert content_text(blocks) == "Battery DoD is 12%."


class _BlockAgent:
    async def ainvoke(self, _inputs):
        return {"messages": [AIMessage(content=[{"type": "text", "text": "block reply"}])]}


def test_block_content_reply_is_stored_as_text() -> None:
    assistant = Assistant(_fake_config(), _FakeBackend(), client=None)
    assistant.agent = _BlockAgent()
    assert asyncio.run(assistant.chat("hi", session_id="b")) == "block reply"
    history = assistant._histories["b"]  # pylint: disable=protected-access
    assert history[-1].content == "block reply"


class _SlowEchoAgent:
    """Replies with how many messages it was given, after yielding to the loop."""

    async def ainvoke(self, inputs):
        await asyncio.sleep(0.01)
        return {"messages": [AIMessage(content=str(len(inputs["messages"])))]}


def test_concurrent_turns_on_one_session_keep_both() -> None:
    assistant = Assistant(_fake_config(), _FakeBackend(), client=None)
    assistant.agent = _SlowEchoAgent()

    async def run():
        return await asyncio.gather(
            assistant.chat("one", session_id="c"), assistant.chat("two", session_id="c")
        )

    replies = asyncio.run(run())
    # Serialised: the second turn sees the first one's question and answer.
    assert sorted(replies) == ["1", "3"]
    assert not assistant._locks  # pylint: disable=protected-access
    history = assistant._histories["c"]  # pylint: disable=protected-access
    assert [m.content for m in history[::2]] == ["one", "two"]


def test_session_lock_survives_eviction_while_queued() -> None:
    # Evicting a session with queued turns neither breaks them nor leaks its lock.
    assistant = Assistant(_fake_config(), _FakeBackend(), client=None)
    assistant.agent = _SlowEchoAgent()

    async def run():
        first = asyncio.create_task(assistant.chat("one", session_id="q"))
        second = asyncio.create_task(assistant.chat("two", session_id="q"))
        await asyncio.sleep(0)
        # Evict "q" by filling the session map, while both turns are in flight.
        for i in range(MAX_SESSIONS + 1):
            await assistant.chat("x", session_id=f"other{i}")
        third = asyncio.create_task(assistant.chat("three", session_id="q"))
        return await asyncio.gather(first, second, third)

    asyncio.run(run())
    assert not assistant._locks  # pylint: disable=protected-access


class _ToolCallingFakeModel(GenericFakeChatModel):
    """Replays scripted messages; tools are accepted and ignored."""

    def bind_tools(self, tools, **kwargs):  # pylint: disable=unused-argument
        return self


class _RaisingToolBackend(_FakeBackend):
    def build_tools(self, client):  # pylint: disable=unused-argument
        async def broken() -> str:
            """Always fails."""
            raise KeyError("boom")

        return [StructuredTool.from_function(coroutine=broken, name="broken")]


def test_tool_exception_is_returned_to_the_model() -> None:
    # A raising tool must not abort the turn; the model sees an error result instead.
    model = _ToolCallingFakeModel(messages=iter([
        AIMessage(content="", tool_calls=[{"name": "broken", "args": {}, "id": "call-1"}]),
        AIMessage(content="The tool failed."),
    ]))
    original = atlas.agent.build_llm
    atlas.agent.build_llm = lambda config: model
    try:
        assistant = Assistant(_fake_config(), _RaisingToolBackend(), client=None)
    finally:
        atlas.agent.build_llm = original
    result = asyncio.run(assistant.agent.ainvoke({"messages": [("user", "go")]}))
    tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1 and tool_msgs[0].status == "error"
    assert "Tool broken failed: KeyError" in tool_msgs[0].content
    assert result["messages"][-1].content == "The tool failed."


def test_verify_password() -> None:
    server.app.state.config = Config(password="s3cret")
    server.app.state.password_throttle = server.PasswordThrottle()
    verify = server._verify_password  # pylint: disable=protected-access
    assert verify("s3cret")
    assert not verify("wrong")
    assert not verify(None) and not verify("")
    # Non-ASCII input must be rejected, not raise TypeError (-> HTTP 500).
    assert not verify("pässwörd")


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
