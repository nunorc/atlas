"""Unit tests for the sim-ops-ng tool helpers."""

from __future__ import annotations

import asyncio
import json

from atlas import plots
from atlas.backends.sim_ops_ng.client import SimOpsNgClient
from atlas.backends.sim_ops_ng.tools import TC_CATALOGUE, build_tools, uplink_status

_READY_GS = {"carrier_ul": "on", "sweep_done": True, "power_ul": 50.0, "band_ul": "S"}


def test_uplink_ready_in_sle() -> None:
    out = uplink_status({"data_proxy": "SLE", "ground_station": _READY_GS})
    assert out["command_uplink_ready"] is True and not out["reasons"]


def test_uplink_sle_requires_carrier_and_sweep() -> None:
    gs = _READY_GS | {"carrier_ul": "off", "sweep_done": False}
    out = uplink_status({"data_proxy": "SLE", "ground_station": gs})
    assert out["command_uplink_ready"] is False and len(out["reasons"]) == 2


def test_uplink_never_ready_while_disconnected() -> None:
    # Stale (last known) values must not report the uplink as ready.
    sc = {"ttc_s_rx_status": "on"}
    latest = {"data_proxy": "SLE", "ground_station": _READY_GS, "spacecraft": sc}
    assert uplink_status(latest)["command_uplink_ready"] is True
    out = uplink_status(latest, connected=False)
    assert out["command_uplink_ready"] is False and out["connected"] is False
    assert "Not connected" in out["reasons"][0]


def test_ground_station_tool_uses_connection_state() -> None:
    c = SimOpsNgClient("ws://x", "http://x", "pw")
    c.latest.update(data_proxy="SLE", ground_station=_READY_GS)
    tool = {t.name: t for t in build_tools(c)}["get_ground_station_status"]
    c.connected = False
    assert json.loads(tool.invoke({}))["command_uplink_ready"] is False
    c.connected = True
    assert json.loads(tool.invoke({}))["command_uplink_ready"] is True


def test_uplink_egse_skips_carrier_and_sweep() -> None:
    gs = _READY_GS | {"carrier_ul": "off", "sweep_done": False}
    out = uplink_status({"data_proxy": "EGSE", "ground_station": gs})
    assert out["command_uplink_ready"] is True


def test_uplink_low_power_blocks() -> None:
    out = uplink_status({"data_proxy": "EGSE", "ground_station": _READY_GS | {"power_ul": 40}})
    assert out["command_uplink_ready"] is False and "power_ul" in out["reasons"][0]


def test_uplink_warns_when_band_receiver_off() -> None:
    latest = {
        "data_proxy": "SLE",
        "ground_station": _READY_GS | {"band_ul": "X"},
        "spacecraft": {"ttc_s_rx_status": "on", "ttc_x_rx_status": "off"},
    }
    out = uplink_status(latest)
    assert out["command_uplink_ready"] is True
    assert out["onboard_rx_for_band_ul"] == "off" and "X-band" in out["warnings"][0]


def test_uplink_no_ground_station() -> None:
    assert uplink_status({})["command_uplink_ready"] is False


class _HistoryClient(SimOpsNgClient):
    """Serves canned TM history and a canned TC history (or a TC fetch error)."""

    def __init__(self, tc: dict) -> None:
        super().__init__("ws://x", "http://x", "pw")
        self._tc = tc

    async def get_packet_history(self, **kwargs):  # pylint: disable=arguments-differ
        if kwargs.get("packet_type") == "tc":
            return self._tc
        return {
            "start_ts": 100, "end_ts": 200,
            "packets": [{"ts": 100 + i, "payload": {"eps_battery_dod": i}} for i in range(5)],
        }


def _plot(tc: dict) -> dict:
    tools = {t.name: t for t in build_tools(_HistoryClient(tc))}
    out = asyncio.run(tools["plot_telemetry_trend"].ainvoke(
        {"fields": ["eps_battery_dod"], "mark_telecommands": True}
    ))
    return json.loads(out)


def test_plot_labels_telecommands_by_control() -> None:
    # Stored TC packets carry the control name in `command`, not the TC id.
    out = _plot({"packets": [
        {"ts": 150, "payload": {"command": "aocs_mode", "value": "SUN"}},
        {"ts": 160, "payload": {"command": "ttc_ping", "value": ""}},
    ]})
    assert out["image_url"].startswith("plots/")
    assert [e["label"] for e in out["telecommands_marked"]] == ["aocs_mode=SUN", "ttc_ping"]
    assert "telecommands_error" not in out


def test_plot_returns_stats_for_the_summary() -> None:
    # The LLM can't see the PNG: it must get real numbers to summarise from.
    stats = _plot({"packets": []})["stats"]["eps_battery_dod"]
    assert (stats["min"], stats["max"], stats["first"], stats["last"]) == (0, 4, 0, 4)
    assert stats["mean"] == 2 and stats["change"] == 4 and stats["constant"] is False
    assert stats["samples"] == 5
    assert "without a unit" in _plot({"packets": []})["units"]


def test_plot_reports_telecommand_fetch_error() -> None:
    out = _plot({"error": "object store unreachable"})
    assert out["image_url"].startswith("plots/") and out["telecommands_marked"] == []
    assert out["telecommands_error"] == "object store unreachable"


class _NoSimTimeClient(SimOpsNgClient):
    def __init__(self) -> None:
        super().__init__("ws://x", "http://x", "pw")


def test_plot_keeps_the_history_note_when_there_is_no_sim_time() -> None:
    # No live ts: the history explains how to proceed; the plot must not hide that.
    tools = {t.name: t for t in build_tools(_NoSimTimeClient())}
    out = json.loads(asyncio.run(tools["plot_telemetry_trend"].ainvoke(
        {"fields": ["eps_battery_dod"]}
    )))
    assert "No simulation time available yet" in out["note"]


def test_plot_render_failure_is_an_error_result() -> None:
    def broken_render(*args, **kwargs):
        raise ValueError("bad data")

    original = plots.render_trend
    plots.render_trend = broken_render
    try:
        out = _plot({"packets": []})
    finally:
        plots.render_trend = original
    assert out == {"error": "Could not render the chart: ValueError: bad data"}


def test_stop_cancels_in_flight_trigger_sends() -> None:
    async def run():
        client = SimOpsNgClient("ws://x", "http://x", "pw")
        task = asyncio.create_task(asyncio.sleep(10))
        client._bg_tasks.add(task)  # pylint: disable=protected-access
        client.stop()
        await asyncio.sleep(0)
        return task

    assert asyncio.run(run()).cancelled()


def test_trigger_tools_keep_sim_ops_ng_wording() -> None:
    # Trigger tool descriptions keep sim-ops-ng's wording with every placeholder filled.
    tools = {t.name: t for t in build_tools(SimOpsNgClient("ws://x", "http://x", "pw"))}
    add = tools["add_event_trigger"].description
    for phrase in (
        "Create an automatic event trigger on live telemetry.",
        "Use this when the operator asks",
        '"when onboard memory drops below 50%, disable\nmemory dump"',
        'e.g. "onboard memory below 50% -> disable dump"',
        "the telemetry field to watch. Use the exact field name",
        "(e.g. dhs_obsw_mode == safe)",
        "that\ntelecommand is sent AUTOMATICALLY",
        "command/control/value: OPTIONAL telecommand",
        "Tell the operator plainly",
    ):
        assert phrase in add, phrase
    assert add.rstrip().endswith(TC_CATALOGUE.rstrip())
    assert "{" not in add.split("Common telecommands")[0]  # no unfilled placeholders
    assert set(tools["add_event_trigger"].args) == {
        "description", "field", "op", "threshold", "command", "control", "value",
    }
    listing = tools["list_event_triggers"].description
    assert "telecommand outcome" in listing and "the operator asks" in listing


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
