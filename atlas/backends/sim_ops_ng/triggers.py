"""Sim-Ops-Ng trigger config: field resolver, simulation clock and TC action."""

from __future__ import annotations

from typing import Any, Optional

from atlas.triggers import TriggerAction, TriggerManager


def resolve_field(field: str, state: dict[str, Any]) -> Any:
    """Look up a field in spacecraft, then ground station, then top level."""
    sc = state.get("spacecraft")
    if isinstance(sc, dict) and field in sc:
        return sc[field]
    gs = state.get("ground_station")
    if isinstance(gs, dict) and field in gs:
        return gs[field]
    return state.get(field)


def sim_clock(state: dict[str, Any]) -> Any:
    """Simulation time of the state being evaluated, never the wall clock."""
    return state.get("ts")


def build_tc_action(
    command: Optional[str] = "", control: Optional[str] = "", value: Optional[str] = ""
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Turn command/control/value into a TC payload and label; blank means alert only."""
    command = (command or "").strip() or None
    if not command:
        return None, None
    control = (control or "").strip() or None
    value = None if value is None else str(value)
    val = "" if value in (None, "") else f"={value}"
    label = f"{command} {control or ''}{val}".strip()
    return {"command": command, "control": control, "value": value}, label


TC_ACTION_HELP = """command/control/value: OPTIONAL telecommand to auto-send when it fires,
from the catalogue below (e.g. TC_DHS_022 / dhs_mem_dump_enabled
/ false). Leave all three blank for an alert-only trigger (it
just records an event / pops a UI toaster, sends nothing)."""

TC_ACTION = TriggerAction(
    params=("command", "control", "value"),
    build=build_tc_action,
    help=TC_ACTION_HELP,
)

FIELD_HELP = """Use the exact field name, e.g.
`dhs_memory` (onboard memory, 0-100%), `eps_battery_dod`
(battery depth-of-discharge %), `eps_net_power`,
`eps_power_status` (power_positive/power_negative/power_critical),
`eps_temperature`, `dhs_obsw_mode` (nominal/safe), `aocs_mode`,
`ttc_mcu` (nominal/error), `ttc_s_tx_status` (on/off). Live
enum values are lowercase. Fields resolve against spacecraft
telemetry first, then ground-station."""

EXAMPLES = """"when onboard memory drops below 50%, disable
memory dump", "alert me if the battery DoD goes above 90%", "if the OBSW
goes to safe mode, notify me\""""

# Trigger tool descriptions in sim-ops-ng's wording; placeholders filled by `build_trigger_tools`.
ADD_TRIGGER_TEMPLATE = """Create an automatic event trigger on live telemetry.

Use this when the operator asks to set up an automatic watch, alert, or
reaction to telemetry{examples}. The trigger is evaluated continuously against
the live telemetry stream; the first moment its condition becomes true it
fires (once), and, if you give it a command/control/value, that
telecommand is sent AUTOMATICALLY, without confirmation and WITHOUT the
uplink-ready / sim-running checks you make before sending yourself (a failed
send is reported in the UI). Tell the operator this when arming one. If the
condition is ALREADY true when you create the trigger, it does NOT fire (or send
anything) then: it waits for the condition to clear and become true again, and
the result carries a `note` saying so. It re-arms when the condition clears, so
it fires again on the next crossing, not continuously.

Arguments:
  description: a short human label, e.g. "onboard memory below 50% -> disable dump".
  field:       the telemetry field to watch. {field_help}
  op:          one of  <  <=  >  >=  ==  != . Numeric fields use the numeric
               operators; string/mode fields use == / != (e.g. dhs_obsw_mode == safe).
  threshold:   the value to compare against, e.g. "50" or "safe".
{action_help}
Returns JSON of the created trigger (including its `id`). Triggers are
in-memory and reset if the agent restarts. Tell the operator plainly what
you armed (the condition and the action, or that it is alert-only).
"""

LIST_TRIGGERS_DESCRIPTION = (
    "List the currently-armed telemetry event triggers and recent fired events."
) + """

Returns JSON with `triggers` (each with its `id`, `condition`, `action`,
`armed`, `fire_count`) and `recent_events` (the latest fires, most recent
first, with the value that tripped them and the telecommand outcome). Use
this when the operator asks what triggers are set, or what has fired."""


class SimOpsNgTriggerManager(TriggerManager):
    """A `TriggerManager` preset with the sim-ops-ng resolver, clock and action."""

    def __init__(self) -> None:
        super().__init__(resolve=resolve_field, clock=sim_clock, action=TC_ACTION)
