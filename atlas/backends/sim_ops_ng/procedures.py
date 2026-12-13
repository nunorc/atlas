"""Operations-procedure catalogue (steps typed tc, om or procedure; mirrors Procedures.vue)."""

from __future__ import annotations

import re
from typing import Any

# --- step constructors (keep the encoding below compact and readable) --------


def _guards(run_if: str = "", requires: str = "", note: str = "") -> dict:
    """The guard fields every step carries (see the module docstring)."""
    return {"run_if": run_if, "requires": requires, "note": note}


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _tc(num: str, action: str, command: str, control: str, value: Any, **guards: str) -> dict:
    return {
        "num": num,
        "action": action,
        **_guards(**guards),
        "kind": "tc",
        "command": command,
        "control": control,
        "value": value,
    }


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _om(
    num: str,
    action: str,
    om: str,
    instruction: str,
    gs_control: str = "",
    informational: bool = False,
    **guards: str,
) -> dict:
    return {
        "num": num,
        "action": action,
        **_guards(**guards),
        "kind": "om",
        "om": om,
        "instruction": instruction,
        "gs_control": gs_control,
        "informational": informational,
    }


def _tc_by_band(
    num: str, action: str, by_band: dict[str, tuple[str, str, Any]], **guards: str
) -> dict:
    """A TC step whose command depends on the RF band (S or X)."""
    return {
        "num": num,
        "action": action,
        **_guards(**guards),
        "kind": "tc",
        "by_band": {
            band: {"command": cmd, "control": ctrl, "value": val}
            for band, (cmd, ctrl, val) in by_band.items()
        },
    }


def _sub(num: str, action: str, ref: str, **guards: str) -> dict:
    return {
        "num": num,
        "action": action,
        **_guards(**guards),
        "kind": "procedure",
        "ref": ref,
    }


# --- the catalogue (in MCS view order) ------------------------------------

PROCEDURES: dict[str, dict] = {
    "Establish Uplink": {
        "summary": (
            "Bring up the ground-station uplink (program track, power, band, carrier, sweep)."
        ),
        "steps": [
            _om("1", "check G/S program track is enabled", "OM > Program Track",
                "In the OM view, enable Program Track.", gs_control="program_track=true"),
            _om("2", "check G/S uplink power is set", "OM > U/L Power",
                "In the OM view, check the uplink power (power_ul >= 50 dBm; below that "
                "TCs are released but not accepted).",
                gs_control="power_ul", run_if="U/L power below 50 dBm (power_ul < 50)"),
            _om("3", "check uplink band is selected (S / X)", "OM > U/L Band",
                "In the OM view, select the uplink band (S or X) whose on-board receiver "
                "is on (ttc_s_rx_status / ttc_x_rx_status). The band can only be changed "
                "while the carrier is off, and changing it requires a new sweep.",
                gs_control="band_ul",
                requires="Uplink carrier off (the band can only change while it is off)",
                note="Pick the band whose on-board receiver is on"),
            _om("4", "enable uplink carrier", "OM > U/L Carrier",
                "In the OM view, enable the uplink carrier.", gs_control="carrier_ul=on",
                requires="Elevation above 5 degrees"),
            _om("5", "perform sweep", "OM > Sweep",
                "In the OM view, run the carrier sweep.", gs_control="sweep=true",
                requires="Uplink carrier on (carrier_ul = on)"),
        ],
    },
    "Establish Downlink": {
        "summary": (
            "Bring up the downlink: uplink first, power on the on-board "
            "transmitter for the current band, select the TTC mode on the G/S."
        ),
        "steps": [
            _om("1", "check G/S program track is enabled", "OM > Program Track",
                "In the OM view, enable Program Track.", gs_control="program_track=true"),
            _sub("2", "establish uplink", "Establish Uplink",
                 run_if="Uplink not yet established"),
            _tc_by_band(
                "3",
                "power on the on-board transmitter for the band of the current ttc_mode "
                "(S_* -> S-band, X_* -> X-band)",
                {"S": ("TC_EPS_051", "eps_ttc_s_tx", "on"),
                 "X": ("TC_EPS_055", "eps_ttc_x_tx", "on")},
                run_if="On-board transmitter off for the current band",
            ),
            _om("4", "check TTC mode matches expected value, SNR and spectrum",
                "OM > D/L Spectrum",
                "Read the downlink spectrum in the OM view to determine the on-board TTC mode.",
                informational=True),
            _om("5", "check on-board TTC mode is selected on G/S", "OM > Mode",
                "In the OM view, set the G/S receive mode to match the on-board TTC mode.",
                gs_control="mode"),
        ],
    },
    "Enable Ranging": {
        "summary": "Enable ranging on the spacecraft and the ground station.",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink", run_if="No U/L Bit Lock"),
            _sub("2", "establish downlink", "Establish Downlink", run_if="No D/L Frame Lock"),
            _tc("3", "enable ranging in S/C", "TC_TTC_061", "ttc_ranging", "enabled"),
            _om("4", "enable ranging in G/S", "OM > Enable Ranging",
                "In the OM view, enable ranging.", gs_control="auto_range=true"),
        ],
    },
    "Enable Doppler": {
        "summary": "Enable coherent transponder and doppler measurement.",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink", run_if="No U/L Bit Lock"),
            _sub("2", "establish downlink", "Establish Downlink", run_if="No D/L Frame Lock"),
            _tc("3", "enable coherent transmitter in S/C", "TC_TTC_022", "ttc_coherent",
                "enabled"),
            _om("4", "enable doppler in G/S", "OM > Enable Doppler",
                "In the OM view, enable doppler.", gs_control="doppler_enabled=true"),
        ],
    },
    "Change TTC Mode": {
        "summary": "Set a new TTC mode on the spacecraft and match it on the ground station.",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink", run_if="No U/L Bit Lock"),
            _sub("2", "establish downlink", "Establish Downlink", run_if="No D/L Frame Lock"),
            _tc("3", "set desired TTC mode in S/C", "TC_TTC_00X", "ttc_mode",
                "<desired mode, e.g. S_Sup_LBR>"),
            _om("4", "set desired TTC mode in G/S", "OM > Mode",
                "In the OM view, set the G/S mode to the same TTC mode.", gs_control="mode"),
        ],
    },
    "Dump Onboard Memory": {
        "summary": "Establish the link and start an on-board memory dump.",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink",
                 run_if="Uplink not yet established"),
            _sub("2", "establish downlink", "Establish Downlink",
                 run_if="Downlink not yet established"),
            _tc("3", "enable memory dump", "TC_DHS_021", "dhs_mem_dump_enabled", "true"),
        ],
    },
    "Power on GNSS Receiver": {
        "summary": "Establish the link and power on the GNSS receiver (needs nominal OBSW).",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink",
                 run_if="Uplink not yet established"),
            _sub("2", "establish downlink", "Establish Downlink",
                 run_if="Downlink not yet established"),
            _tc("3", "power on GNSS receiver", "TC_PL_001", "pl_gnss_status", "on",
                requires="OBSW mode nominal (dhs_obsw_mode = nominal)"),
        ],
    },
    "Power off GNSS Receiver": {
        "summary": "Establish the link and power off the GNSS receiver (needs nominal OBSW).",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink",
                 run_if="Uplink not yet established"),
            _sub("2", "establish downlink", "Establish Downlink",
                 run_if="Downlink not yet established"),
            _tc("3", "power off GNSS receiver", "TC_PL_002", "pl_gnss_status", "off",
                requires="OBSW mode nominal (dhs_obsw_mode = nominal)"),
        ],
    },
    "Power on Camera": {
        "summary": "Establish the link and power on the camera (needs nominal OBSW).",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink",
                 run_if="Uplink not yet established"),
            _sub("2", "establish downlink", "Establish Downlink",
                 run_if="Downlink not yet established"),
            _tc("3", "power on camera", "TC_PL_011", "pl_camera_status", "on",
                requires="OBSW mode nominal (dhs_obsw_mode = nominal)"),
        ],
    },
    "Power off Camera": {
        "summary": "Establish the link and power off the camera (needs nominal OBSW).",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink",
                 run_if="Uplink not yet established"),
            _sub("2", "establish downlink", "Establish Downlink",
                 run_if="Downlink not yet established"),
            _tc("3", "power off camera", "TC_PL_012", "pl_camera_status", "off",
                requires="OBSW mode nominal (dhs_obsw_mode = nominal)"),
        ],
    },
    "Power on SDR": {
        "summary": "Establish the link and power on the SDR (needs nominal OBSW).",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink",
                 run_if="Uplink not yet established"),
            _sub("2", "establish downlink", "Establish Downlink",
                 run_if="Downlink not yet established"),
            _tc("3", "power on SDR", "TC_PL_021", "pl_sdr_status", "on",
                requires="OBSW mode nominal (dhs_obsw_mode = nominal)"),
        ],
    },
    "Power off SDR": {
        "summary": "Establish the link and power off the SDR (needs nominal OBSW).",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink",
                 run_if="Uplink not yet established"),
            _sub("2", "establish downlink", "Establish Downlink",
                 run_if="Downlink not yet established"),
            _tc("3", "power off SDR", "TC_PL_022", "pl_sdr_status", "off",
                requires="OBSW mode nominal (dhs_obsw_mode = nominal)"),
        ],
    },
    "Change AOCS Mode": {
        "summary": "Establish the link and set the AOCS pointing mode (Sun / Target / Nadir).",
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink",
                 run_if="Uplink not yet established"),
            _sub("2", "establish downlink", "Establish Downlink",
                 run_if="Downlink not yet established"),
            _tc("3", "set desired AOCS mode (Sun / Target / Nadir)", "TC_AOCS_00X", "aocs_mode",
                "<desired mode: SUN (TC_AOCS_001) | TARGET (TC_AOCS_002) | NADIR (TC_AOCS_003)>"),
        ],
    },
    "Ping Spacecraft": {
        "summary": (
            "Establish the uplink and ping the spacecraft (HPTC, works with TTC MCU in error)."
        ),
        "steps": [
            _sub("1", "establish uplink", "Establish Uplink",
                 run_if="Uplink not yet established"),
            _tc("2", "ping spacecraft", "TC_TTC_021", "ttc_ping", "",
                note="High-priority command; processed even with TTC MCU in error"),
        ],
    },
}


# --- lookup helpers ----------------------------------------------------------


def _normalise(name: str) -> str:
    """Fold a procedure name for tolerant matching."""
    name = re.sub(r"^\s*the[\s_-]+", "", name.lower())
    return "".join(ch for ch in name if ch.isalnum())


_NORMALISED = {_normalise(name): name for name in PROCEDURES}


def list_procedures() -> dict[str, Any]:
    """Return the available procedures with a one-line summary each."""
    return {
        "procedures": [
            {"name": name, "summary": proc["summary"]}
            for name, proc in PROCEDURES.items()
        ]
    }


def get_procedure(name: str) -> dict[str, Any]:
    """Look up a procedure by name; on a miss, list the valid names."""
    match = _NORMALISED.get(_normalise(name))
    if match is None:
        return {
            "error": f"No procedure named {name!r}.",
            "available": list(PROCEDURES.keys()),
        }
    proc = PROCEDURES[match]
    return {"name": match, "summary": proc["summary"], "steps": proc["steps"]}
