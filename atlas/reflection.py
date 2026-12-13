"""Generic reflection: re-check a final answer against backend rules, once per turn."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, Iterable, Sequence

from langchain.agents.middleware import after_model
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from .agent import content_text

logger = logging.getLogger("atlas.reflection")

# Tags our injected message: skipped as the user turn, and marks the turn as reflected.
REFLECTION_TAG = "atlas_reflection"


@dataclass(frozen=True)
class ReflectionContext:
    """What a rule's predicate sees: the draft, the user's request, and the turn so far."""

    answer: str
    request: str
    turn: list

    def called(self, names: Iterable[str]) -> bool:
        """Whether any tool in `names` was called in this turn."""
        return tool_called(self.turn, names)


@dataclass(frozen=True)
class ReflectionRule:
    """One check: when `applies(ctx)` is true, send `prompt` back to the model."""

    name: str
    applies: Callable[[ReflectionContext], bool]
    prompt: str


def current_turn_messages(messages: list) -> list:
    """Messages from the last *real* (non-reflection) user turn onward."""
    boundary = 0
    for i, m in enumerate(messages):
        if isinstance(m, HumanMessage) and not m.additional_kwargs.get(REFLECTION_TAG):
            boundary = i
    return messages[boundary:]


def already_reflected(turn_msgs: list) -> bool:
    """True once we've injected a reflection prompt in this turn (bounds to one pass)."""
    return any(
        isinstance(m, HumanMessage) and m.additional_kwargs.get(REFLECTION_TAG)
        for m in turn_msgs
    )


def tool_called(turn_msgs: list, names: Iterable[str]) -> bool:
    """True if any tool in `names` was invoked in this turn's messages."""
    names = set(names)
    for m in turn_msgs:
        if isinstance(m, AIMessage):
            if any((tc.get("name") in names) for tc in (m.tool_calls or [])):
                return True
        elif isinstance(m, ToolMessage) and getattr(m, "name", None) in names:
            return True
    return False


def first_matching_rule(
    rules: Sequence[ReflectionRule], ctx: ReflectionContext
) -> ReflectionRule | None:
    return next((rule for rule in rules if rule.applies(ctx)), None)


def build_reflection_middleware(rules: Sequence[ReflectionRule]):
    """Build the `after_model` reflection middleware for `create_agent` from `rules`."""
    rules = tuple(rules)

    @after_model(can_jump_to=["model", "end"], name="ReflectionMiddleware")
    def reflect(state, runtime):  # noqa: ANN001 - langchain hook signature
        # pylint: disable=unused-argument
        messages = state["messages"]
        if not messages:
            return None
        last = messages[-1]
        # Only reflect on a *final* answer; if the model is calling tools, let it run.
        if not isinstance(last, AIMessage) or last.tool_calls:
            return None
        turn = current_turn_messages(messages)
        if already_reflected(turn):
            return None  # bounded to one reflection pass per turn
        first = turn[0] if turn else None
        request = content_text(first.content) if isinstance(first, HumanMessage) else ""
        ctx = ReflectionContext(answer=content_text(last.content), request=request, turn=turn)

        rule = first_matching_rule(rules, ctx)
        if rule is None:
            return None
        logger.info("Reflection rule %r matched; re-checking the draft answer", rule.name)
        return {
            "jump_to": "model",
            "messages": [
                HumanMessage(content=rule.prompt, additional_kwargs={REFLECTION_TAG: True})
            ],
        }

    return reflect
