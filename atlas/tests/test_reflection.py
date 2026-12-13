"""Tests for the generic reflection mechanism."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from atlas.reflection import (
    REFLECTION_TAG,
    ReflectionContext,
    ReflectionRule,
    already_reflected,
    build_reflection_middleware,
    current_turn_messages,
    tool_called,
)


def _always(name: str, prompt: str) -> ReflectionRule:
    return ReflectionRule(name, lambda ctx: True, prompt)


def _run_hook(mw, messages):
    """Invoke the compiled middleware's after_model hook directly."""
    return mw.after_model({"messages": messages}, None)


def _reflection_msg() -> HumanMessage:
    return HumanMessage(content="check again", additional_kwargs={REFLECTION_TAG: True})


def test_one_pass_limit() -> None:
    mw = build_reflection_middleware([_always("always", "check again")])
    turn = [HumanMessage(content="question"), AIMessage(content="draft")]

    out = _run_hook(mw, turn)
    assert out is not None and out["jump_to"] == "model"
    injected = out["messages"][0]
    assert injected.content == "check again"
    assert injected.additional_kwargs.get(REFLECTION_TAG) is True

    # An always-matching rule must not fire twice in one turn.
    second = turn + [injected, AIMessage(content="revised draft")]
    assert _run_hook(mw, second) is None


def test_next_turn_can_reflect_again() -> None:
    mw = build_reflection_middleware([_always("always", "check again")])
    messages = [
        HumanMessage(content="first question"),
        AIMessage(content="draft"),
        _reflection_msg(),
        AIMessage(content="revised"),
        HumanMessage(content="second question"),
        AIMessage(content="another draft"),
    ]
    assert _run_hook(mw, messages) is not None


def test_first_matching_rule_wins() -> None:
    mw = build_reflection_middleware([
        ReflectionRule("never", lambda ctx: False, "never"),
        _always("first", "first prompt"),
        _always("second", "second prompt"),
    ])
    out = _run_hook(mw, [HumanMessage(content="q"), AIMessage(content="a")])
    assert out["messages"][0].content == "first prompt"


def test_no_rules_or_no_match_leaves_answer_alone() -> None:
    messages = [HumanMessage(content="q"), AIMessage(content="a")]
    assert _run_hook(build_reflection_middleware([]), messages) is None
    never = ReflectionRule("never", lambda ctx: False, "never")
    assert _run_hook(build_reflection_middleware([never]), messages) is None


def test_skips_tool_calls_and_empty_state() -> None:
    mw = build_reflection_middleware([_always("always", "check again")])
    pending = AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "c"}])
    assert _run_hook(mw, [HumanMessage(content="q"), pending]) is None
    assert _run_hook(mw, []) is None


def test_rule_sees_answer_request_and_turn() -> None:
    seen: list[ReflectionContext] = []

    def record(ctx: ReflectionContext) -> bool:
        seen.append(ctx)
        return False

    mw = build_reflection_middleware([ReflectionRule("record", record, "x")])
    _run_hook(mw, [
        HumanMessage(content="old question"),
        AIMessage(content="old answer"),
        HumanMessage(content="turn the pump on"),
        AIMessage(content="", tool_calls=[{"name": "set_pump", "args": {}, "id": "c"}]),
        ToolMessage(content="{}", name="set_pump", tool_call_id="c"),
        AIMessage(content="The pump is on."),
    ])
    ctx = seen[0]
    assert ctx.answer == "The pump is on."
    assert ctx.request == "turn the pump on"
    assert len(ctx.turn) == 4
    assert ctx.called({"set_pump"}) and not ctx.called({"other"})


def test_block_content_is_flattened_to_text() -> None:
    seen: list[ReflectionContext] = []

    def record(ctx: ReflectionContext) -> bool:
        seen.append(ctx)
        return False

    mw = build_reflection_middleware([ReflectionRule("record", record, "x")])
    _run_hook(mw, [
        HumanMessage(content=[{"type": "text", "text": "turn the pump on"}]),
        AIMessage(content=[
            {"type": "text", "text": "The pump "},
            {"type": "reasoning", "reasoning": "hidden"},
            {"type": "text", "text": "is on."},
        ]),
    ])
    assert seen[0].request == "turn the pump on"
    assert seen[0].answer == "The pump is on."


def test_turn_helpers() -> None:
    messages = [
        HumanMessage(content="q"),
        AIMessage(content="", tool_calls=[{"name": "a", "args": {}, "id": "1"}]),
        ToolMessage(content="{}", name="b", tool_call_id="2"),
        _reflection_msg(),
    ]
    turn = current_turn_messages(messages)
    assert turn[0].content == "q"  # the reflection message is not a turn boundary
    assert already_reflected(turn)
    assert not already_reflected(messages[:3])
    assert tool_called(turn, ["a"]) and tool_called(turn, ("b",))
    assert not tool_called(turn, {"c"})


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
