"""Unit tests for SimOpsNgClient (HTTP via httpx.MockTransport)."""

from __future__ import annotations

import asyncio
import json

import httpx

from atlas.backends.sim_ops_ng.client import MAX_HISTORY_POINTS, SimOpsNgClient
from atlas.backends.sim_ops_ng.tools import build_tools


def _client() -> SimOpsNgClient:
    return SimOpsNgClient("ws://x", "http://x", "pw")


def test_reason_not_connected() -> None:
    c = _client()
    c.connected = False
    assert "not connected" in c._no_spacecraft_reason().lower()  # pylint: disable=protected-access


def test_reason_stopped_when_no_data() -> None:
    # Connected but no telemetry at all -> stopped sim, not "between passes".
    c = _client()
    c.connected = True  # ts stays None
    reason = c._no_spacecraft_reason().lower()  # pylint: disable=protected-access
    assert "stopped" in reason or "not broadcasting" in reason
    assert "between passes" not in reason


def test_reason_no_frame_lock() -> None:
    c = _client()
    c.connected = True
    c.latest["ts"] = 1690000000
    c.latest["running"] = True
    c.latest["ground_station"] = {"status_dl": "SEARCH", "next_pass_start": 1690000600}
    reason = c._no_spacecraft_reason().lower()  # pylint: disable=protected-access
    assert "frame lock" in reason and "aos" in reason


def test_snapshot_includes_reason_when_null() -> None:
    c = _client()
    c.connected = True
    # Full snapshot carries the reason field only when spacecraft is null.
    full = c.snapshot()
    assert full["spacecraft"] is None
    assert "spacecraft_unavailable" in full
    # Subsystem section too, without the misleading hardcoded note.
    pl = c.snapshot("payload")
    assert pl["spacecraft"] is None and "spacecraft_unavailable" in pl
    assert "note" not in pl


def test_snapshot_no_reason_when_present() -> None:
    c = _client()
    c.connected = True
    c.latest["spacecraft"] = {"pl_camera_status": "off", "eps_battery_dod": 12}
    full = c.snapshot()
    assert "spacecraft_unavailable" not in full
    assert c.snapshot("payload") == {"payload": {"pl_camera_status": "off"}}


def test_ingest_ignores_non_dict_json() -> None:
    # A JSON string would make `"ts" in data` a substring test and then crash.
    c = _client()
    c._ingest('"tests"')  # pylint: disable=protected-access
    c._ingest("[1, 2]")  # pylint: disable=protected-access
    c._ingest("not json")  # pylint: disable=protected-access
    assert c.latest["ts"] is None
    c._ingest(json.dumps({"ts": 5, "running": True}))  # pylint: disable=protected-access
    assert c.latest["ts"] == 5 and c.latest["running"] is True


# -- send_tc against a fake /api/tc-stack/send ----------------------------------


class _FakeSim:
    """Minimal sim API mimicking POST /api/tc-stack/send (runs the given TC only)."""

    def __init__(self, status="g:REL g:ACC g:EXE", code=200, raise_exc=None):
        self.status = status
        self.code = code
        self.raise_exc = raise_exc
        self.sent: list[dict] = []
        self.paths: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if self.raise_exc is not None:
            raise self.raise_exc
        if request.url.path == "/api/tc-stack/send":
            if self.code >= 400:
                return httpx.Response(self.code, json={"detail": "Simulation is not running"})
            body = json.loads(request.content)
            self.sent.append(body)
            return httpx.Response(200, json={"command": body["command"], "status": self.status})
        return httpx.Response(404)


def _sim_client(sim: _FakeSim) -> SimOpsNgClient:
    return SimOpsNgClient("ws://x", "http://x", "pw", transport=httpx.MockTransport(sim.handler))


def test_send_tc_inline_ack_and_value_coercion() -> None:
    sim = _FakeSim()
    result = asyncio.run(_sim_client(sim).send_tc("TC_DHS_021", "dhs_mem_dump_enabled", "true"))
    assert result == {"command": "TC_DHS_021", "status": "g:REL g:ACC g:EXE"}
    assert sim.sent[0] == {
        "system": "spacecraft", "control": "dhs_mem_dump_enabled",
        "value": True,  # coerced from "true"
        "command": "TC_DHS_021",
    }


def test_send_tc_bypasses_stack_even_when_others_are_staged() -> None:
    # Commands staged in the MCS neither block ATLAS nor get run by it.
    sim = _FakeSim()
    c = _sim_client(sim)
    c.latest["tc_stack"] = [{"command": "TC_STAGED", "control": "aocs_mode", "value": "SUN"}]
    result = asyncio.run(c.send_tc("TC_AOCS_001", "aocs_mode", "SUN"))
    assert result == {"command": "TC_AOCS_001", "status": "g:REL g:ACC g:EXE"}
    assert sim.paths == ["/api/tc-stack/send"]  # never /api/tc-stack[/execute]


def test_send_tc_api_refusal_is_not_sent() -> None:
    result = asyncio.run(_sim_client(_FakeSim(code=400)).send_tc("TC_X", "c", "v"))
    assert result["status"] is None
    assert result["error"].startswith("Not sent") and "Simulation is not running" in result["error"]


def test_send_tc_server_error_is_outcome_unknown() -> None:
    result = asyncio.run(_sim_client(_FakeSim(code=504)).send_tc("TC_X", "c", "v"))
    assert result["status"] is None and result["error"].startswith("Outcome unknown")


def test_send_tc_unreachable_api_is_not_sent_and_does_not_raise() -> None:
    sim = _FakeSim(raise_exc=httpx.ConnectError("refused"))
    result = asyncio.run(_sim_client(sim).send_tc("TC_X", "c", "v"))
    assert result["status"] is None and result["error"].startswith("Not sent")


def test_send_tc_read_timeout_is_outcome_unknown_and_does_not_raise() -> None:
    # The request may have reached the sim: must not claim "not sent".
    sim = _FakeSim(raise_exc=httpx.ReadTimeout("slow"))
    result = asyncio.run(_sim_client(sim).send_tc("TC_X", "c", "v"))
    assert result["status"] is None
    assert result["error"].startswith("Outcome unknown") and "tc_history" in result["error"]


def test_send_tc_falls_back_to_tc_history_ack() -> None:
    # No inline ack in the execute response -> read it from the tc_history head.
    c = _sim_client(_FakeSim(status=None))
    c.latest["tc_history"] = [{"ts": 1, "command": "TC_OLD", "status": "g:REL g:ACC g:EXE"}]

    async def run():
        async def telemetry_arrives():
            await asyncio.sleep(0.05)
            c.latest["tc_history"] = [
                {"ts": 2, "command": "TC_PL_011", "status": "g:REL g:ACC r:EXE"}
            ] + c.latest["tc_history"]

        task = asyncio.create_task(telemetry_arrives())
        out = await c.send_tc("TC_PL_011", "pl_camera_status", "on", timeout=2.0)
        await task
        return out

    result = asyncio.run(run())
    assert result == {"command": "TC_PL_011", "status": "g:REL g:ACC r:EXE", "ts": 2}


# -- packet-history helpers ----------------------------------------------------


def test_sample_window_bounds_and_endpoints() -> None:
    items = [("b-tm", ts) for ts in range(100)]
    sample = SimOpsNgClient._sample_window  # pylint: disable=protected-access
    picked, sampled = sample(items, 10)
    assert sampled and len(picked) == 10
    assert picked[0] == items[0] and picked[-1] == items[-1]
    assert sample(items, 200) == (items, False)
    assert sample(items, 1)[0] == [items[0]]


def test_resolve_packet_window() -> None:
    c = _client()
    resolve = c._resolve_packet_window  # pylint: disable=protected-access
    assert "note" in resolve(None, None, None)  # no sim time to anchor to
    c.latest["ts"] = 1000
    assert resolve(None, None, None) == {"ref_ts": 1000, "start_ts": 400, "end_ts": 1000}
    assert resolve(60, None, None)["start_ts"] == 940
    # Reversed explicit bounds are swapped.
    assert resolve(None, 2000, 1500) == {"ref_ts": 1500, "start_ts": 1500, "end_ts": 2000}


def _obj_store(buckets, packet_payload=None):
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/api/obj-store/tm":
            return httpx.Response(200, json=buckets)
        if request.url.path.startswith("/api/obj-store/sp/"):
            ts = int(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(200, json={"payload": (packet_payload or {}) | {"ts": ts}})
        return httpx.Response(404)

    return httpx.MockTransport(handler), requests


def test_get_packet_history_clamps_non_positive_max_points() -> None:
    buckets = [{"bucket": "sc-tm", "data": [str(t) for t in range(900, 1001)]}]
    transport, requests = _obj_store(buckets, {"eps_battery_dod": 10})
    c = SimOpsNgClient("ws://x", "http://x", "pw", transport=transport)
    c.latest["ts"] = 1000
    out = asyncio.run(c.get_packet_history(lookback_seconds=100, max_points=0))
    assert out["total_in_range"] == 101 and out["sampled"] is True
    assert out["count"] == 1
    assert sum(p.startswith("/api/obj-store/sp/") for p in requests) == 1


def test_get_packet_history_caps_huge_max_points() -> None:
    buckets = [{"bucket": "sc-tm", "data": [str(t) for t in range(0, 1001)]}]
    transport, requests = _obj_store(buckets)
    c = SimOpsNgClient("ws://x", "http://x", "pw", transport=transport)
    c.latest["ts"] = 1000
    out = asyncio.run(c.get_packet_history(lookback_seconds=1000, max_points=10**6))
    assert out["total_in_range"] == 1001 and out["sampled"] is True
    assert out["count"] == MAX_HISTORY_POINTS
    assert sum(p.startswith("/api/obj-store/sp/") for p in requests) == MAX_HISTORY_POINTS


def test_packet_listing_skips_malformed_entries() -> None:
    buckets = [
        "not-a-dict",
        {"bucket": None, "data": ["950"]},
        {"bucket": "sc-tm", "data": "not-a-list"},
        {"bucket": "sc-tm", "data": ["960"]},
    ]
    transport, _ = _obj_store(buckets)
    c = SimOpsNgClient("ws://x", "http://x", "pw", transport=transport)
    c.latest["ts"] = 1000
    out = asyncio.run(c.get_packet_history(lookback_seconds=100))
    assert [p["ts"] for p in out["packets"]] == [960]


def test_packet_listing_that_is_not_a_list_is_an_error() -> None:
    transport, _ = _obj_store({"unexpected": "shape"})
    c = SimOpsNgClient("ws://x", "http://x", "pw", transport=transport)
    c.latest["ts"] = 1000
    assert "error" in asyncio.run(c.get_packet_history(lookback_seconds=100))
    assert "error" in asyncio.run(c.detect_passes())


def test_get_packet_history_reads_suffixed_tc_object_names() -> None:
    # The sim names TC objects "<ts>-<hex>" so same-second commands don't overwrite.
    names = {
        "950-aaaa": "aocs_mode",
        "980-bbbb": "ttc_ping",
        "980-cccc": "ttc_chain",
        "not-a-ts": "ignored",
        "100-dddd": "out_of_window",
    }
    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/obj-store/tm":
            return httpx.Response(200, json=[{"bucket": "sim-demo-tc", "data": list(names)}])
        name = request.url.path.rsplit("/", 1)[1]
        fetched.append(name)
        return httpx.Response(200, json={"payload": {"command": names[name], "value": ""}})

    c = SimOpsNgClient("ws://x", "http://x", "pw", transport=httpx.MockTransport(handler))
    c.latest["ts"] = 1000
    out = asyncio.run(c.get_packet_history(lookback_seconds=100, packet_type="tc"))
    assert out["total_in_range"] == 3 and out["count"] == 3
    assert sorted(fetched) == ["950-aaaa", "980-bbbb", "980-cccc"]
    assert [p["ts"] for p in out["packets"]] == [950, 980, 980]
    assert {p["payload"]["command"] for p in out["packets"]} == {
        "aocs_mode", "ttc_ping", "ttc_chain"
    }
    assert all(p["type"] == "tc" for p in out["packets"])


def test_detect_passes_groups_and_labels() -> None:
    tss = list(range(0, 100, 10)) + list(range(1000, 1100, 10)) + list(range(5000, 5050, 10))
    buckets = [
        {"bucket": "sc-tm", "data": [str(t) for t in tss]},
        {"bucket": "sc-tc", "data": ["3000"]},  # TC packets don't define passes
    ]
    transport, _ = _obj_store(buckets)
    c = SimOpsNgClient("ws://x", "http://x", "pw", transport=transport)
    c.latest["ts"] = 5100
    out = asyncio.run(c.detect_passes(max_gap_seconds=300))
    assert [p["label"] for p in out["passes"]] == ["current", "last", "previous"]
    assert [(p["begin_ts"], p["end_ts"]) for p in out["passes"]] == [
        (5000, 5040), (1000, 1090), (0, 90)
    ]


def test_ingest_sim_lifecycle_fields() -> None:
    c = _client()
    c._ingest(json.dumps({  # pylint: disable=protected-access
        "ts": 5, "running": False, "error": "RuntimeError: boom",
        "scenario": {"name": "demo"}, "breakpoint": {"name": "pass-1"},
    }))
    c.connected = True
    sim = c.snapshot("sim")
    assert sim == {
        "running": False, "paused": None, "sim_error": "RuntimeError: boom",
        "scenario": "demo", "breakpoint": "pass-1",
    }
    assert "sim_state" not in c.snapshot()
    assert "boom" in c._no_spacecraft_reason()  # pylint: disable=protected-access


def test_snapshot_flags_scrubbed_telemetry_on_mcu_error() -> None:
    c = _client()
    c.latest["spacecraft"] = {"ttc_mcu": "error", "eps_acu": "control_err"}
    assert "TC_EPS_042" in c.snapshot()["telemetry_scrubbed"]
    assert "telemetry_scrubbed" in c.snapshot("eps")
    c.latest["spacecraft"] = {"ttc_mcu": "nominal", "eps_acu": "nominal"}
    assert "telemetry_scrubbed" not in c.snapshot()
    assert "telemetry_scrubbed" not in c.snapshot("eps")


def test_packet_listing_filters_to_active_scenario() -> None:
    buckets = [
        {"bucket": "sim-demo-tm", "data": ["950", "960"]},
        {"bucket": "sim-other-tm", "data": ["955"]},
    ]
    transport, _ = _obj_store(buckets)
    c = SimOpsNgClient("ws://x", "http://x", "pw", transport=transport)
    c.latest["ts"] = 1000
    c.latest["scenario"] = {"name": "demo"}
    out = asyncio.run(c.get_packet_history(lookback_seconds=100))
    assert out["total_in_range"] == 2
    # Unknown scenario: fall back to every bucket.
    c.latest["scenario"] = None
    out = asyncio.run(c.get_packet_history(lookback_seconds=100))
    assert out["total_in_range"] == 3


def test_trigger_created_by_tool_fires_telecommand() -> None:
    # Full path: add_event_trigger -> broadcast -> _fire_action -> send_tc.
    c = SimOpsNgClient("ws://x", "http://x", "pw")
    sent = []

    async def fake_send_tc(command, control, value="", timeout=None):  # same signature
        del timeout
        sent.append((command, control, value))
        return {"status": "g:REL g:ACC g:EXE"}

    c.send_tc = fake_send_tc
    tools = {t.name: t for t in build_tools(c)}

    async def scenario():
        created = json.loads(await tools["add_event_trigger"].ainvoke({
            "description": "low mem", "field": "dhs_memory", "op": "<", "threshold": "50",
            "command": "TC_DHS_022", "control": "dhs_mem_dump_enabled", "value": "false",
        }))["created"]
        assert created["action"] == "TC_DHS_022 dhs_mem_dump_enabled=false"
        assert created["payload"] == {
            "command": "TC_DHS_022", "control": "dhs_mem_dump_enabled", "value": "false",
        }
        c.latest.update({"ts": 4242, "spacecraft": {"dhs_memory": 40}, "ground_station": {}})
        await c._check_triggers()  # pylint: disable=protected-access
        await asyncio.gather(*c._bg_tasks)  # pylint: disable=protected-access

    asyncio.run(scenario())
    assert sent == [("TC_DHS_022", "dhs_mem_dump_enabled", "false")]
    (event,) = c.triggers.list_events()
    assert event["ts"] == 4242  # simulation time, not wall-clock
    assert event["status"] == "sent"
    assert event["ack"] == "Release: successful, Accept: successful, Execution: successful"



def test_snapshot_flags_stale_telemetry_when_disconnected() -> None:
    # After the WebSocket drops, `latest` keeps the last values: every view says so.
    c = _client()
    c.latest.update(ts=10, spacecraft={"eps_battery_dod": 12}, ground_station={"x": 1})
    c.connected = True
    for section in (None, "eps", "gs", "sim", "tc_history"):
        assert "telemetry_stale" not in c.snapshot(section), section
    c.connected = False
    for section in (None, "eps", "gs", "sim", "tc_history"):
        snap = c.snapshot(section)
        assert snap["connected"] is False, section
        assert "LAST KNOWN" in snap["telemetry_stale"], section
    assert c.snapshot("eps")["eps"] == {"eps_battery_dod": 12}  # values still shown


def test_await_tc_ack_skips_malformed_history() -> None:
    # send_tc never raises: a non-dict tc_history entry is skipped, not fatal.
    c = _client()

    async def scenario():
        c.latest["tc_history"] = ["garbage"]
        assert await c._await_tc_ack(None, "TC_X", 0.25) is None  # pylint: disable=protected-access
        c.latest["tc_history"] = {"not": "a list"}
        assert await c._await_tc_ack(None, "TC_X", 0.25) is None  # pylint: disable=protected-access

    asyncio.run(scenario())


def test_send_tc_tolerates_malformed_history() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": None})  # no inline ack -> fallback

    c = SimOpsNgClient("ws://x", "http://x", "pw", transport=httpx.MockTransport(handler))
    c.latest["tc_history"] = ["garbage"]
    out = asyncio.run(c.send_tc("TC_TTC_021", "ttc_ping", "", timeout=0.25))
    assert "error" not in out and "not yet confirmed" in out["note"]


def test_trigger_already_true_when_armed_does_not_send() -> None:
    # Arming "memory < 50 -> disable dump" while memory is 30 must not send right away.
    c = SimOpsNgClient("ws://x", "http://x", "pw")
    sent = []

    async def fake_send_tc(command, control, value="", timeout=None):
        del timeout
        sent.append((command, control, value))
        return {"status": "g:REL g:ACC g:EXE"}

    c.send_tc = fake_send_tc
    tools = {t.name: t for t in build_tools(c)}

    async def scenario():
        c.latest.update({"ts": 1, "spacecraft": {"dhs_memory": 30}, "ground_station": {}})
        await c._check_triggers()  # pylint: disable=protected-access
        out = json.loads(await tools["add_event_trigger"].ainvoke({
            "description": "low mem", "field": "dhs_memory", "op": "<", "threshold": "50",
            "command": "TC_DHS_022", "control": "dhs_mem_dump_enabled", "value": "false",
        }))
        assert out["created"]["armed"] is False and "ALREADY true" in out["note"]
        await c._check_triggers()  # pylint: disable=protected-access
        assert not sent and not c.triggers.list_events()
        # Clears, then crosses again: now it fires and sends.
        for mem in (60, 40):
            c.latest["spacecraft"] = {"dhs_memory": mem}
            await c._check_triggers()  # pylint: disable=protected-access
        await asyncio.gather(*c._bg_tasks)  # pylint: disable=protected-access

    asyncio.run(scenario())
    assert sent == [("TC_DHS_022", "dhs_mem_dump_enabled", "false")]


def test_trigger_action_with_failed_release_or_accept_is_failed() -> None:
    # A rejected release/accept means the command never ran: "failed".
    for status, expected in (
        ("g:REL r:ACC r:EXE", "failed"),
        ("r:REL u:ACC u:EXE", "failed"),
        ("g:REL g:ACC r:EXE", "failed"),
        ("g:REL u:ACC u:EXE", "sent"),
        ("g:REL g:ACC g:EXE", "sent"),
    ):
        c = SimOpsNgClient("ws://x", "http://x", "pw")

        async def fake_send_tc(command, control, value="", timeout=None, _status=status):
            del command, control, value, timeout
            return {"status": _status}

        c.send_tc = fake_send_tc
        trig = c.triggers.add("t", "dhs_memory", "<", "50", command="TC_DHS_022",
                              control="dhs_mem_dump_enabled", value="false")
        event: dict = {}
        asyncio.run(c._fire_action(trig, event))  # pylint: disable=protected-access
        assert event["status"] == expected, (status, event)

def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
