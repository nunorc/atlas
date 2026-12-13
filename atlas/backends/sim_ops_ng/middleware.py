"""Sim-Ops-Ng reflection rules: fabricated acks, wrong declines, unverified past claims."""

from __future__ import annotations

import re
from functools import lru_cache

from langchain_core.messages import AIMessage

from atlas.reflection import (
    ReflectionContext,
    ReflectionRule,
    build_reflection_middleware as _build_reflection_middleware,
    tool_called,
)

# Past-tense claims only ("is not enabled" is routine status); false positives are cheap.
PAST_CLAIM_PHRASES: tuple[str, ...] = (
    "was not", "wasn't", "was never", "were not", "weren't", "did not", "didn't", "never",
    "has not been", "hasn't been", "have not been", "haven't been", "had not", "hadn't",
    "no command was", "not sent", "not commanded",
    "was sent", "was turned on", "was powered", "was enabled", "was commanded",
    "was activated", "last pass", "previous pass", "earlier",
)

# Phrases declining a requested change as "already in that state".
ALREADY_STATE_PHRASES: tuple[str, ...] = (
    "already enabled", "already disabled", "already on", "already off",
    "already active", "already inactive", "already set", "already in",
    "already nominal", "already safe", "already the case", "already running",
    "no change needed", "no need to", "nothing to do", "no action needed",
)

# Request direction phrases, multi-word only, matched at a word start ("deactivate" != "activate").
ENABLE_REQUEST_PHRASES: tuple[str, ...] = (
    "enable", "turn on", "switch on", "activate", "power on",
)
DISABLE_REQUEST_PHRASES: tuple[str, ...] = (
    "disable", "turn off", "switch off", "deactivate", "power off",
)

# Polarity of an "already ..." decline: the state ATLAS believes the control is in.
ENABLED_ALREADY_PHRASES: tuple[str, ...] = (
    "already enabled", "already on", "already active", "already running",
)
DISABLED_ALREADY_PHRASES: tuple[str, ...] = (
    "already disabled", "already off", "already inactive",
)

SEND_TOOL = "send_telecommand"
TELEMETRY_TOOL = "get_telemetry"
TRIGGER_LIST_TOOL = "list_event_triggers"
# get_telemetry sections that return the recorded tc_history (see client.snapshot).
TC_HISTORY_SECTIONS = frozenset({"tc_history", "history"})

# Tools whose result verifies a claim this turn, so no reflection is needed.
VERIFY_TOOLS = frozenset({"get_packet_history", "get_passes", SEND_TOOL})

REFLECTION_PROMPT = (
    "Before you finalize: your draft answer above makes a claim about a past event or a "
    "telecommand (whether something was or wasn't commanded / turned on, or what happened "
    "on a previous pass). Do NOT rely on memory for this; verify it against the actual "
    "records first:\n"
    '- get_packet_history(packet_type="tc") to check whether a command was actually sent '
    'and when (or packet_type="tm" for past telemetry state);\n'
    "- get_passes to resolve and bound the relevant pass;\n"
    '- the live tc_history via get_telemetry(section="tc_history").\n'
    "If the records contradict your draft, correct it and state what actually happened "
    "(with the command id / timestamp). If a tool this turn already confirmed the claim, "
    "keep your answer. Never invent commands or events."
)

# Option 1 (a recorded ack) comes first so a truthful relay isn't re-sent.
FABRICATED_ACK_PROMPT = (
    "Stop: your draft reports a telecommand acknowledgement (Release / Accept / Execution), "
    "but you did NOT call send_telecommand in this turn. Do exactly one of:\n"
    "1. If you are relaying an acknowledgement that is already RECORDED and appears in a tool "
    "result from this turn (a command's entry in tc_history, or a fired trigger's event from "
    "list_event_triggers), keep it, but say plainly where it comes from (which command, and "
    "that it was sent earlier / by which trigger). Do NOT send the command again: re-sending "
    "to report or refresh an acknowledgement would run it a second time.\n"
    "2. If the operator asked for a command now and its conditions ARE met, call "
    "send_telecommand and report the real acknowledgement it returns (translate the g/w/r "
    "status yourself).\n"
    "3. Otherwise (the condition wasn't met, a prerequisite like uplink readiness / a running "
    "sim is missing, or nothing needed doing), tell the operator plainly that NO command was "
    "sent and why.\n"
    "Never fabricate a Release/Accept/Execution result for a command that was not sent."
)

ALREADY_STATE_PROMPT = (
    "Before you finalize: you're declining an explicitly requested state change because you "
    "believe the control is ALREADY in that state. Re-check this carefully; it is a common "
    "error to read the current value but compare it against the wrong direction.\n"
    "Compare the current value against the SPECIFIC action the operator requested: a control "
    "being enabled/on/true satisfies ONLY a request to enable/turn on; a request to DISABLE / "
    "turn off is satisfied ONLY when the value is disabled/off/false (and vice versa). So if the "
    "operator asked to disable and telemetry shows it enabled, they do NOT match, so you must send "
    "the disable command.\n"
    "Read the actual current value with a FRESH get_telemetry this turn (never rely on memory of "
    "earlier commands; the value may have been toggled since). If it is NOT already in the "
    "requested state, send the command (these config commands are idempotent, so re-sending is "
    "safe). Only keep your answer if current telemetry truly confirms it already holds in the "
    "requested direction, and then say you confirmed it from live telemetry."
)


@lru_cache(maxsize=None)
def _phrase_pattern(phrases: tuple[str, ...], whole_word: bool) -> re.Pattern[str]:
    """One regex matching any phrase at a word boundary."""
    end = r"(?![a-z])" if whole_word else ""
    alternatives = "|".join(re.escape(p) for p in phrases)
    return re.compile(rf"(?<![a-z])(?:{alternatives}){end}")


def _mentions(text: str, phrases: tuple[str, ...], whole_word: bool = True) -> bool:
    return _phrase_pattern(phrases, whole_word).search(text.lower()) is not None


def made_past_claim(text: str) -> bool:
    """Whether an answer asserts something about a past event/command worth verifying."""
    return _mentions(text, PAST_CLAIM_PHRASES)


def declined_as_already(text: str) -> bool:
    """Whether ATLAS is skipping a command because it thinks the state already matches."""
    return _mentions(text, ALREADY_STATE_PHRASES)


def _request_direction(text: str) -> str | None:
    """The direction of an explicit state-change request: 'enable', 'disable', or None."""
    enable = _mentions(text, ENABLE_REQUEST_PHRASES, whole_word=False)
    disable = _mentions(text, DISABLE_REQUEST_PHRASES, whole_word=False)
    if enable == disable:  # neither, or an ambiguous mix of both
        return None
    return "enable" if enable else "disable"


def _decline_polarity(text: str) -> str | None:
    """The state an 'already ...' decline claims the control holds: 'enabled'/'disabled'/None."""
    enabled = _mentions(text, ENABLED_ALREADY_PHRASES)
    disabled = _mentions(text, DISABLED_ALREADY_PHRASES)
    if enabled == disabled:  # neither, or a self-contradictory mix
        return None
    return "enabled" if enabled else "disabled"


def contradicts_request(request_text: str, answer: str) -> bool:
    """True when the decline's polarity is the opposite of what was requested."""
    d, p = _request_direction(request_text), _decline_polarity(answer)
    return (d == "disable" and p == "enabled") or (d == "enable" and p == "disabled")


def claims_telecommand_ack(text: str) -> bool:
    """Whether an answer reports a telecommand acknowledgement."""
    low = text.lower()
    if "execution:" in low and ("release:" in low or "accept:" in low):
        return True
    return any(tag in low for tag in ("g:rel", "w:rel", "r:rel"))


def verified_this_turn(turn_msgs: list) -> bool:
    """True if this turn already consulted a fact-establishing tool."""
    return tool_called(turn_msgs, VERIFY_TOOLS) or read_recorded_acks(turn_msgs)


def read_recorded_acks(turn_msgs: list) -> bool:
    """Whether this turn deliberately read previously recorded acks."""
    for m in turn_msgs:
        if not isinstance(m, AIMessage):
            continue
        for call in m.tool_calls or []:
            name = call.get("name")
            if name == TRIGGER_LIST_TOOL:
                return True
            if name == TELEMETRY_TOOL:
                section = str((call.get("args") or {}).get("section") or "").strip().lower()
                if section in TC_HISTORY_SECTIONS:
                    return True
    return False


def _fabricated_ack(ctx: ReflectionContext) -> bool:
    return (
        claims_telecommand_ack(ctx.answer)
        and not ctx.called({SEND_TOOL})
        and not read_recorded_acks(ctx.turn)
    )


def _wrongly_declined(ctx: ReflectionContext) -> bool:
    # Declined as "already" with the opposite direction, or without fresh telemetry this turn.
    return declined_as_already(ctx.answer) and (
        contradicts_request(ctx.request, ctx.answer)
        or not ctx.called({SEND_TOOL, TELEMETRY_TOOL})
    )


def _unverified_past_claim(ctx: ReflectionContext) -> bool:
    return made_past_claim(ctx.answer) and not verified_this_turn(ctx.turn)


# Priority order matters: the first matching rule wins.
RULES: tuple[ReflectionRule, ...] = (
    ReflectionRule("fabricated_ack", _fabricated_ack, FABRICATED_ACK_PROMPT),
    ReflectionRule("already_in_state", _wrongly_declined, ALREADY_STATE_PROMPT),
    ReflectionRule("unverified_past_claim", _unverified_past_claim, REFLECTION_PROMPT),
)


def build_reflection_middleware():
    """Build the reflection middleware with the sim-ops-ng rules."""
    return _build_reflection_middleware(RULES)
