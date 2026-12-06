"""Regression tests for KiCad sheet-path net names in pattern recognition."""

from kcaa.utils.pattern_recognition import identify_filters

COMPONENTS = {
    "R1": {"value": "10k"},
    "C1": {"value": "100nF"},
}


def _rc_netlist(ground_name: str) -> dict:
    return {
        "SIG": [{"component": "R1", "pin": "1"}],
        "MID": [
            {"component": "R1", "pin": "2"},
            {"component": "C1", "pin": "1"},
        ],
        ground_name: [{"component": "C1", "pin": "2"}],
    }


def test_rc_low_pass_recognised_with_sheet_path_gnd():
    """``/GND`` must still mark the capacitor as grounded."""
    assert identify_filters(COMPONENTS, _rc_netlist("/GND")) == [
        {"type": "passive_filter", "subtype": "rc_low_pass", "components": ["R1", "C1"]}
    ]


def test_rc_low_pass_recognised_with_nested_sheet_path_gnd():
    assert identify_filters(COMPONENTS, _rc_netlist("/Sub/AGND")) == [
        {"type": "passive_filter", "subtype": "rc_low_pass", "components": ["R1", "C1"]}
    ]


def test_rc_low_pass_not_recognised_on_a_signal_net():
    assert identify_filters(COMPONENTS, _rc_netlist("/MID")) == []
