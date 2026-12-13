"""LangChain tools exposing the sim-ops-ng telemetry and telecommand logic."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from langchain_core.tools import StructuredTool

from ... import plots
from ...triggers import build_trigger_tools
from . import procedures
from .client import SimOpsNgClient
from .triggers import ADD_TRIGGER_TEMPLATE, EXAMPLES, FIELD_HELP, LIST_TRIGGERS_DESCRIPTION

# Common controls (mirrors the MCS SpaCon view), shown to the LLM to pick valid TCs.
TC_CATALOGUE = """
Common telecommands (command, control, value):
  AOCS:
    TC_AOCS_001 aocs_mode SUN | TC_AOCS_002 aocs_mode TARGET | TC_AOCS_003 aocs_mode NADIR
    TC_AOCS_011 aocs_chain A | TC_AOCS_012 aocs_chain B
    TC_AOCS_021 aocs_valid valid
  TTC:
    TC_TTC_001..008 ttc_mode S_Sup_LBR|S_Sup_HBR|X_Sup_LBR|X_Sup_HBR|S_Res_LBR|X_Res_LBR|S_Sub_LBR|X_Sub_LBR
    TC_TTC_011 ttc_chain A | TC_TTC_012 ttc_chain B
    TC_TTC_021 ttc_ping "" (empty value)
    TC_TTC_022 ttc_coherent enabled | TC_TTC_023 ttc_coherent disabled
    TC_TTC_041 ttc_mcu_reboot "" | TC_TTC_051..054 ttc_s_antenna LGA_RHC|LGA_LHC, ttc_x_antenna MGA|HGA
    TC_TTC_061 ttc_ranging enabled | TC_TTC_062 ttc_ranging disabled
  EPS:
    TC_EPS_001 eps_chain A | TC_EPS_002 eps_chain B
    TC_EPS_021 eps_sol_array_1_reset "" | TC_EPS_022 eps_sol_array_2_reset "" (empty value, no effect)
    TC_EPS_041 eps_power_cycle_aocs "" | TC_EPS_042 eps_power_cycle_ttc "" (empty value)
    TC_EPS_043 eps_power_cycle_acu "" | TC_EPS_044 eps_power_cycle_pdu "" (empty value)
    TTC transmitter/receiver power, one unit per band (telemetry ttc_s_tx_status,
    ttc_s_rx_status, ttc_x_tx_status, ttc_x_rx_status):
    TC_EPS_051 eps_ttc_s_tx on | TC_EPS_052 eps_ttc_s_tx off
    TC_EPS_053 eps_ttc_s_rx on | TC_EPS_054 eps_ttc_s_rx off
    TC_EPS_055 eps_ttc_x_tx on | TC_EPS_056 eps_ttc_x_tx off
    TC_EPS_057 eps_ttc_x_rx on | TC_EPS_058 eps_ttc_x_rx off
  DHS:
    TC_DHS_001 dhs_chain A | TC_DHS_002 dhs_chain B
    TC_DHS_011 dhs_obsw_mode safe | TC_DHS_012 dhs_obsw_mode nominal
    TC_DHS_021 dhs_mem_dump_enabled true | TC_DHS_022 dhs_mem_dump_enabled false
  Payload (require dhs_obsw_mode nominal):
    TC_PL_001 pl_gnss_status on | TC_PL_002 pl_gnss_status off
    TC_PL_011 pl_camera_status on | TC_PL_012 pl_camera_status off
    TC_PL_021 pl_sdr_status on | TC_PL_022 pl_sdr_status off
High-priority commands (HPTC), the only ones the spacecraft processes while the TTC
MCU is in error (ttc_mcu = error): TC_TTC_001..008, 011, 012, 021, 022, 023, 041,
051..054, 061, 062 and TC_EPS_041..044, 051..058. Any other command is released but
gets "u:ACC u:EXE" (unconfirmed) while the MCU is in error; TC_EPS_042 recovers it.
"""


STALE_UPLINK_REASON = (
    "Not connected to the telemetry stream: the ground-station and spacecraft values "
    "below are the last known ones, so uplink readiness cannot be confirmed."
)


def uplink_status(latest: dict, connected: bool = True) -> dict:
    """Derive TC uplink readiness from a telemetry snapshot; never ready while disconnected."""
    gs = latest.get("ground_station")
    if not gs:
        return {
            "ground_station": None,
            "command_uplink_ready": False,
            "reasons": ["Ground-station telemetry unavailable."],
            "warnings": [],
        }
    data_proxy = str(latest.get("data_proxy") or "SLE").upper()
    carrier_on = str(gs.get("carrier_ul", "off")).lower() != "off"
    sweep_done = bool(gs.get("sweep_done", False))
    power_ul = gs.get("power_ul")
    band_ul = str(gs.get("band_ul") or "S").upper()
    reasons = [] if connected else [STALE_UPLINK_REASON]
    warnings = []
    if data_proxy == "SLE":
        if not carrier_on:
            reasons.append("Uplink carrier is not enabled (carrier_ul is off).")
        if not sweep_done:
            reasons.append("Carrier sweep is not done (sweep_done is false).")
    try:
        if power_ul is not None and float(power_ul) < 50:
            reasons.append(
                f"Uplink power is too low (power_ul = {power_ul}, needs >= 50): the "
                "command would be released but not accepted."
            )
    except (TypeError, ValueError):
        pass
    sc = latest.get("spacecraft")
    rx_field = f"ttc_{band_ul.lower()}_rx_status"
    rx_status = sc.get(rx_field) if isinstance(sc, dict) else None
    if rx_status is not None and str(rx_status).lower() != "on":
        warnings.append(
            f"The on-board {band_ul}-band receiver is off ({rx_field} = {rx_status}): "
            "commands are released but cannot be confirmed (u:ACC u:EXE). Switch the "
            "uplink band or power the receiver on first."
        )
    return {
        "ground_station": gs,
        "data_proxy": data_proxy,
        "carrier_ul": gs.get("carrier_ul"),
        "sweep_done": sweep_done,
        "power_ul": power_ul,
        "band_ul": band_ul,
        "onboard_rx_for_band_ul": rx_status,
        "connected": connected,
        "command_uplink_ready": not reasons,
        "reasons": reasons,
        "warnings": warnings,
    }


# pylint: disable-next=too-many-locals,too-many-statements
def _series_stats(pts: list[tuple[int, float]]) -> dict[str, Any]:
    """Summary numbers for one plotted series, so the LLM (which can't see the
    chart) describes the trend from real values instead of guessing."""
    values = [v for _, v in pts]
    first, last = values[0], values[-1]
    lo, hi = min(values), max(values)
    return {
        "min": round(lo, 4),
        "max": round(hi, 4),
        "mean": round(sum(values) / len(values), 4),
        "first": round(first, 4),
        "last": round(last, 4),
        "change": round(last - first, 4),
        "constant": lo == hi,
        "samples": len(values),
    }


def _numeric_series(
    fields: list[str], packets: list[dict[str, Any]]
) -> tuple[list[tuple[str, list[tuple[int, float]]]], list[str]]:
    """Build a numeric (ts, value) series per field from TM packets; fields with no
    plottable values are returned separately as skipped."""
    series: list[tuple[str, list[tuple[int, float]]]] = []
    skipped: list[str] = []
    for field in fields:
        pts: list[tuple[int, float]] = []
        for p in packets:
            payload = p.get("payload") or {}
            try:
                pts.append((int(p["ts"]), float(payload.get(field))))
            except (TypeError, ValueError):
                continue
        if pts:
            series.append((field, pts))
        else:
            skipped.append(field)
    return series, skipped


def _tc_events(packets: list[dict[str, Any]]) -> list[tuple[int, str]]:
    """Turn stored TC packets into (ts, label) chart markers, e.g. "aocs_mode=SUN"."""
    events: list[tuple[int, str]] = []
    for p in packets:
        payload = p.get("payload")
        if isinstance(payload, dict):
            # Stored TC packets carry `command` and `value`, not `control`.
            label = str(payload.get("command") or "TC")
            val = payload.get("value")
            if val not in (None, ""):
                label = f"{label}={val}"
        else:
            label = str(payload) if payload else "TC"
        try:
            events.append((int(p["ts"]), label))
        except (TypeError, ValueError, KeyError):
            continue
    return events


def build_tools(client: SimOpsNgClient) -> list[StructuredTool]:
    def get_telemetry(section: Optional[str] = None) -> str:
        """Get the latest spacecraft and ground-station telemetry.

        Pass an optional `section` to narrow the result to one part of the state:
        a subsystem prefix ("aocs", "ttc", "eps", "dhs", "payload"), or one of
        "ground_station", "sim", "tc_stack", "tc_history". Omit it for the full
        snapshot. Enum values are lowercase (e.g. "safe", "no_sun", "on"). Note
        `tc_history[].ts` is a wall-clock ISO time, unlike every other timestamp.
        Returns JSON.
        """
        return json.dumps(client.snapshot(section), default=str)

    def get_ground_station_status() -> str:
        """Get the ground-station status and whether the uplink is ready for commanding.

        Use this to check command prerequisites. In SLE data-proxy mode (the
        normal one) the uplink carrier must be enabled (carrier_ul = "on") and the
        carrier sweep completed (sweep_done = true); in EGSE mode neither is
        needed. In both modes the uplink power must be >= 50 (power_ul), or the
        command is released but not accepted. If the on-board receiver for the
        uplink band (band_ul, S or X) is off, the command is released but cannot be
        confirmed (u:ACC u:EXE). Returns JSON including the full ground-station
        state plus a derived `command_uplink_ready` flag, the specific `reasons` if
        it is not ready, and `warnings` for conditions that only make the ack
        unconfirmable. While the telemetry stream is disconnected the values are
        stale and the uplink is never reported ready.
        """
        return json.dumps(uplink_status(client.latest, client.connected), default=str)

    async def send_telecommand(command: str, control: str, value: str = "") -> str:
        """Send a telecommand to the spacecraft (executed directly, bypassing the TC stack).

        Arguments:
          command: the TC identifier, e.g. "TC_AOCS_001".
          control: the control name, e.g. "aocs_mode".
          value:   the control value, e.g. "SUN" (use "" for commands like ttc_ping).

        Returns JSON with the acknowledgement status string (e.g. "g:REL g:ACC
        g:EXE"; each part is g=ok, w=warning, r=fail, u=unconfirmed), or an `error`.
        An error starting "Not sent" means nothing executed. One starting "Outcome
        unknown" means the command MAY have executed: do NOT re-send it; check
        get_telemetry(section="tc_history") and tell the operator what you find.
        """
        result = await client.send_tc(command, control, value)
        return json.dumps(result, default=str)

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    async def get_packet_history(
        lookback_seconds: Optional[int] = None,
        start_ts: Optional[int] = None,
        end_ts: Optional[int] = None,
        fields: Optional[list[str]] = None,
        packet_type: str = "tm",
        max_points: int = 60,
    ) -> str:
        """Retrieve historical telemetry (TM) and command (TC) packets from the
        packet store, to analyse past passes, trends, and previously sent commands.

        IMPORTANT: all timestamps are SIMULATION time, not the real-world clock.
        Use the current simulation `ts` (from get_telemetry) as "now". Do NOT use
        the real date/time. The simplest way is to pass `lookback_seconds` (a
        window measured back from the current sim time), e.g. lookback_seconds=600
        for the last 10 minutes. Alternatively pass explicit `start_ts`/`end_ts`
        as simulation unix-seconds; if omitted, `end_ts` defaults to the current
        sim time.

        Arguments:
          lookback_seconds: window length back from current sim time (default 600
                            if no start_ts/end_ts given).
          start_ts, end_ts: explicit simulation-time bounds (unix seconds).
          fields:           for TM, narrow each packet to these field names plus
                            `ts` (e.g. ["eps_battery_dod"]). Strongly recommended
                            for trend questions to keep results small.
          packet_type:      "tm" (telemetry, default), "tc" (commands), or "both".
          max_points:       evenly sample down to at most this many packets
                            (default 60, capped at 500) to bound the result size.

        Stored TM packets carry a FIXED subset of fields, some named differently
        from live telemetry, with enum values in UPPERCASE (e.g. "SAFE", "NO_SUN",
        "ON"): ts, aocs_chain, aocs_mode, aocs_valid, aocs_rotation_x/_y/_z,
        aocs_rate_x/_y/_z, aocs_sun_angle, aocs_nadir_angle, ttc_chain, ttc_mcu,
        ttc_mode, ttc_s_antenna, ttc_x_antenna, ttc_link_margin_ul, ttc_state_ul,
        ttc_coherent, ttc_s_tx_status, ttc_s_rx_status, ttc_x_tx_status,
        ttc_x_rx_status, ttc_ping_ack, ttc_ranging, eps_chain, eps_net_power,
        eps_sol_array_1, eps_sol_array_2, eps_battery_dod, eps_temperature, eps_acu,
        eps_pdu, eps_power_status, eps_power_source, dhs_chain, dhs_obsw_mode,
        dhs_mem_dump_enabled, dhs_memory, dhs_tm_counter, dhs_tc_counter,
        pl_gnss_status, pl_gnss_lat, pl_gnss_lon, pl_gnss_alt, pl_camera_status,
        pl_sdr_status. Other live fields (e.g. is_sunlit, most link-budget values)
        are not stored and come back null. TC packets have payload
        {"command": <control name, e.g. "aocs_mode">, "value": ...} (the control,
        not the TC id); only commands actually released to the spacecraft are
        stored. TM is stored only while frame-locked (SLE mode).

        Returns JSON with the window (`reference_ts`, `start_ts`, `end_ts`),
        `total_in_range`, whether it was `sampled`, and the `packets` (each with
        `ts`, `type`, and decoded `payload`) sorted by ascending simulation time.
        """
        return json.dumps(
            await client.get_packet_history(
                lookback_seconds=lookback_seconds,
                start_ts=start_ts,
                end_ts=end_ts,
                fields=fields,
                packet_type=packet_type,
                max_points=max_points,
            ),
            default=str,
        )

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments,too-many-locals,too-many-branches
    async def plot_telemetry_trend(
        fields: list[str],
        lookback_seconds: Optional[int] = None,
        start_ts: Optional[int] = None,
        end_ts: Optional[int] = None,
        title: Optional[str] = None,
        mark_telecommands: bool = False,
        max_points: int = 300,
    ) -> str:
        """Render a line chart of numeric telemetry over time and return an image
        the operator can see in the chat. Use this for plot/graph/chart/trend
        requests (e.g. "plot the battery DoD over the last 20 minutes").

        Set `mark_telecommands=True` to overlay the telecommands sent during the
        window as dashed vertical markers (e.g. "plot the net power for this pass
        including the telecommands sent"); each marker is labelled with the
        control and value as stored (e.g. "aocs_mode=SUN"), not the TC id. If the
        telecommand history can't be fetched, the chart is still drawn and
        `telecommands_error` says why.

        IMPORTANT: timestamps are SIMULATION time, not the real-world clock. Pass
        `lookback_seconds` (a window back from the current sim time) or explicit
        `start_ts`/`end_ts` in simulation unix-seconds. To scope to a named pass
        ("this/last/previous pass"), call get_passes first and use that pass's
        `begin_ts`/`end_ts` as `start_ts`/`end_ts`.

        Arguments:
          fields:            one or more NUMERIC telemetry field names to plot,
                             e.g. ["eps_battery_dod"] or ["eps_net_power",
                             "eps_temperature"]. Non-numeric fields (modes, states)
                             cannot be plotted.
          lookback_seconds:  window length back from the current sim time.
          start_ts, end_ts:  explicit simulation-time bounds (unix seconds).
          title:             optional chart title.
          mark_telecommands: overlay sent telecommands as event markers.
          max_points:        max samples to plot (default 300, capped at 500).

        Returns JSON with `image_url`. You MUST include it in your reply as markdown
        exactly like ![<short title>](<image_url>) so the chart is shown to the
        operator, and add a one-line plain-language summary of the trend (and, if
        telecommands were marked, what they were).

        You cannot see the chart image, so base that summary ONLY on `stats`: per
        plotted field its `min`, `max`, `mean`, `first`, `last` (values at the
        window's start and end), `change` (last - first) and `constant` (true when
        every sample has the same value). Quote values as given, with no unit
        unless one is known from the telemetry itself. If `constant` is true, say
        the value stayed flat at that value; never invent fluctuations, ranges or
        units that the stats don't show, and don't speculate about why the value
        is what it is (e.g. "placeholder", "between passes") unless a tool told you.
        """
        if not fields:
            return json.dumps({"error": "Provide at least one numeric telemetry field to plot."})
        hist = await client.get_packet_history(
            lookback_seconds=lookback_seconds,
            start_ts=start_ts,
            end_ts=end_ts,
            fields=fields,
            packet_type="tm",
            max_points=max_points,
        )
        if "error" in hist:
            return json.dumps(hist, default=str)
        packets = hist.get("packets") or []
        if not packets:
            # Keep the history's own note (e.g. no sim time yet: pass start_ts/end_ts).
            note = hist.get("note") or "No telemetry packets in that window to plot."
            return json.dumps({**hist, "note": note}, default=str)

        series, skipped = _numeric_series(fields, packets)

        if not series:
            return json.dumps(
                {
                    **hist,
                    "error": f"None of {fields} are numeric/plottable (skipped: {skipped}).",
                },
                default=str,
            )

        # Optionally overlay the telecommands sent in the same window as events.
        events: list[tuple[int, str]] = []
        tc_error: Optional[str] = None
        if mark_telecommands:
            tc_hist = await client.get_packet_history(
                start_ts=hist.get("start_ts"),
                end_ts=hist.get("end_ts"),
                packet_type="tc",
                max_points=50,
            )
            if "error" in tc_hist:
                tc_error = str(tc_hist["error"])
            events = _tc_events(tc_hist.get("packets", []) or [])

        chart_title = title or (series[0][0] if len(series) == 1 else "Telemetry trend")
        y_label = series[0][0] if len(series) == 1 else None
        # Render off the event loop so telemetry ingest/triggers keep running.
        try:
            png = await asyncio.to_thread(
                plots.render_trend,
                series,
                title=chart_title,
                y_label=y_label,
                x_label="Simulation time (UTC)",
                events=events,
            )
        except Exception as exc:  # noqa: BLE001, pylint: disable=broad-exception-caught
            return json.dumps(
                {"error": f"Could not render the chart: {type(exc).__name__}: {exc}"},
                default=str,
            )
        plot_id = plots.store(png)
        result: dict[str, Any] = {
            "image_url": f"plots/{plot_id}.png",
            "fields_plotted": [s[0] for s in series],
            "stats": {name: _series_stats(pts) for name, pts in series},
            "units": "not provided by the telemetry: quote the values without a unit",
            "fields_skipped": skipped,
            "points": len(packets),
            "telecommands_marked": [
                {"ts": ts, "label": label} for ts, label in events
            ],
            "start_ts": hist.get("start_ts"),
            "end_ts": hist.get("end_ts"),
            "sampled": hist.get("sampled"),
        }
        if tc_error is not None:
            result["telecommands_error"] = tc_error
        return json.dumps(result, default=str)

    def get_procedure(name: Optional[str] = None) -> str:
        """Look up an operations procedure and its ordered steps before running it.

        Call this whenever the operator asks to run/execute a named procedure, or
        asks which procedures are available; never invent procedure steps or
        command ids; use only what this returns.

        Pass no `name` to list the available procedures (name + one-line summary).
        Pass a `name` (e.g. "Establish Uplink", "dump onboard memory"; matching is
        case/space insensitive) to get its steps. Each step has `num`, `action`,
        three guards checked against fresh telemetry: `run_if` (skip the step when
        it is false), `requires` (a prerequisite: if it holds, do the step; if not,
        stop and report what is missing, never skip because it holds) and `note`
        (information only), plus a `kind`:
          - "tc": a spacecraft telecommand; send it with send_telecommand using the
            step's `command`/`control`/`value` (subject to the usual uplink-ready /
            sim-running / ack rules). A band-dependent step has `by_band` instead
            ({"S": {command, control, value}, "X": {...}}): use the band its
            action names.
          - "om": a ground-station Operations Manager step you do NOT command; tell
            the operator to perform the step's `instruction` in the MCS OM view (an
            `informational` step just needs a reading, no action).
          - "procedure": a nested sub-procedure named by `ref`; run its steps first,
            then continue the outer procedure.
        Returns JSON.
        """
        if name is None or not name.strip():
            return json.dumps(procedures.list_procedures(), default=str)
        return json.dumps(procedures.get_procedure(name), default=str)

    async def get_passes(max_gap_seconds: int = 300, max_passes: int = 10) -> str:
        """List the spacecraft passes (ground-station contact windows) recorded in
        the packet store, so a query or plot can be scoped to a specific pass.

        A pass is a contiguous run of stored telemetry; a gap larger than
        max_gap_seconds separates one pass from the next. Returns passes
        most-recent-first, each with simulation-time `begin_ts`/`end_ts`,
        `begin_utc`/`end_utc`, `duration_s`, `packet_count`, `is_current`, and a
        `label` ("current", "last", "previous", "3 passes ago", ...).

        Use this to resolve "this/current pass", "last pass", or "previous passes":
        pick the matching pass and pass its `begin_ts`/`end_ts` as `start_ts`/`end_ts`
        to get_packet_history or plot_telemetry_trend. All times are SIMULATION time.
        Only the active scenario's packets are used. In EGSE data-proxy mode TM is
        stored continuously (not only while frame-locked), so passes are not
        separated there.
        """
        return json.dumps(
            await client.detect_passes(max_gap_seconds=max_gap_seconds, max_passes=max_passes),
            default=str,
        )

    telemetry_tool = StructuredTool.from_function(
        func=get_telemetry,
        name="get_telemetry",
    )
    gs_tool = StructuredTool.from_function(
        func=get_ground_station_status,
        name="get_ground_station_status",
    )
    tc_tool = StructuredTool.from_function(
        coroutine=send_telecommand,
        name="send_telecommand",
        description=send_telecommand.__doc__ + "\n" + TC_CATALOGUE,
    )
    history_tool = StructuredTool.from_function(
        coroutine=get_packet_history,
        name="get_packet_history",
    )
    plot_tool = StructuredTool.from_function(
        coroutine=plot_telemetry_trend,
        name="plot_telemetry_trend",
    )
    passes_tool = StructuredTool.from_function(
        coroutine=get_passes,
        name="get_passes",
    )
    procedure_tool = StructuredTool.from_function(
        func=get_procedure,
        name="get_procedure",
    )
    return [
        telemetry_tool,
        gs_tool,
        tc_tool,
        history_tool,
        plot_tool,
        passes_tool,
        procedure_tool,
        *build_trigger_tools(
            client.triggers,
            field_help=FIELD_HELP,
            examples=EXAMPLES,
            description_suffix=TC_CATALOGUE,
            template=ADD_TRIGGER_TEMPLATE,
            list_description=LIST_TRIGGERS_DESCRIPTION,
        ),
    ]
