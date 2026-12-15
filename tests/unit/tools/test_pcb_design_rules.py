"""
Unit tests for kcaa/utils/pcb_design_rules.py.

Tests the JSON-based design rules parser against synthetic .kicad_pro files.
No KiCad process is required.
"""

import json
import os

import pytest

from kcaa.utils.pcb_design_rules import (
    add_custom_rule_to_file,
    get_custom_rules_from_file,
    get_effective_design_rules_from_file,
    update_design_rules_in_file,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# A minimal-but-realistic .kicad_pcb template (no longer embeds custom_rules).
_PCB_TEMPLATE = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(generator_version "10.0")
\t(general
\t\t(thickness 1.6)
\t)
\t(setup
\t\t(design_rules
\t\t\t(min_clearance 0.2)
\t\t\t(min_track_width 0.15)
\t\t\t(min_via_size 0.6)
\t\t\t(min_through_drill 0.3)
\t\t\t(copper_edge_clearance 0.5)
\t\t\t(hole_clearance 0.25)
\t\t\t(silk_clearance 0.15)
\t\t)
\t)
\t(net "VCC")
\t(net "GND")
)
"""

# A .kicad_dru template with two custom rules (KiCad 10.0+ format).
_DRU_WITH_RULES = """(version 1)
(rule "High voltage"
\t(condition "A.NetClass == 'HV'")
\t(constraint clearance (min 1.0mm))
\t(severity error)
)
(rule "Fine tracks"
\t(condition "A.Type == 'track'")
\t(constraint track_width (min 0.1mm))
\t(severity warning)
)
"""

# A rule whose constraint carries all three bounds (KiCad length tuning shape).
_DRU_MULTI_BOUND = """(version 1)
(rule "Length match"
\t(condition "A.Type == 'track'")
\t(constraint length (min 42.5mm) (max 43.5mm) (opt 43mm))
)
"""

# One rule declaring three separate constraints, as the KiCad vme-wren demo does.
_DRU_MULTI_CONSTRAINT = """(version 1)
(rule "VME bus"
\t(condition "A.NetClass == 'VME'")
\t(constraint clearance (min 0.2mm))
\t(constraint hole_size (min 0.3mm))
\t(constraint via_diameter (min 0.6mm))
\t(severity error)
)
"""

# KiCad's real exporter emits a leading space before some bound names.
_DRU_SPACED_BOUND = """(version 1)
(rule "Diff pair"
\t(condition "A.Type == 'track'")
\t(constraint diff_pair_gap (min 0.1mm) ( max 1mm) (opt 0.16mm))
)
"""

# Legacy flat constraint syntax: key and value as siblings.
_DRU_LEGACY_FLAT = """(version 1)
(rule "Legacy single"
\t(condition "A.Type == 'track'")
\t(constraint clearance min 0.3)
)
(rule "Legacy multi"
\t(condition "A.Type == 'via'")
\t(constraint clearance min 0.3 max 0.5)
)
"""

# Constraint with no numeric bounds at all.
_DRU_DISALLOW = """(version 1)
(rule "No tracks or vias"
\t(condition "A.NetClass == 'MECH'")
\t(constraint disallow track via)
)
"""

# Malformed files: unbalanced parentheses, and a bound that is not a number.
_DRU_UNCLOSED = """(version 1)
(rule "Broken"
\t(condition "A.Type == 'track'")
\t(constraint clearance (min 0.2mm))
"""

_DRU_NON_NUMERIC = """(version 1)
(rule "Bad value"
\t(condition "A.Type == 'track'")
\t(constraint clearance (min foobar))
)
"""

# A PCB file with NO setup section at all.
_PCB_NO_SETUP = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(net "GND")
)
"""

# A PCB file WITH setup but NO design_rules subsection.
_PCB_SETUP_NO_DR = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(setup
\t\t(pad_to_mask_clearance 0.05)
\t)
\t(net "GND")
)
"""

# A PCB file with setup + design_rules section.
_PCB_WITH_SETUP = """(kicad_pcb
\t(version 20260206)
\t(generator "pcbnew")
\t(setup
\t\t(design_rules
\t\t\t(min_clearance 0.3)
\t\t)
\t)
\t(net "GND")
)
"""


def _write_pcb(content: str, dir_: str) -> str:
    """Write *content* to a temp .kicad_pcb file and return its path."""
    path = os.path.join(dir_, "test_board.kicad_pcb")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


def _write_dru(content: str, dir_: str, stem: str = "test_board") -> str:
    """Write *content* to a temp .kicad_dru file and return its path."""
    path = os.path.join(dir_, f"{stem}.kicad_dru")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


def _dru_with_constraint(constraint: str) -> str:
    """Build a one-rule dru body around a raw ``(constraint ...)`` form."""
    return f'(version 1)\n(rule "Shape"\n\t(condition "A.Type == \'track\'")\n\t{constraint}\n)\n'


def _make_mcp():
    """Register tools against a minimal MCP stand-in and capture them by name."""

    class _MockMCP:
        def __init__(self):
            self.tools: dict = {}

        def tool(self):
            def decorator(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorator

    return _MockMCP()


def _make_pro_rules(**kwargs: float) -> dict:
    """Build board.design_settings.rules dict from user-facing field names."""
    from kcaa.utils.pcb_design_rules import _DESIGN_RULE_FIELD_MAP

    return {_DESIGN_RULE_FIELD_MAP[k]: v for k, v in kwargs.items()}


def _write_pro(
    dir_: str,
    rules: dict | None = None,
    classes: list | None = None,
    stem: str = "test_board",
) -> str:
    """Write a .kicad_pro JSON file and return its path.

    Args:
        dir_: Temp directory.
        rules: Dict of ``board.design_settings.rules`` values (pro-key format).
               If an empty dict, the section is present but empty.
               If None, the section is populated with default values.
        classes: Optional list of net class dicts.
        stem: Base filename without extension.
    """
    if rules is None:
        rules = {
            "min_clearance": 0.2,
            "min_track_width": 0.15,
            "min_via_diameter": 0.6,
            "min_through_hole_diameter": 0.3,
            "min_copper_edge_clearance": 0.5,
            "min_hole_clearance": 0.25,
            "min_silk_clearance": 0.15,
        }
    data: dict = {
        "board": {
            "design_settings": {
                "rules": rules,
            },
        },
        "net_settings": {
            "classes": classes or [{"name": "Default", "clearance": 0.2, "track_width": 0.15}],
        },
    }
    path = os.path.join(dir_, f"{stem}.kicad_pro")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    return path


def _write_pro_without_rules(dir_: str, stem: str = "test_board") -> str:
    """Write a .kicad_pro JSON file with NO board.design_settings.rules section."""
    data: dict = {
        "board": {
            "design_settings": {},
        },
        "net_settings": {
            "classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.15}],
        },
    }
    path = os.path.join(dir_, f"{stem}.kicad_pro")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    return path


def _write_pcb_and_pro(pcb_content: str, dir_: str, rules: dict | None = None) -> str:
    """Write both .kicad_pcb and .kicad_pro files; return pcb path."""
    pcb = _write_pcb(pcb_content, dir_)
    _write_pro(dir_, rules=rules)
    return pcb


# ---------------------------------------------------------------------------
# Tests: get_effective_design_rules_from_file
# ---------------------------------------------------------------------------


class TestGetEffectiveDesignRules:
    """Tests for get_effective_design_rules_from_file."""

    def test_reads_all_known_fields(self, tmp_path):
        """All design_rule fields from the .kicad_pro JSON are parsed."""
        pcb = _write_pcb_and_pro(_PCB_TEMPLATE, str(tmp_path))

        result = get_effective_design_rules_from_file(pcb)

        assert result["success"] is True
        assert result["design_rules"]["min_clearance"] == 0.2
        assert result["design_rules"]["min_track_width"] == 0.15
        assert result["design_rules"]["min_via_size"] == 0.6
        assert result["design_rules"]["min_through_drill"] == 0.3
        assert result["design_rules"]["copper_edge_clearance"] == 0.5
        assert result["design_rules"]["hole_clearance"] == 0.25
        assert result["design_rules"]["silk_clearance"] == 0.15

    def test_no_setup_section(self, tmp_path, isolated_project_search):
        """When no owning project exists, returns an actionable error."""
        pcb = _write_pcb(_PCB_NO_SETUP, str(tmp_path))
        result = get_effective_design_rules_from_file(pcb)
        assert result["success"] is False
        assert pcb in result["error"]
        assert ".kicad_pro" in result["error"]
        assert "create or save" in result["error"]

    def test_reads_project_rules_for_board_in_subdirectory(self, tmp_path):
        """A board under a differently named project resolves the root .kicad_pro."""
        hardware = tmp_path / "hardware"
        hardware.mkdir()
        pcb = hardware / "main.kicad_pcb"
        pcb.write_text(_PCB_TEMPLATE)
        _write_pro(str(tmp_path), stem="aria")

        result = get_effective_design_rules_from_file(str(pcb))

        assert result["success"] is True
        assert result["design_rules"]["min_clearance"] == 0.2
        assert result["design_rules"]["min_track_width"] == 0.15

    def test_no_design_rules_subsection(self, tmp_path):
        """When design_settings.rules is missing, returns empty rules."""
        pcb = _write_pcb(_PCB_SETUP_NO_DR, str(tmp_path))
        # Write a .kicad_pro with no rules section
        _write_pro_without_rules(str(tmp_path))
        result = get_effective_design_rules_from_file(pcb)
        assert result["success"] is True
        assert result["design_rules"] == {}
        assert "note" in result

    def test_file_not_found(self):
        """Non-existent file returns error."""
        result = get_effective_design_rules_from_file("/nonexistent/pcb.kicad_pcb")

        assert result["success"] is False
        assert "error" in result

    def test_ignores_unknown_fields(self, tmp_path):
        """Unknown keys in board.design_settings.rules are silently skipped."""
        pcb = _write_pcb(_PCB_NO_SETUP, str(tmp_path))
        _write_pro(
            str(tmp_path),
            rules={
                "min_clearance": 0.2,
                "unknown_field": 999,
            },
        )

        result = get_effective_design_rules_from_file(pcb)

        assert result["success"] is True
        assert result["design_rules"]["min_clearance"] == 0.2
        assert "unknown_field" not in result["design_rules"]

    def test_broken_dru_keeps_project_rules(self, tmp_path):
        """An unparseable dru yields empty custom_rules and a note, not failure."""
        pcb = _write_pcb_and_pro(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_UNCLOSED, str(tmp_path))

        result = get_effective_design_rules_from_file(pcb)

        assert result["success"] is True
        assert result["custom_rules"] == []
        assert "Cannot read custom rules" in result["note"]
        assert result["design_rules"]["min_clearance"] == 0.2
        assert result["design_rules"]["min_track_width"] == 0.15
        assert len(result["net_classes"]) == 1
        assert result["net_classes"][0]["name"] == "Default"

    def test_tool_returns_dict_for_broken_dru(self, tmp_path):
        """The registered MCP tool reports the failure instead of raising."""
        from kcaa.tools.drc_tools import register_drc_tools

        mcp = _make_mcp()
        register_drc_tools(mcp)
        _write_pcb_and_pro(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_UNCLOSED, str(tmp_path))

        result = mcp.tools["get_effective_design_rules"](
            project_path=os.path.join(str(tmp_path), "test_board.kicad_pro")
        )

        assert isinstance(result, dict)
        assert result["success"] is True
        assert result["custom_rules"] == []


# ---------------------------------------------------------------------------
# Tests: update_design_rules_in_file
# ---------------------------------------------------------------------------


class TestUpdateDesignRules:
    """Tests for update_design_rules_in_file."""

    def test_updates_single_field(self, tmp_path):
        """Update one field and verify file was changed."""
        pro = _write_pro(str(tmp_path))

        result = update_design_rules_in_file(pro, {"min_clearance": 0.35})

        assert result["success"] is True
        assert len(result["updated"]) == 1
        assert "min_clearance" in result["updated"][0]
        assert result["backup_path"].endswith(".bak")

        # Re-read and verify
        rules = get_effective_design_rules_from_file(pro.replace(".kicad_pro", ".kicad_pcb"))
        assert rules["design_rules"]["min_clearance"] == 0.35
        # Unchanged fields stay the same
        assert rules["design_rules"]["min_track_width"] == 0.15

    def test_updates_multiple_fields(self, tmp_path):
        """Multiple fields can be updated in one call."""
        pro = _write_pro(str(tmp_path))

        result = update_design_rules_in_file(pro, {"min_clearance": 0.5, "min_track_width": 0.3})

        assert result["success"] is True
        assert len(result["updated"]) == 2

        rules = get_effective_design_rules_from_file(pro.replace(".kicad_pro", ".kicad_pcb"))
        assert rules["design_rules"]["min_clearance"] == 0.5
        assert rules["design_rules"]["min_track_width"] == 0.3

    def test_rejects_invalid_fields(self, tmp_path):
        """Unknown field names are rejected with an error."""
        pro = _write_pro(str(tmp_path))

        result = update_design_rules_in_file(pro, {"bad_field": 1.0})

        assert result["success"] is False
        assert "bad_field" in result["error"]

    def test_creates_backup(self, tmp_path):
        """Verify that a .bak file is created on update."""
        pro = _write_pro(str(tmp_path))

        update_design_rules_in_file(pro, {"min_clearance": 0.99})

        bak = pro + ".bak"
        assert os.path.exists(bak)
        # Backup contains original value (read JSON directly)
        import json as _json

        with open(bak) as f:
            bak_data = _json.load(f)
        assert bak_data["board"]["design_settings"]["rules"]["min_clearance"] == 0.2

    def test_bootstraps_missing_rules_section(self, tmp_path):
        """A project with design_settings but no rules section is bootstrapped."""
        pro = _write_pro_without_rules(str(tmp_path))
        requested = {"min_clearance": 0.2, "min_track_width": 0.2, "min_resolved_spokes": 4}

        result = update_design_rules_in_file(pro, requested)

        assert result["success"] is True
        assert result["bootstrapped"] is True
        assert "KiCad 10 defaults" in result["warning"]
        assert "min_clearance: default 0.0mm → 0.2mm" in result["updated"]
        assert "min_track_width: default 0.2mm → 0.2mm" in result["updated"]
        assert "min_resolved_spokes: default 2 → 4" in result["updated"]
        assert os.path.exists(pro + ".bak")

        with open(pro, encoding="utf-8") as f:
            stored = json.load(f)["board"]["design_settings"]["rules"]
        assert stored["min_clearance"] == 0.2
        assert stored["min_track_width"] == 0.2
        # Untouched fields keep KiCad's defaults.
        assert stored["min_via_diameter"] == 0.5
        assert stored["max_error"] == 0.005
        # Integer-valued rules stay JSON integers.
        assert stored["min_resolved_spokes"] == 4
        assert isinstance(stored["min_resolved_spokes"], int)

    def test_bootstrapped_rules_are_readable(self, tmp_path):
        """The bootstrapped defaults are readable through the routing-facing API."""
        pcb = _write_pcb(_PCB_SETUP_NO_DR, str(tmp_path))
        pro = _write_pro_without_rules(str(tmp_path))

        update_design_rules_in_file(pro, {"min_track_width": 0.2})

        result = get_effective_design_rules_from_file(pcb)
        assert result["success"] is True
        # Comes from the default table, not from the update.
        assert result["design_rules"]["min_clearance"] == 0.0
        assert result["design_rules"]["min_track_width"] == 0.2
        assert result["design_rules"]["min_via_size"] == 0.5
        assert result["design_rules"]["min_through_drill"] == 0.3

        # The router's clearance lookup must no longer deadlock on this project.
        from kcaa.router.router import _default_clearance

        _default_clearance(str(pcb), None)

    def test_bootstrap_writes_full_default_table(self, tmp_path):
        """Bootstrapping stores exactly the 17 KiCad defaults plus the update."""
        pro = _write_pro_without_rules(str(tmp_path))
        expected = {
            "min_clearance": 0.0,
            "min_connection": 0.0,
            "min_track_width": 0.2,
            "min_via_annular_width": 0.1,
            "min_via_diameter": 0.5,
            "min_through_hole_diameter": 0.3,
            "min_microvia_diameter": 0.2,
            "min_microvia_drill": 0.1,
            "min_hole_to_hole": 0.25,
            "min_hole_clearance": 0.25,
            "min_silk_clearance": 0.0,
            "min_groove_width": 0.0,
            "min_resolved_spokes": 2,
            "min_text_height": 0.8,
            "min_text_thickness": 0.08,
            "min_copper_edge_clearance": 0.5,
            "max_error": 0.005,
        }
        assert len(expected) == 17

        update_design_rules_in_file(pro, {"min_track_width": 0.3})

        with open(pro, encoding="utf-8") as f:
            stored = json.load(f)["board"]["design_settings"]["rules"]
        assert set(stored) == set(expected)
        assert stored == {**expected, "min_track_width": 0.3}

    def test_bootstraps_missing_design_settings(self, tmp_path):
        """A project with no design_settings block gets both levels created."""
        pro = os.path.join(str(tmp_path), "test_board.kicad_pro")
        with open(pro, "w", encoding="utf-8") as f:
            json.dump({"board": {}}, f)

        result = update_design_rules_in_file(pro, {"min_clearance": 0.25})

        assert result["success"] is True
        assert result["bootstrapped"] is True
        with open(pro, encoding="utf-8") as f:
            board = json.load(f)["board"]
        assert isinstance(board["design_settings"], dict)
        assert board["design_settings"]["rules"]["min_clearance"] == 0.25

    def test_bootstrap_with_empty_updates_still_writes_section(self, tmp_path):
        """An empty update on a rules-less project still persists the bootstrap."""
        pro = _write_pro_without_rules(str(tmp_path))

        result = update_design_rules_in_file(pro, {})

        assert result["success"] is True
        assert result["updated"] == []
        assert result["bootstrapped"] is True
        with open(pro, encoding="utf-8") as f:
            rules = json.load(f)["board"]["design_settings"]["rules"]
        assert isinstance(rules, dict)
        assert rules["min_via_diameter"] == 0.5

    def test_malformed_rules_block_is_replaced_with_warning(self, tmp_path):
        """A non-dict rules block is replaced and called out in the warning."""
        pro = os.path.join(str(tmp_path), "test_board.kicad_pro")
        with open(pro, "w", encoding="utf-8") as f:
            json.dump({"board": {"design_settings": {"rules": [1, 2, 3]}}}, f)

        result = update_design_rules_in_file(pro, {"min_clearance": 0.2})

        assert result["success"] is True
        assert result["bootstrapped"] is True
        assert "replaced a malformed 'rules' block" in result["warning"]
        with open(pro, encoding="utf-8") as f:
            stored = json.load(f)["board"]["design_settings"]["rules"]
        assert isinstance(stored, dict)
        assert stored["min_clearance"] == 0.2

    def test_existing_section_is_not_bootstrapped(self, tmp_path):
        """The normal update path keeps its original payload and warning."""
        pro = _write_pro(str(tmp_path))

        result = update_design_rules_in_file(pro, {"min_clearance": 0.3})

        assert result["success"] is True
        assert "bootstrapped" not in result
        assert "default" not in result["updated"][0]
        assert result["warning"] == (
            f"Changes saved to {pro}. Reopen the project in KiCad for design rules to take effect."
        )

    def test_board_section_missing_still_errors(self, tmp_path):
        """A project without a board section is rejected, not bootstrapped."""
        pro = os.path.join(str(tmp_path), "test_board.kicad_pro")
        with open(pro, "w", encoding="utf-8") as f:
            json.dump({"net_settings": {}}, f)

        result = update_design_rules_in_file(pro, {"min_clearance": 0.1})

        assert result["success"] is False
        assert "'board'" in result["error"]


# ---------------------------------------------------------------------------
# Tests: get_custom_rules_from_file
# ---------------------------------------------------------------------------


class TestGetCustomRules:
    """Tests for get_custom_rules_from_file."""

    def test_reads_multiple_rules(self, tmp_path):
        """Two custom rules are parsed with all fields."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_WITH_RULES, str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        assert len(result["rules"]) == 2

        r0 = result["rules"][0]
        assert r0["name"] == "High voltage"
        assert r0["condition"] == "A.NetClass == 'HV'"
        assert r0["constraints"][0]["type"] == "clearance"
        assert r0["constraints"][0]["min"] == 1.0
        assert r0["severity"] == "error"
        assert "constraint" not in r0

        r1 = result["rules"][1]
        assert r1["name"] == "Fine tracks"
        assert r1["severity"] == "warning"

    def test_parses_all_bounds_of_one_constraint(self, tmp_path):
        """A min/max/opt constraint yields all three bounds, not a ValueError."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_MULTI_BOUND, str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        (rule,) = result["rules"]
        assert rule["constraints"] == [{"type": "length", "min": 42.5, "max": 43.5, "opt": 43.0}]

    def test_keeps_every_constraint_of_a_rule_in_order(self, tmp_path):
        """Three constraints in one rule are all reported, in declaration order."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_MULTI_CONSTRAINT, str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        (rule,) = result["rules"]
        constraints = rule["constraints"]
        assert [(c["type"], c["min"]) for c in constraints] == [
            ("clearance", 0.2),
            ("hole_size", 0.3),
            ("via_diameter", 0.6),
        ]

    def test_parses_bound_with_leading_space(self, tmp_path):
        """``( max 1mm)`` — KiCad's real export shape — still yields max."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_SPACED_BOUND, str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        (rule,) = result["rules"]
        assert rule["constraints"] == [
            {"type": "diff_pair_gap", "min": 0.1, "max": 1.0, "opt": 0.16}
        ]

    def test_parses_legacy_flat_constraints(self, tmp_path):
        """Legacy ``min 0.3`` siblings parse, with and without more bounds."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_LEGACY_FLAT, str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        single, multi = result["rules"]
        assert single["constraints"] == [{"type": "clearance", "min": 0.3}]
        assert multi["constraints"] == [{"type": "clearance", "min": 0.3, "max": 0.5}]

    def test_keeps_non_numeric_constraint_args(self, tmp_path):
        """``disallow track via`` is reported under ``args``, not dropped."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_DISALLOW, str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        (rule,) = result["rules"]
        assert rule["constraints"] == [{"type": "disallow", "args": ["track", "via"]}]

    def test_nested_non_bound_list_goes_to_args(self, tmp_path):
        """A sub-list whose head is not a bound is kept as one stringified arg."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_dru_with_constraint("(constraint clearance (foo 1))"), str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        (rule,) = result["rules"]
        assert rule["constraints"] == [{"type": "clearance", "args": ["[Symbol('foo'), 1]"]}]

    def test_trailing_bound_key_without_value_goes_to_args(self, tmp_path):
        """A bare ``min`` with no following value is kept, not dropped."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_dru_with_constraint("(constraint clearance min)"), str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        (rule,) = result["rules"]
        assert rule["constraints"] == [{"type": "clearance", "args": ["min"]}]

    def test_three_element_constraint_reports_value_as_arg(self, tmp_path):
        """``(constraint clearance 0.4)`` keeps 0.4 under ``args`` as a string."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_dru_with_constraint("(constraint clearance 0.4)"), str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        (rule,) = result["rules"]
        assert rule["constraints"] == [{"type": "clearance", "args": ["0.4"]}]

    def test_rule_without_constraint_has_no_constraints_key(self, tmp_path):
        """A rule with no ``(constraint ...)`` child omits the key entirely."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(
            '(version 1)\n(rule "Bare"\n\t(condition "A.Type == \'track\'")\n)\n', str(tmp_path)
        )

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        assert result["rules"] == [{"name": "Bare", "condition": "A.Type == 'track'"}]

    def test_unclosed_parentheses_returns_error(self, tmp_path):
        """A syntactically broken dru returns an error dict instead of raising."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_UNCLOSED, str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is False
        assert "Not enough closing brackets" in result["error"]

    def test_non_numeric_bound_returns_error(self, tmp_path):
        """A bound whose value is not a number does not escape as an exception."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_NON_NUMERIC, str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is False
        assert "Bad value" in result["error"]

    def test_no_custom_rules(self, tmp_path):
        """When no .kicad_dru file, returns empty list."""
        pcb = _write_pcb(_PCB_WITH_SETUP, str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        assert result["rules"] == []
        assert ".kicad_dru" in result.get("message", "")

    def test_no_dru_file(self, tmp_path):
        """When no .kicad_dru file at all, returns empty list."""
        pcb = _write_pcb(_PCB_NO_SETUP, str(tmp_path))

        result = get_custom_rules_from_file(pcb)

        assert result["success"] is True
        assert result["rules"] == []


# ---------------------------------------------------------------------------
# Tests: add_custom_rule_to_file
# ---------------------------------------------------------------------------


class TestAddCustomRule:
    """Tests for add_custom_rule_to_file."""

    def test_adds_rule_to_existing_dru(self, tmp_path):
        """Rule is appended when .kicad_dru already has rules."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(_DRU_WITH_RULES, str(tmp_path))

        result = add_custom_rule_to_file(
            pcb, "Test rule", "A.NetName == 'CLK'", "clearance", 0.5, "warning"
        )

        assert result["success"] is True
        assert result["rule"]["name"] == "Test rule"
        backup = result.get("backup_path")
        assert backup is not None and backup.endswith(".bak")

        # Re-read and verify
        rules = get_custom_rules_from_file(pcb)
        assert len(rules["rules"]) == 3  # 2 original + 1 new
        new_rule = rules["rules"][-1]
        assert new_rule["name"] == "Test rule"
        assert new_rule["condition"] == "A.NetName == 'CLK'"
        assert new_rule["severity"] == "warning"

    def test_creates_dru_when_no_file(self, tmp_path):
        """Creates .kicad_dru when it doesn't exist."""
        pcb = _write_pcb(_PCB_WITH_SETUP, str(tmp_path))

        result = add_custom_rule_to_file(
            pcb, "New rule", "A.NetClass == 'Power'", "track_width", 0.25, "error"
        )

        assert result["success"] is True
        # No backup when file didn't exist
        assert result.get("backup_path") is None

        rules = get_custom_rules_from_file(pcb)
        assert len(rules["rules"]) == 1
        assert rules["rules"][0]["name"] == "New rule"

    def test_creates_dru_when_no_setup(self, tmp_path):
        """Creates .kicad_dru even when PCB has no setup section."""
        pcb = _write_pcb(_PCB_NO_SETUP, str(tmp_path))

        result = add_custom_rule_to_file(
            pcb, "First rule", "A.Type == 'via'", "annular_width", 0.15, "error"
        )

        assert result["success"] is True
        assert result.get("backup_path") is None

        rules = get_custom_rules_from_file(pcb)
        assert len(rules["rules"]) == 1

    def test_rejects_invalid_severity(self, tmp_path):
        """Invalid severity value is rejected."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))

        result = add_custom_rule_to_file(
            pcb, "Bad rule", "A.NetClass == 'X'", "clearance", 1.0, "critical"
        )  # invalid

        assert result["success"] is False
        assert "severity" in result["error"].lower()


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Tests: add_custom_rule_to_file — min/max bounds
# ---------------------------------------------------------------------------


class TestAddCustomRuleBounds:
    """``min``/``max`` bounds on a custom rule, and the single-value contract."""

    def test_both_bounds_round_trip_through_effective_rules(self, tmp_path):
        pcb = _write_pcb_and_pro(_PCB_TEMPLATE, str(tmp_path))

        result = add_custom_rule_to_file(
            pcb,
            "Length match",
            "A.Net == 'N1'",
            "length",
            min=40.0,
            max=42.0,
        )

        assert result["success"] is True
        assert result["rule"]["constraint"] == {"type": "length", "min": 40.0, "max": 42.0}

        effective = get_effective_design_rules_from_file(pcb)
        assert effective["success"] is True
        (rule,) = effective["custom_rules"]
        assert rule["constraints"] == [{"type": "length", "min": 40.0, "max": 42.0}]

    def test_min_only_omits_max(self, tmp_path):
        pcb = _write_pcb_and_pro(_PCB_TEMPLATE, str(tmp_path))

        result = add_custom_rule_to_file(pcb, "At least", "A.Net == 'N1'", "length", min=40.0)

        assert result["success"] is True
        rules = get_custom_rules_from_file(pcb)
        assert rules["rules"][0]["constraints"] == [{"type": "length", "min": 40.0}]

    def test_max_only_omits_min(self, tmp_path):
        pcb = _write_pcb_and_pro(_PCB_TEMPLATE, str(tmp_path))

        result = add_custom_rule_to_file(pcb, "At most", "A.Net == 'N1'", "length", max=42.0)

        assert result["success"] is True
        rules = get_custom_rules_from_file(pcb)
        assert rules["rules"][0]["constraints"] == [{"type": "length", "max": 42.0}]

    def test_single_value_form_is_unchanged(self, tmp_path):
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))

        result = add_custom_rule_to_file(pcb, "Single", "A.NetClass == 'HV'", "clearance", 0.4)

        assert result["success"] is True
        assert result["rule"]["constraint"] == {"type": "clearance", "min": 0.4}
        text = open(os.path.join(str(tmp_path), "test_board.kicad_dru"), encoding="utf-8").read()
        assert "(constraint clearance (min 0.4mm))" in text

    def test_positional_value_and_severity_still_work(self, tmp_path):
        """Existing positional callers keep their binding."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))

        result = add_custom_rule_to_file(
            pcb, "Legacy call", "A.NetClass == 'Power'", "track_width", 0.25, "warning"
        )

        assert result["success"] is True
        (rule,) = get_custom_rules_from_file(pcb)["rules"]
        assert rule["constraints"] == [{"type": "track_width", "min": 0.25}]
        assert rule["severity"] == "warning"

    def test_value_with_bounds_is_a_hard_error_and_writes_nothing(self, tmp_path):
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        dru = _write_dru(_DRU_WITH_RULES, str(tmp_path))
        before = open(dru, "rb").read()

        result = add_custom_rule_to_file(
            pcb, "Conflict", "A.Net == 'N1'", "length", value=41.0, min=40.0
        )

        assert result["success"] is False
        assert "not both" in result["error"]
        assert open(dru, "rb").read() == before

    def test_no_value_and_no_bounds_is_a_hard_error(self, tmp_path):
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        dru = _write_dru(_DRU_WITH_RULES, str(tmp_path))
        before = open(dru, "rb").read()

        result = add_custom_rule_to_file(pcb, "Empty", "A.Net == 'N1'", "length")

        assert result["success"] is False
        assert "min" in result["error"] and "max" in result["error"]
        assert open(dru, "rb").read() == before

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"value": True},
            {"min": False},
            {"max": True},
        ],
    )
    def test_booleans_are_not_numbers(self, tmp_path, kwargs):
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        dru = _write_dru(_DRU_WITH_RULES, str(tmp_path))
        before = open(dru, "rb").read()

        result = add_custom_rule_to_file(pcb, "Boolean", "A.Net == 'N1'", "length", **kwargs)

        assert result["success"] is False
        assert "boolean" in result["error"]
        assert open(dru, "rb").read() == before

    def test_tool_keeps_value_and_severity_in_place(self, tmp_path):
        """The public tool appends ``min``/``max``; it never moves ``severity``."""
        import inspect

        from kcaa.tools.drc_tools import register_drc_tools

        mcp = _make_mcp()
        register_drc_tools(mcp)
        fn = mcp.tools["add_custom_rule"]
        params = list(inspect.signature(fn).parameters)
        assert params == [
            "project_path",
            "name",
            "condition",
            "constraint_type",
            "value",
            "severity",
            "min",
            "max",
        ]

        pcb = _write_pcb_and_pro(_PCB_TEMPLATE, str(tmp_path))
        pro = os.path.join(str(tmp_path), "test_board.kicad_pro")
        result = fn(pro, "Tool rule", "A.Net == 'N1'", "length", None, "error", 40.0, 42.0)
        assert result["success"] is True
        (rule,) = get_custom_rules_from_file(pcb)["rules"]
        assert rule["constraints"] == [{"type": "length", "min": 40.0, "max": 42.0}]


# ---------------------------------------------------------------------------
# Tests: length bounds through the effective-rules reader (acceptance pin)
# ---------------------------------------------------------------------------


class TestLengthConstraintBounds:
    def test_length_bounds_read_back_as_min_and_max(self, tmp_path):
        """``(constraint length (min 40mm) (max 42mm))`` → {min: 40, max: 42}."""
        pcb = _write_pcb_and_pro(_PCB_TEMPLATE, str(tmp_path))
        _write_dru(
            '(version 1)\n(rule "Length match"\n'
            "\t(condition \"A.Net == 'N1'\")\n"
            "\t(constraint length (min 40mm) (max 42mm))\n)\n",
            str(tmp_path),
        )

        result = get_effective_design_rules_from_file(pcb)

        assert result["success"] is True
        (rule,) = result["custom_rules"]
        (constraint,) = rule["constraints"]
        assert constraint["type"] == "length"
        assert constraint["min"] == 40
        assert constraint["max"] == 42


class TestNetClassDiffPairFields:
    def test_diff_pair_fields_reach_effective_rules(self, tmp_path):
        """Netclass diff-pair dimensions are part of the effective-rules view."""
        pcb = _write_pcb(_PCB_TEMPLATE, str(tmp_path))
        _write_pro(
            str(tmp_path),
            classes=[
                {
                    "name": "Default",
                    "clearance": 0.2,
                    "track_width": 0.25,
                    "diff_pair_width": 0.2,
                    "diff_pair_gap": 0.2,
                    "diff_pair_via_gap": 0.25,
                }
            ],
        )

        result = get_effective_design_rules_from_file(pcb)

        assert result["success"] is True
        (default,) = result["net_classes"]
        assert default["diff_pair_width"] == 0.2
        assert default["diff_pair_gap"] == 0.2
        assert default["diff_pair_via_gap"] == 0.25
