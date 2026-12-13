"""Tests for the generic trigger engine."""

from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.triggers import (
    TriggerAction,
    TriggerManager,
    build_trigger_router,
    build_trigger_tools,
)


def _expect_value_error(fn, *args, **kwargs) -> str:
    try:
        fn(*args, **kwargs)
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def test_defaults_flat_lookup_wall_clock_alert_only() -> None:
    mgr = TriggerManager()
    trig = mgr.add("hot", "temp", ">", "30")
    assert trig.payload is None and trig.action is None
    assert not mgr.evaluate({"nested": {"temp": 99}})  # flat lookup only
    (_, event) = mgr.evaluate({"temp": 31})[0]
    assert event["status"] == "info"
    assert isinstance(event["ts"], float) and event["ts"] == trig.last_fired_ts
    assert "alert-only" in _expect_value_error(mgr.add, "x", "temp", ">", "1", command="go")


def test_condition_already_true_when_armed_waits_for_next_crossing() -> None:
    mgr = TriggerManager()
    # Unknown at creation (nothing evaluated yet): armed, fires when first seen true.
    early = mgr.add("early", "temp", ">", "30")
    assert early.armed and len(mgr.evaluate({"temp": 35})) == 1
    # Already true in the last evaluated state: starts disarmed and doesn't fire...
    late = mgr.add("late", "temp", ">", "30")
    assert late.armed is False
    assert not mgr.evaluate({"temp": 36})
    # ...until the condition clears and recurs.
    assert not mgr.evaluate({"temp": 20})
    fired = mgr.evaluate({"temp": 31})
    assert {t.id for t, _ in fired} == {early.id, late.id}
    # A false or unresolvable condition at creation starts armed.
    assert mgr.add("cold", "temp", "<", "0").armed
    assert mgr.add("missing", "nope", ">", "1").armed


def test_add_tool_notes_condition_already_true() -> None:
    mgr = TriggerManager()
    add = {t.name: t for t in build_trigger_tools(mgr)}["add_event_trigger"]
    mgr.evaluate({"temp": 50})
    args = {"description": "hot", "field": "temp", "op": ">", "threshold": "30"}
    out = json.loads(asyncio.run(add.ainvoke(args)))
    assert out["created"]["armed"] is False and "ALREADY true" in out["note"]
    out = json.loads(asyncio.run(add.ainvoke(args | {"threshold": "90"})))
    assert out["created"]["armed"] is True and "note" not in out


def test_injected_resolver_and_clock() -> None:
    mgr = TriggerManager(
        resolve=lambda field, state: state["sensors"].get(field),
        clock=lambda state: state["tick"],
    )
    mgr.add("level", "level", ">=", "3")
    (_, event) = mgr.evaluate({"tick": 7, "sensors": {"level": 3}})[0]
    assert event["ts"] == 7 and event["value"] == 3


def _pump_action() -> TriggerAction:
    def build(pump: str = "", speed: str = ""):
        if not pump:
            return None, None
        if speed and not speed.isdigit():
            raise ValueError("speed must be a number")
        return {"pump": pump, "speed": speed}, f"pump {pump} at {speed or 'default'}"

    return TriggerAction(params=("pump", "speed"), build=build, help="pump/speed: run a pump.")


def test_action_payload_and_label() -> None:
    mgr = TriggerManager(action=_pump_action())
    trig = mgr.add("drain", "level", ">", "9", pump="p1", speed="3")
    assert trig.payload == {"pump": "p1", "speed": "3"} and trig.action == "pump p1 at 3"
    (_, event) = mgr.evaluate({"level": 10})[0]
    assert event["status"] == "sending" and event["action"] == "pump p1 at 3"
    # Blank action args mean alert-only; bad ones are rejected by the backend's builder.
    assert mgr.add("alert", "level", ">", "9").payload is None
    assert "speed" in _expect_value_error(mgr.add, "x", "level", ">", "9", pump="p", speed="x")
    assert "Unknown" in _expect_value_error(mgr.add, "x", "level", ">", "9", valve="v")


def test_tools_carry_backend_help_and_action_args() -> None:
    mgr = TriggerManager(action=_pump_action())
    tools = {t.name: t for t in build_trigger_tools(
        mgr, field_help="`level` (0-10)", examples='"drain at 9"', description_suffix="REF",
    )}
    add = tools["add_event_trigger"]
    assert set(add.args) == {"description", "field", "op", "threshold", "pump", "speed"}
    for text in ("`level` (0-10)", '"drain at 9"', "pump/speed: run a pump.", "REF"):
        assert text in add.description

    async def scenario():
        out = json.loads(await add.ainvoke({
            "description": "d", "field": "level", "op": ">", "threshold": "9", "pump": "p1",
        }))
        trig_id = out["created"]["id"]
        listed = json.loads(await tools["list_event_triggers"].ainvoke({}))
        assert [t["id"] for t in listed["triggers"]] == [trig_id]
        bad = json.loads(await add.ainvoke({
            "description": "d", "field": "level", "op": "=<", "threshold": "9",
        }))
        assert "error" in bad
        removed = json.loads(await tools["remove_event_trigger"].ainvoke({"trigger_id": trig_id}))
        assert removed == {"removed": True}

    asyncio.run(scenario())


def test_tools_take_backend_wording() -> None:
    mgr = TriggerManager(action=_pump_action())
    template = "Watch the plant{examples}.\nField: {field_help}\n{action_help}Done."
    tools = {t.name: t for t in build_trigger_tools(
        mgr, field_help="`level`", examples='"drain at 9"',
        template=template, list_description="List the plant's watches.",
    )}
    assert tools["add_event_trigger"].description == (
        'Watch the plant, e.g. "drain at 9".\nField: `level`\n  pump/speed: run a pump.\nDone.'
    )
    assert tools["list_event_triggers"].description == "List the plant's watches."
    # The default wording names no backend's fields.
    default = build_trigger_tools(TriggerManager())[0].description
    assert "live state" in default and "{" not in default


def test_router_lists_triggers_and_events() -> None:
    mgr = TriggerManager()
    mgr.add("hot", "temp", ">", "30")
    mgr.evaluate({"temp": 40})
    app = FastAPI()
    app.include_router(build_trigger_router(mgr, lambda pw: pw == "pw"))
    http = TestClient(app)
    assert http.get("/api/triggers").status_code == 401
    assert http.get("/api/triggers", headers={"x-atlas-password": "no"}).status_code == 401
    body = http.get("/api/triggers", headers={"x-atlas-password": "pw"}).json()
    assert len(body["triggers"]) == 1 and len(body["events"]) == 1


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
