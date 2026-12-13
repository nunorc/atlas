"""Generic edge-triggered event triggers: alert and optionally act on a threshold."""

from __future__ import annotations

import inspect
import json
import logging
import operator
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Optional

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from langchain_core.tools import StructuredTool
from pydantic import Field, create_model

logger = logging.getLogger("atlas.triggers")

# Numeric operators compare as floats; == / != also work on strings.
VALID_OPS = ("<", "<=", ">", ">=", "==", "!=")

_NUMERIC_OPS = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "==": operator.eq,
    "!=": operator.ne,
}
# Non-numeric values only support equality checks.
_STRING_OPS = {"==": operator.eq, "!=": operator.ne}


def coerce_value(value: Any) -> Any:
    """Coerce a string to bool, int or float when it looks like one."""
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    lowered = stripped.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    try:
        return int(stripped)
    except ValueError:
        pass
    try:
        return float(stripped)
    except ValueError:
        pass
    return value


def flat_resolve(field: str, state: dict[str, Any]) -> Any:
    """Default resolver: the field is a top-level key of the state."""
    return state.get(field)


def wall_clock(state: dict[str, Any]) -> float:  # pylint: disable=unused-argument
    """Default clock: the real time of evaluation."""
    return time.time()


@dataclass(frozen=True)
class TriggerAction:
    """A trigger's backend-defined action: extra params, builder and LLM help."""

    params: tuple[str, ...]
    build: Callable[..., tuple[Optional[dict[str, Any]], Optional[str]]]
    help: str = ""


@dataclass
class Trigger:  # pylint: disable=too-many-instance-attributes
    # Plain record: condition, optional action and runtime state.
    id: str
    description: str
    field: str
    op: str
    threshold: Any
    # Opaque to the core: the backend reads it when the trigger fires.
    payload: Optional[dict[str, Any]] = None
    # Human-readable form of the payload, for the UI and the LLM.
    action: Optional[str] = None
    # Runtime state (edge detection / stats).
    armed: bool = True
    fire_count: int = 0
    last_fired_ts: Optional[Any] = None

    @property
    def condition(self) -> str:
        return f"{self.field} {self.op} {self.threshold}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "description": self.description,
            "field": self.field,
            "op": self.op,
            "threshold": self.threshold,
            "condition": self.condition,
            "payload": self.payload,
            "action": self.action,
            "armed": self.armed,
            "fire_count": self.fire_count,
            "last_fired_ts": self.last_fired_ts,
        }


class TriggerManager:
    """Holds the user's triggers and evaluates them against a backend's state."""

    def __init__(
        self,
        resolve: Callable[[str, dict[str, Any]], Any] = flat_resolve,
        clock: Callable[[dict[str, Any]], Any] = wall_clock,
        action: Optional[TriggerAction] = None,
    ) -> None:
        self.resolve = resolve
        self.clock = clock
        self.action = action
        self.triggers: dict[str, Trigger] = {}
        # The last state evaluated, so `add` can tell if a condition already holds.
        self._last_state: Optional[dict[str, Any]] = None
        # Most-recent-first ring of fired events for the UI toaster / list.
        self.events: Deque[dict[str, Any]] = deque(maxlen=50)

    # -- management --------------------------------------------------------

    def add(
        self, description: str, field: str, op: str, threshold: Any, **action_args: Any
    ) -> Trigger:
        op = (op or "").strip()
        if op not in VALID_OPS:
            raise ValueError(f"Invalid operator {op!r}; use one of {', '.join(VALID_OPS)}.")
        field = (field or "").strip()
        if not field:
            raise ValueError("A field name is required.")
        threshold = coerce_value(threshold)
        if op not in _STRING_OPS and (
            isinstance(threshold, bool) or not isinstance(threshold, (int, float))
        ):
            # _compare can only order numbers; such a trigger would never fire.
            raise ValueError(
                f"Operator {op!r} needs a numeric threshold (got {threshold!r}); "
                "use == or != for string/boolean values."
            )
        payload, label = self._build_action(action_args)
        trig = Trigger(
            id=secrets.token_hex(4),
            description=(description or "").strip() or f"{field} {op} {threshold}",
            field=field,
            op=op,
            threshold=threshold,
            payload=payload,
            action=label if payload else None,
        )
        # Already true when added isn't a crossing: start disarmed until it clears and recurs.
        if self.condition_holds(trig):
            trig.armed = False
        self.triggers[trig.id] = trig
        logger.info("Added trigger %s: %s (action=%s)", trig.id, trig.condition, trig.action)
        return trig

    def _build_action(
        self, action_args: dict[str, Any]
    ) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        if self.action is None:
            if any(v not in (None, "") for v in action_args.values()):
                raise ValueError("This backend's triggers are alert-only; they take no action.")
            return None, None
        unknown = set(action_args) - set(self.action.params)
        if unknown:
            raise ValueError(f"Unknown action argument(s): {', '.join(sorted(unknown))}.")
        payload, label = self.action.build(**action_args)
        return (payload or None), label

    def condition_holds(self, trig: Trigger) -> bool:
        """Whether `trig`'s condition is true in the last evaluated state (False if unknown)."""
        if self._last_state is None:
            return False
        value = self.resolve(trig.field, self._last_state)
        return bool(self._compare(value, trig.op, trig.threshold))

    def remove(self, trigger_id: str) -> bool:
        return self.triggers.pop((trigger_id or "").strip(), None) is not None

    def list_triggers(self) -> list[dict[str, Any]]:
        return [t.to_dict() for t in list(self.triggers.values())]

    def list_events(self) -> list[dict[str, Any]]:
        return list(self.events)

    # -- evaluation --------------------------------------------------------

    @staticmethod
    def _compare(value: Any, op: str, threshold: Any) -> Optional[bool]:
        """Evaluate ``value op threshold``; None when it cannot be compared."""
        if value is None:
            return None
        # Prefer numeric comparison; fall back to strings for == / !=.
        try:
            lhs: Any = float(value)
            rhs: Any = float(threshold)
            ops = _NUMERIC_OPS
        except (TypeError, ValueError):
            lhs = str(value).strip().lower()
            rhs = str(threshold).strip().lower()
            ops = _STRING_OPS
        fn = ops.get(op)
        return fn(lhs, rhs) if fn else None

    def evaluate(self, state: dict[str, Any]) -> list[tuple[Trigger, dict[str, Any]]]:
        """Check all triggers against state; return the (trigger, event) pairs that fired."""
        fired: list[tuple[Trigger, dict[str, Any]]] = []
        self._last_state = state
        # Iterate a copy: add/remove may run concurrently with evaluation.
        for trig in list(self.triggers.values()):
            value = self.resolve(trig.field, state)
            cond = self._compare(value, trig.op, trig.threshold)
            if cond is None:
                continue  # cannot evaluate; leave armed state unchanged
            if cond and trig.armed:
                trig.armed = False
                trig.fire_count += 1
                ts = self.clock(state)
                trig.last_fired_ts = ts
                event = {
                    "event_id": secrets.token_hex(6),
                    "trigger_id": trig.id,
                    "description": trig.description,
                    "ts": ts,
                    "wall_ts": time.time(),
                    "value": value,
                    "condition": trig.condition,
                    "action": trig.action,
                    "status": "sending" if trig.payload else "info",
                    "ack": None,
                    "detail": None,
                }
                self.events.appendleft(event)
                logger.info("Trigger %s fired (%s = %s)", trig.id, trig.field, value)
                fired.append((trig, event))
            elif not cond and not trig.armed:
                trig.armed = True  # condition cleared; re-arm for the next crossing
        return fired


# -- LLM tools -------------------------------------------------------------

# Default add-tool description; override via `build_trigger_tools(template=...)`.
ADD_DESCRIPTION_TEMPLATE = """Create an automatic event trigger on the live state.

Use this when the user asks to set up an automatic watch, alert, or reaction to
the live state{examples}.
The trigger is evaluated continuously against the live state; the first moment
its condition becomes true it fires (once), recording an event that pops up in
the UI{action_clause}.
If the condition is already true when you create the trigger, it does NOT fire
then: it waits for the condition to clear and become true again (the result
then carries a `note` saying so).
It re-arms when the condition clears, so it fires again on the next crossing,
not continuously.

Arguments:
  description: a short human label for the trigger.
  field:       the field to watch. {field_help}
  op:          one of  <  <=  >  >=  ==  != . Numeric fields use the numeric
               operators; string fields use == / != .
  threshold:   the value to compare against, e.g. "50" or "safe".
{action_help}
Returns JSON of the created trigger (including its `id`). Triggers are in-memory
and reset if the agent restarts. Tell the user plainly what you armed (the
condition and the action, or that it is alert-only).
"""

LIST_DESCRIPTION = """List the current event triggers and recent fired events.

Returns JSON with `triggers` (each with its `id`, `condition`, `action`, `armed`,
`fire_count`) and `recent_events` (the latest fires, most recent first, with the
value that tripped them and the action's outcome). Use this when the user asks what
triggers are set, or what has fired.
"""

# Returned by add_event_trigger when the condition already held at creation.
ALREADY_TRUE_NOTE = (
    "The condition is ALREADY true right now, so the trigger did not fire and took no "
    "action. It starts disarmed and fires only after the condition clears and then "
    "becomes true again. Tell the user this; if they want something done now, do it "
    "explicitly instead."
)

_REMOVE_DESCRIPTION = """Remove (disarm and delete) an event trigger by its `id`.

Get the id from list_event_triggers or the trigger you just created.
Returns JSON `{"removed": true|false}`.
"""


def _hang(text: str, indent: int) -> str:
    """Dedent ``text`` and indent every line but the first by ``indent`` spaces."""
    lines = inspect.cleandoc(text).splitlines()
    return "\n".join(lines[:1] + [(" " * indent + ln) if ln else ln for ln in lines[1:]])


def build_trigger_tools(  # pylint: disable=too-many-arguments
    manager: TriggerManager,
    field_help: str = "",
    examples: str = "",
    description_suffix: str = "",
    *,
    template: str = ADD_DESCRIPTION_TEMPLATE,
    list_description: str = LIST_DESCRIPTION,
) -> list[StructuredTool]:
    """Build the add/list/remove event trigger tools."""
    action = manager.action
    params = action.params if action else ()
    if action:
        action_clause = (
            " and, if you give it an action, carrying that action out AUTOMATICALLY"
        )
        action_help = ("  " + _hang(action.help, 15) + "\n") if action.help else ""
    else:
        action_clause, action_help = "", ""
    description = template.format(
        action_clause=action_clause,
        examples=f", e.g. {_hang(examples, 0)}" if examples else "",
        field_help=_hang(field_help, 15) if field_help else "",
        action_help=action_help,
    )
    if description_suffix:
        description += "\n" + description_suffix

    args_schema = create_model(
        "AddEventTriggerArgs",
        description=(str, Field()),
        field=(str, Field()),
        op=(str, Field()),
        threshold=(str, Field()),
        **{name: (str, Field(default="")) for name in params},
    )

    # Async so they run on the event loop: TriggerManager isn't thread-safe.
    async def add_event_trigger(
        description: str, field: str, op: str, threshold: str, **action_args: str
    ) -> str:
        try:
            trig = manager.add(description, field, op, threshold, **action_args)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, default=str)
        result: dict[str, Any] = {"created": trig.to_dict()}
        if not trig.armed:
            result["note"] = ALREADY_TRUE_NOTE
        return json.dumps(result, default=str)

    async def list_event_triggers() -> str:
        return json.dumps(
            {"triggers": manager.list_triggers(), "recent_events": manager.list_events()},
            default=str,
        )

    async def remove_event_trigger(trigger_id: str) -> str:
        return json.dumps({"removed": manager.remove(trigger_id)}, default=str)

    return [
        StructuredTool.from_function(
            coroutine=add_event_trigger,
            name="add_event_trigger",
            description=description,
            args_schema=args_schema,
        ),
        StructuredTool.from_function(
            coroutine=list_event_triggers,
            name="list_event_triggers",
            description=list_description,
        ),
        StructuredTool.from_function(
            coroutine=remove_event_trigger,
            name="remove_event_trigger",
            description=_REMOVE_DESCRIPTION,
        ),
    ]


# -- HTTP route ------------------------------------------------------------


def build_trigger_router(
    manager: TriggerManager, verify_password: Callable[[str | None], bool]
) -> APIRouter:
    """GET /api/triggers: active triggers and recent events (password-gated)."""
    router = APIRouter()

    @router.get("/api/triggers")
    async def triggers(x_atlas_password: str = Header(None)) -> JSONResponse:
        if not verify_password(x_atlas_password):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse(
            {"triggers": manager.list_triggers(), "events": manager.list_events()}
        )

    return router
