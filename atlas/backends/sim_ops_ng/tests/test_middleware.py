"""Unit tests for the sim-ops-ng reflection middleware helpers."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from atlas.backends.sim_ops_ng.middleware import (
    ALREADY_STATE_PROMPT,
    FABRICATED_ACK_PROMPT,
    build_reflection_middleware,
    claims_telecommand_ack,
    contradicts_request,
    declined_as_already,
    made_past_claim,
    verified_this_turn,
)
from atlas.reflection import REFLECTION_TAG, already_reflected, current_turn_messages


def _ai_tool_call(name: str, args: dict | None = None) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args or {}, "id": f"call_{name}"}],
    )


def _reflection_msg() -> HumanMessage:
    return HumanMessage(content="verify please", additional_kwargs={REFLECTION_TAG: True})


def test_made_past_claim() -> None:
    assert made_past_claim("The camera was not turned on during this pass.")
    assert made_past_claim("No command was sent last pass.")
    assert made_past_claim("The array was already disabled earlier.")
    # Present-state / non-claims should not trigger.
    assert not made_past_claim("The battery DoD is 42%.")
    assert not made_past_claim("Sending the camera power-on command now.")
    # Present-tense negations are status reports, not claims about the past.
    assert not made_past_claim("The uplink carrier is not enabled, so I cannot send it.")
    assert not made_past_claim("The S-band receiver is not powered.")
    assert made_past_claim("The camera has not been commanded this pass.")


def test_current_turn_boundary_ignores_reflection_tag() -> None:
    msgs = [
        HumanMessage(content="prior question"),
        AIMessage(content="prior answer"),
        HumanMessage(content="was the camera on?"),  # the real current turn
        AIMessage(content="It was not turned on."),
        _reflection_msg(),  # injected, must NOT reset the boundary
        AIMessage(content="Actually yes, TC_PL_011 was sent."),
    ]
    turn = current_turn_messages(msgs)
    # Turn should start at "was the camera on?", i.e. 4 messages, not restart at reflection.
    assert len(turn) == 4
    assert turn[0].content == "was the camera on?"


def test_already_reflected() -> None:
    turn_before = [HumanMessage(content="q"), AIMessage(content="draft")]
    assert not already_reflected(turn_before)
    turn_after = turn_before + [_reflection_msg(), AIMessage(content="fixed")]
    assert already_reflected(turn_after)


def test_verified_this_turn_detects_tools() -> None:
    assert verified_this_turn([_ai_tool_call("get_packet_history")])
    assert verified_this_turn([_ai_tool_call("get_passes")])
    assert verified_this_turn([_ai_tool_call("send_telecommand")])
    assert verified_this_turn(
        [ToolMessage(content="{}", name="get_packet_history", tool_call_id="x")]
    )
    # A read that does not establish history should not count as verification.
    assert not verified_this_turn([_ai_tool_call("get_telemetry")])


def test_claims_telecommand_ack() -> None:
    assert claims_telecommand_ack(
        "TC_DHS_021: Release: successful, Accept: successful, Execution: successful"
    )
    assert claims_telecommand_ack("Release: successful, Execution: failed")
    assert claims_telecommand_ack("raw status g:REL g:ACC g:EXE")  # leaked raw form
    # Not an ack report.
    assert not claims_telecommand_ack("The onboard memory is at 40%, not full.")
    assert not claims_telecommand_ack("I will execute the dump if memory fills up.")


def test_declined_as_already() -> None:
    assert declined_as_already("The memory dump is already enabled, no need to send it.")
    assert declined_as_already("GNSS is already on; nothing to do.")
    assert not declined_as_already("Enabling the memory dump now.")
    # "already" alone (past-event sense) is no longer a current-state decline.
    assert not declined_as_already("That was already sent last pass.")


def test_contradicts_request() -> None:
    # Declining a disable because it's "already enabled" is a direction contradiction.
    assert contradicts_request("disable memory dump", "already enabled")
    assert contradicts_request("turn off the camera", "the camera is already on")
    assert contradicts_request("enable the dump", "it is already disabled")
    # Same-direction declines are NOT contradictions.
    assert not contradicts_request("enable memory dump", "already enabled")
    assert not contradicts_request("disable memory dump", "already disabled")
    # No clear request direction, or no polarity in the decline -> no contradiction.
    assert not contradicts_request("what is the memory state?", "already enabled")
    assert not contradicts_request("disable memory dump", "nothing to do")
    # "deactivate" contains "activate": must still read as a disable request.
    assert contradicts_request("deactivate ranging", "Ranging is already active.")
    assert not contradicts_request("deactivate ranging", "Ranging is already inactive.")
    # "already on" must not match inside "already ongoing".
    assert not contradicts_request("turn off the dump", "the dump is already ongoing")


def _run_hook(mw, messages):
    """Invoke the compiled middleware's after_model hook directly."""
    return mw.after_model({"messages": messages}, None)


def test_hook_reflects_on_unverified_past_claim() -> None:
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="was the camera turned on this pass?"),
        AIMessage(content="No, the camera was not turned on this pass."),
    ]
    out = _run_hook(mw, messages)
    assert out is not None and out["jump_to"] == "model"
    injected = out["messages"][0]
    assert injected.additional_kwargs.get(REFLECTION_TAG) is True


def test_hook_skips_when_verified() -> None:
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="was the camera turned on this pass?"),
        _ai_tool_call("get_packet_history"),
        ToolMessage(content="{}", name="get_packet_history", tool_call_id="call_x"),
        AIMessage(content="Yes, TC_PL_011 was sent; the camera was turned on."),
    ]
    assert _run_hook(mw, messages) is None


def test_hook_catches_fabricated_ack() -> None:
    # The reported bug: an ack summary with no send_telecommand call this turn.
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="check memory usage, if full enable memory dump"),
        _ai_tool_call("get_telemetry"),
        ToolMessage(content='{"dhs_mem_usage": 40}', name="get_telemetry", tool_call_id="c"),
        AIMessage(
            content="TC_DHS_021 memory dump enabled: Release: successful, "
            "Accept: successful, Execution: successful"
        ),
    ]
    out = _run_hook(mw, messages)
    assert out is not None and out["jump_to"] == "model"
    assert out["messages"][0].content == FABRICATED_ACK_PROMPT


def test_hook_keeps_real_ack() -> None:
    # A genuine ack: send_telecommand actually ran this turn, so no reflection.
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="enable memory dump"),
        _ai_tool_call("send_telecommand"),
        ToolMessage(content='{"status": "g:REL g:ACC g:EXE"}', name="send_telecommand",
                    tool_call_id="c"),
        AIMessage(content="TC_DHS_021: Release: successful, Accept: successful, "
                  "Execution: successful"),
    ]
    assert _run_hook(mw, messages) is None


def test_hook_keeps_recorded_trigger_ack() -> None:
    # Relaying a fired trigger's recorded ack is not fabrication.
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="did my memory trigger fire?"),
        _ai_tool_call("list_event_triggers"),
        ToolMessage(
            content='{"recent_events": [{"action": "TC_DHS_022 dhs_mem_dump_enabled=false", '
            '"ack": "Release: successful, Accept: successful, Execution: successful"}]}',
            name="list_event_triggers",
            tool_call_id="c",
        ),
        AIMessage(content="Yes, it fired and sent TC_DHS_022. Release: successful, "
                  "Accept: successful, Execution: successful."),
    ]
    assert _run_hook(mw, messages) is None


def test_hook_keeps_recorded_tc_history_ack() -> None:
    # Reporting the last command's ack from tc_history is not fabrication either.
    for section in ("tc_history", "history", " TC_History "):
        mw = build_reflection_middleware()
        messages = [
            HumanMessage(content="what was the ack of the last command?"),
            _ai_tool_call("get_telemetry", {"section": section}),
            ToolMessage(
                content='{"tc_history": [{"command": "TC_AOCS_001", '
                '"status": "g:REL g:ACC g:EXE"}]}',
                name="get_telemetry",
                tool_call_id="c",
            ),
            AIMessage(content="TC_AOCS_001 (sent earlier): Release: successful, "
                      "Accept: successful, Execution: successful."),
        ]
        assert _run_hook(mw, messages) is None, section


def test_reading_command_records_verifies_past_claims() -> None:
    # Reading tc_history or trigger events verifies a past claim; a plain snapshot doesn't.
    tc_history = [_ai_tool_call("get_telemetry", {"section": "tc_history"})]
    triggers = [_ai_tool_call("list_event_triggers")]
    snapshot = [_ai_tool_call("get_telemetry")]
    assert verified_this_turn([HumanMessage(content="q"), *tc_history])
    assert verified_this_turn([HumanMessage(content="q"), *triggers])
    assert not verified_this_turn([HumanMessage(content="q"), *snapshot])


def test_hook_full_snapshot_does_not_exempt_fabricated_ack() -> None:
    # A plain get_telemetry read must not switch the guard off.
    for args in ({}, {"section": "dhs"}):
        mw = build_reflection_middleware()
        messages = [
            HumanMessage(content="if memory is above 90%, enable the memory dump"),
            _ai_tool_call("get_telemetry", args),
            ToolMessage(content='{"dhs_memory": 40}', name="get_telemetry", tool_call_id="c"),
            AIMessage(content="TC_DHS_021: Release: successful, Accept: successful, "
                      "Execution: successful"),
        ]
        out = _run_hook(mw, messages)
        assert out is not None and out["messages"][0].content == FABRICATED_ACK_PROMPT, args


def test_fabricated_ack_prompt_never_leads_with_resend() -> None:
    # The prompt's first option must be "keep it, don't re-send".
    prompt = FABRICATED_ACK_PROMPT
    assert "RECORDED" in prompt and "Do NOT send the command again" in prompt
    assert prompt.index("1. If you are relaying") < prompt.index("2. If the operator asked")


def test_hook_catches_already_state_decline_from_memory() -> None:
    # The reported bug: refuses to enable, claiming already enabled, without a fresh read.
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="enable the memory dump"),
        AIMessage(content="The memory dump is already enabled, so no command is needed."),
    ]
    out = _run_hook(mw, messages)
    assert out is not None and out["jump_to"] == "model"
    assert out["messages"][0].content == ALREADY_STATE_PROMPT


def test_hook_keeps_already_state_with_fresh_telemetry() -> None:
    # If it actually read fresh telemetry this turn, trust the "already" conclusion.
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="enable the memory dump"),
        _ai_tool_call("get_telemetry"),
        ToolMessage(content='{"dhs_mem_dump_enabled": true}', name="get_telemetry",
                    tool_call_id="c"),
        AIMessage(content="Confirmed from telemetry: the dump is already enabled."),
    ]
    assert _run_hook(mw, messages) is None


def test_hook_catches_direction_confusion_despite_fresh_telemetry() -> None:
    # Asked to DISABLE, saw enabled, declined as "already enabled": backwards.
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="disable memory dump"),
        _ai_tool_call("get_telemetry"),
        ToolMessage(content='{"dhs_mem_dump_enabled": true}', name="get_telemetry",
                    tool_call_id="c"),
        AIMessage(content="Memory dump is already enabled (dhs_mem_dump_enabled = true). "
                  "No command was sent because the control is already in the requested state."),
    ]
    out = _run_hook(mw, messages)
    assert out is not None and out["jump_to"] == "model"
    assert out["messages"][0].content == ALREADY_STATE_PROMPT


def test_hook_skips_trivial_answer() -> None:
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="what is the battery DoD?"),
        AIMessage(content="The battery DoD is 42%."),
    ]
    assert _run_hook(mw, messages) is None


def test_hook_skips_when_model_still_calling_tools() -> None:
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="was the camera turned on this pass?"),
        _ai_tool_call("get_packet_history"),  # pending tool call, not a final answer
    ]
    assert _run_hook(mw, messages) is None


def test_hook_bounded_to_one_pass() -> None:
    mw = build_reflection_middleware()
    messages = [
        HumanMessage(content="was the camera turned on this pass?"),
        AIMessage(content="No, it was not turned on."),
        _reflection_msg(),  # already reflected once
        AIMessage(content="Still, it was not turned on."),
    ]
    assert _run_hook(mw, messages) is None


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
