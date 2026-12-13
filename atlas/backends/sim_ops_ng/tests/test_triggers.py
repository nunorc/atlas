"""Unit tests for the sim-ops-ng event triggers."""

from __future__ import annotations

from atlas.backends.sim_ops_ng.client import _ack_summary
from atlas.backends.sim_ops_ng.triggers import SimOpsNgTriggerManager as TriggerManager
from atlas.triggers import VALID_OPS, coerce_value


def _state(**sc) -> dict:
    """Build a telemetry state with the given spacecraft fields."""
    return {"ts": 1000, "spacecraft": dict(sc), "ground_station": {}}


def test_add_validates_op() -> None:
    mgr = TriggerManager()
    try:
        mgr.add("bad", "dhs_memory", "=<", "50")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for invalid op")
    assert not mgr.triggers


def test_add_requires_field() -> None:
    mgr = TriggerManager()
    try:
        mgr.add("no field", "", "<", "50")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for empty field")


def test_all_valid_ops_accepted() -> None:
    mgr = TriggerManager()
    for op in VALID_OPS:
        mgr.add(f"op {op}", "eps_net_power", op, "0")
    assert len(mgr.triggers) == len(VALID_OPS)


def test_value_coercion() -> None:
    assert coerce_value("50") == 50
    assert coerce_value(" 50.5 ") == 50.5
    assert coerce_value("true") is True
    assert coerce_value("False") is False
    assert coerce_value("safe") == "safe"
    assert coerce_value("") == ""
    assert coerce_value(7) == 7


def test_fires_once_on_edge_and_rearms() -> None:
    mgr = TriggerManager()
    trig = mgr.add("low mem", "dhs_memory", "<", "50")

    # Above threshold: no fire.
    assert not mgr.evaluate(_state(dhs_memory=60))
    assert trig.fire_count == 0

    # Crosses below: fires once.
    fired = mgr.evaluate(_state(dhs_memory=40))
    assert len(fired) == 1 and fired[0][0] is trig
    assert trig.fire_count == 1
    assert trig.armed is False

    # Still below: does NOT fire again (hysteresis).
    assert not mgr.evaluate(_state(dhs_memory=30))
    assert trig.fire_count == 1

    # Back above threshold: re-arms, no event.
    assert not mgr.evaluate(_state(dhs_memory=70))
    assert trig.armed is True

    # Crosses below again: fires a second time.
    assert len(mgr.evaluate(_state(dhs_memory=10))) == 1
    assert trig.fire_count == 2


def test_string_equality_trigger() -> None:
    mgr = TriggerManager()
    trig = mgr.add("safe mode", "dhs_obsw_mode", "==", "safe")
    assert not mgr.evaluate(_state(dhs_obsw_mode="nominal"))
    assert len(mgr.evaluate(_state(dhs_obsw_mode="safe"))) == 1
    assert trig.fire_count == 1


def test_missing_field_does_not_fire() -> None:
    mgr = TriggerManager()
    trig = mgr.add("low mem", "dhs_memory", "<", "50")
    # spacecraft null between passes -> field unresolved -> no fire, stays armed.
    assert not mgr.evaluate({"ts": 1, "spacecraft": None, "ground_station": {}})
    assert trig.armed is True and trig.fire_count == 0


def test_ground_station_field_resolution() -> None:
    mgr = TriggerManager()
    trig = mgr.add("carrier off", "carrier_ul", "==", "off")
    state = {"ts": 5, "spacecraft": {}, "ground_station": {"carrier_ul": "off"}}
    assert len(mgr.evaluate(state)) == 1
    assert trig.fire_count == 1


def test_event_shape_with_action() -> None:
    mgr = TriggerManager()
    mgr.add(
        "low mem -> disable dump",
        "dhs_memory",
        "<",
        "50",
        command="TC_DHS_022",
        control="dhs_mem_dump_enabled",
        value="false",
    )
    fired = mgr.evaluate(_state(dhs_memory=40))
    _trig, event = fired[0]
    assert event["status"] == "sending"  # has a command, awaits the send outcome
    assert event["action"] == "TC_DHS_022 dhs_mem_dump_enabled=false"
    assert event["condition"] == "dhs_memory < 50"
    assert event["value"] == 40
    for key in ("event_id", "trigger_id", "description", "ts", "wall_ts", "ack", "detail"):
        assert key in event
    # Alert-only trigger records an "info" event.
    mgr2 = TriggerManager()
    mgr2.add("just alert", "dhs_memory", "<", "50")
    _, ev2 = mgr2.evaluate(_state(dhs_memory=10))[0]
    assert ev2["status"] == "info" and ev2["action"] is None


def test_remove_and_list() -> None:
    mgr = TriggerManager()
    trig = mgr.add("low mem", "dhs_memory", "<", "50")
    assert len(mgr.list_triggers()) == 1
    assert mgr.remove(trig.id) is True
    assert mgr.remove(trig.id) is False
    assert mgr.list_triggers() == []


def test_ack_summary() -> None:
    assert _ack_summary("g:REL g:ACC g:EXE") == (
        "Release: successful, Accept: successful, Execution: successful"
    )
    assert "Execution: failed" in _ack_summary("g:REL g:ACC r:EXE")
    assert "warning" in _ack_summary("w:REL g:ACC g:EXE")
    assert _ack_summary(None) == "no acknowledgement"


def test_numeric_op_rejects_non_numeric_threshold() -> None:
    # `dhs_obsw_mode < safe` could never be compared, so it would silently never fire.
    mgr = TriggerManager()
    for threshold in ("safe", "true"):
        try:
            mgr.add("bad", "dhs_obsw_mode", "<", threshold)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for '<' with {threshold!r}")
    assert not mgr.triggers
    # Equality on strings/booleans is still fine.
    mgr.add("safe", "dhs_obsw_mode", "==", "safe")
    mgr.add("dump on", "dhs_mem_dump_enabled", "!=", "true")
    assert len(mgr.triggers) == 2


def test_evaluate_tolerates_concurrent_add() -> None:
    # Adding a trigger during evaluate() must not break iteration.
    mgr = TriggerManager()
    for i in range(3):
        mgr.add(f"t{i}", f"field_{i}", "==", "x")

    class _AddingState(dict):
        added = 0

        def get(self, key, default=None):
            # Add once per evaluated trigger (add() itself reads the state too).
            if key == "spacecraft" and self.added < 3:
                self.added += 1
                mgr.add("late", "late_field", "==", "y")
            return super().get(key, default)

    mgr.evaluate(_AddingState(ts=1, spacecraft={}, ground_station={}))
    assert len(mgr.triggers) == 6


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
