"""Unit tests for the operations-procedure catalogue."""

from __future__ import annotations

from atlas.backends.sim_ops_ng import procedures
from atlas.backends.sim_ops_ng.tools import TC_CATALOGUE


def test_list_procedures_matches_catalogue() -> None:
    listed = procedures.list_procedures()["procedures"]
    assert [p["name"] for p in listed] == list(procedures.PROCEDURES)
    assert all(p["summary"] for p in listed)


def test_get_procedure_tolerant_matching() -> None:
    for name in ("Establish Uplink", "establish uplink", "the establish-uplink", "EstablishUplink"):
        assert procedures.get_procedure(name)["name"] == "Establish Uplink"


def test_normalise_keeps_the_inside_a_word() -> None:
    # Only a separate leading "the" is dropped, so a name like "Thermal..." survives.
    assert procedures._normalise("Thermal Recovery") == "thermalrecovery"  # pylint: disable=protected-access
    assert procedures._normalise("the Thermal Recovery") == "thermalrecovery"  # pylint: disable=protected-access
    assert procedures._normalise("The_establish-uplink") == "establishuplink"  # pylint: disable=protected-access


def test_get_procedure_not_found() -> None:
    out = procedures.get_procedure("launch rocket")
    assert "error" in out and "Establish Uplink" in out["available"]


def test_sub_procedure_refs_resolve() -> None:
    for proc in procedures.PROCEDURES.values():
        for step in proc["steps"]:
            assert step["kind"] in ("tc", "om", "procedure")
            if step["kind"] == "procedure":
                assert step["ref"] in procedures.PROCEDURES


def test_tc_steps_use_catalogue_commands() -> None:
    # Every concrete TC a procedure sends is in the catalogue (placeholders like TC_TTC_00X aside).
    for proc in procedures.PROCEDURES.values():
        for step in proc["steps"]:
            if step["kind"] != "tc":
                continue
            variants = list(step["by_band"].values()) if "by_band" in step else [step]
            for v in variants:
                if v["command"].endswith("X"):
                    continue
                assert f"{v['command']} {v['control']}" in TC_CATALOGUE, v


def test_removed_ttc_tx_status_command_is_gone() -> None:
    assert "ttc_tx_status" not in TC_CATALOGUE
    downlink = procedures.get_procedure("Establish Downlink")["steps"]
    assert downlink[2]["by_band"]["S"]["command"] == "TC_EPS_051"
    assert downlink[2]["by_band"]["X"]["command"] == "TC_EPS_055"


def test_steps_separate_run_if_requires_and_note() -> None:
    # Steps carry the three distinct guards, never the old ambiguous `condition`.
    for proc in procedures.PROCEDURES.values():
        for step in proc["steps"]:
            assert "condition" not in step, step
            assert {"run_if", "requires", "note"} <= set(step), step
            assert not step["run_if"].lower().startswith("requires"), step
    camera = procedures.get_procedure("Power on Camera")["steps"][2]
    assert camera["run_if"] == "" and "nominal" in camera["requires"]
    ping = procedures.get_procedure("Ping Spacecraft")["steps"][1]
    assert ping["run_if"] == "" and ping["requires"] == "" and "High-priority" in ping["note"]


def test_catalogue_matches_mcs_order() -> None:
    assert list(procedures.PROCEDURES)[-2:] == ["Change AOCS Mode", "Ping Spacecraft"]


def _main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
