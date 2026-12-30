"""
Design rules parsing from KiCad project files (.kicad_pro).

KiCad 10.0 moved board-level design rules from ``.kicad_pcb`` s-expressions
into ``.kicad_pro`` JSON under ``board.design_settings.rules``.
This module reads and writes that section directly — no KiCad process
or kicad-cli is required.
"""

import json as _json
import logging
import math
import os
from typing import Any

import sexpdata

from kcaa.utils.atomic_io import atomic_write_text
from kcaa.utils.project_resolution import find_project_file

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# User-facing field names (MCP API) — these are the names the LLM sees.
# They map to the KiCad 10.0 ``board.design_settings.rules`` keys
# in the ``.kicad_pro`` JSON file.
_USER_FACING_DESIGN_RULE_FIELDS = frozenset(
    {
        "min_clearance",
        "min_groove_width",
        "min_connection_width",
        "min_track_width",
        "min_via_annular_width",
        "min_via_size",
        "min_through_drill",
        "min_microvia_size",
        "min_microvia_drill",
        "copper_edge_clearance",
        "hole_clearance",
        "hole_to_hole_min",
        "silk_clearance",
        "min_resolved_spokes",
        "min_silk_text_height",
        "min_silk_text_thickness",
    }
)

# Map user-facing name → KiCad 10.0 ``board.design_settings.rules`` JSON key.
_DESIGN_RULE_FIELD_MAP: dict[str, str] = {
    "min_clearance": "min_clearance",
    "min_groove_width": "min_groove_width",
    "min_connection_width": "min_connection",
    "min_track_width": "min_track_width",
    "min_via_annular_width": "min_via_annular_width",
    "min_via_size": "min_via_diameter",
    "min_through_drill": "min_through_hole_diameter",
    "min_microvia_size": "min_microvia_diameter",
    "min_microvia_drill": "min_microvia_drill",
    "copper_edge_clearance": "min_copper_edge_clearance",
    "hole_clearance": "min_hole_clearance",
    "hole_to_hole_min": "min_hole_to_hole",
    "silk_clearance": "min_silk_clearance",
    "min_resolved_spokes": "min_resolved_spokes",
    "min_silk_text_height": "min_text_height",
    "min_silk_text_thickness": "min_text_thickness",
}

# Reverse map: KiCad 10.0 key → user-facing name (for read-back).
_PRO_KEY_TO_USER: dict[str, str] = {v: k for k, v in _DESIGN_RULE_FIELD_MAP.items()}

# Defaults for the numeric design minimums KiCad 10.0.6 exposes in Board
# Setup; the solder mask/paste keys and ``use_height_for_length_calcs`` are
# intentionally excluded (pcbnew/board_design_settings.cpp, 10.0.6).  Used
# to bootstrap projects whose ``.kicad_pro`` predates that section.
_KICAD_DEFAULT_DESIGN_RULES: dict[str, float | int] = {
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


def _find_section(tree: list[Any], tag: str) -> list[Any] | None:
    """Return the first child list whose first element is *tag* (a Symbol).

    Returns None if no matching section is found.
    """
    tag_sym = sexpdata.Symbol(tag)
    for item in tree:
        if isinstance(item, list) and len(item) > 0 and item[0] == tag_sym:
            return item
    return None


def _dru_path(pcb_file: str) -> str:
    """Derive the .kicad_dru path from a .kicad_pcb path."""
    return pcb_file.replace(".kicad_pcb", ".kicad_dru")


# A malformed .kicad_dru fails with a sexpdata syntax error; those three
# exceptions derive straight from ``Exception``, not from ``ValueError``.
_DRU_PARSE_ERRORS = (
    OSError,
    ValueError,
    sexpdata.ExpectClosingBracket,
    sexpdata.ExpectNothing,
    sexpdata.ExpectSExp,
)


def _load_dru(dru_file: str) -> list[Any]:
    """Parse a .kicad_dru file and return its S-expression tree.

    Uses ``sexpdata.parse`` because dru files contain multiple top-level
    forms (``(version 1)`` + ``(rule ...)`` etc.), unlike .kicad_pcb
    which has a single ``(kicad_pcb ...)`` wrapper.
    """
    with open(dru_file, encoding="utf-8") as f:
        return sexpdata.parse(f.read())


def _save_dru(dru_file: str, data: list[Any]) -> str | None:
    """Write *data* to *dru_file*, creating a .bak backup first.

    Each top-level form in *data* is serialised on its own line so that
    the file can be round-tripped with ``sexpdata.parse``.

    :returns: Path to the backup file, or ``None`` if the file did not exist.
    :raises OSError: If the backup, write, sync, or rename fails.
    """
    lines = [sexpdata.dumps(item) for item in data]
    text = "\n".join(lines) + "\n"
    return atomic_write_text(dru_file, text, create_backup=True)


def _parse_dru_value(val: Any) -> float:
    """Parse a dru constraint value, stripping unit suffix (e.g. '0.4mm' → 0.4)."""
    s = _str_symbol(val)
    for unit in ("mm", "mil", "um", "nm", "inch", "in"):
        if s.endswith(unit):
            return float(s[: -len(unit)])
    return float(s)


def _format_dru_value(value: float) -> sexpdata.Symbol:
    """Format a constraint value for dru output, adding mm suffix."""
    return sexpdata.Symbol(f"{value}mm")


def _str_symbol(val: Any) -> str:
    """Convert a sexpdata Symbol to a plain string."""
    if isinstance(val, sexpdata.Symbol):
        return val.value()
    return str(val)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_effective_design_rules_from_file(pcb_file: str) -> dict[str, Any]:
    """Read all design rules and net classes for a PCB from its project file.

    Returns a unified view with three sections:

    * ``design_rules`` — global minimums from the project's
      ``board.design_settings.rules`` in ``.kicad_pro`` (KiCad 10.0+).
    * ``net_classes`` — per-netclass working values from the project's
      ``net_settings.classes``. Each entry has a ``nets`` list of
      assigned net names.
    * ``custom_rules`` — additional conditional constraints read from the
      board's ``.kicad_dru`` file. Each rule is
      ``{name, condition?, constraints: [{type, min?, max?, opt?, args?}],
      severity?}`` and lists every constraint the rule declares, in file
      order.

    All three layers are checked independently during DRC — violating
    any one of them triggers an error.

    The owning project is resolved by walking upward from the board path, so
    the returned rules may come from an ancestor project when the board sits
    below the project root.

    Args:
        pcb_file: Absolute path to the ``.kicad_pcb`` file.

    Returns:
        ``{"success": True, "design_rules": {...},
          "net_classes": [...], "custom_rules": [...]}`` on success. When the
        ``.kicad_dru`` file cannot be parsed, ``custom_rules`` is empty and
        ``note`` explains why; the project-derived sections are still returned.
    """
    result: dict[str, Any] = {"success": True}
    notes: list[str] = []

    pro_file = find_project_file(pcb_file)
    if pro_file is None:
        return {
            "success": False,
            "error": (
                f"No .kicad_pro project file found for {pcb_file!r}; "
                "create or save a project alongside the board"
            ),
        }

    # 1. Board constraints from .kicad_pro JSON
    try:
        with open(pro_file, encoding="utf-8") as f:
            pro_data = _json.load(f)
    except (FileNotFoundError, _json.JSONDecodeError, PermissionError) as exc:
        return {"success": False, "error": f"Cannot read project file: {exc}"}

    rules_raw = pro_data.get("board", {}).get("design_settings", {}).get("rules")
    if isinstance(rules_raw, dict):
        bc: dict[str, float] = {}
        for pro_key, value in rules_raw.items():
            if isinstance(value, int | float | bool):
                user_key = _PRO_KEY_TO_USER.get(pro_key)
                if user_key is not None:
                    bc[user_key] = float(value)
        if bc:
            result["design_rules"] = bc
        else:
            result["design_rules"] = {}
    else:
        result["design_rules"] = {}
        notes.append("No board.design_settings.rules found in project file.")

    # 2. Net classes from .kicad_pro
    try:
        from kcaa.utils.net_settings import get_net_classes_from_pro

        nc_result = get_net_classes_from_pro(pro_file)
        if nc_result.get("success"):
            result["net_classes"] = nc_result.get("classes", [])
        else:
            result["net_classes"] = []
            notes.append(nc_result.get("error", "Cannot read net classes"))
    except Exception as exc:
        result["net_classes"] = []
        notes.append(f"Cannot read net classes: {exc}")

    # 3. Custom rules from the board's .kicad_dru file
    cr_result = get_custom_rules_from_file(pcb_file)
    if cr_result.get("success"):
        result["custom_rules"] = cr_result.get("rules", [])
    else:
        result["custom_rules"] = []
        notes.append(f"Cannot read custom rules: {cr_result.get('error')}")

    # Add rule-layer semantics note (static, not per-file)
    notes.insert(
        0,
        (
            "Three layers checked independently: "
            "(1) design_rules — global hard minimums, apply to all objects; "
            "(2) net_classes — per-net working values, checked on top of board minimums "
            "(net class values can be stricter but not looser than board constraints); "
            "(3) custom_rules — conditional DRC rules that can override or augment "
            "the above. Violating any layer triggers a DRC error."
        ),
    )

    if notes:
        result["note"] = "; ".join(notes)

    return result


def update_design_rules_in_file(pro_file: str, updates: dict[str, float]) -> dict[str, Any]:
    """Update board-level design rule values in the ``.kicad_pro`` project file.

    Only fields present in *updates* are modified; all other fields
    and the rest of the file are left untouched.  A ``.bak`` backup
    is created automatically.

    Design rules are stored in ``board.design_settings.rules`` in the
    project file (KiCad 10.0+ format).  When that section is absent (older
    projects, or projects created headlessly), it is bootstrapped from
    KiCad 10's default values before *updates* are applied, so the caller
    is never blocked on opening Board Setup in KiCad.  Calling with an
    empty mapping on a project that lacks the section still writes the
    bootstrapped section; it is not a no-op.  Updating
    ``min_resolved_spokes`` stores an integer (non-integral input is
    truncated).

    Args:
        pro_file: Absolute path to the ``.kicad_pro`` file.
        updates: Mapping of user-facing field names (e.g.
                 ``"min_through_drill"``, ``"min_track_width"``)
                 to new values in millimeters.

    Returns:
        ``{"success": True, "updated": [...], ...}`` or an error dict.
        The ``bootstrapped`` key (``True``) and a defaults-based
        ``warning`` appear only when ``board.design_settings.rules`` had
        to be created.
    """
    # Validate field names
    invalid = [k for k in updates if k not in _USER_FACING_DESIGN_RULE_FIELDS]
    if invalid:
        return {"success": False, "error": f"Unknown design rule fields: {', '.join(invalid)}"}

    try:
        with open(pro_file, encoding="utf-8") as f:
            data = _json.load(f)
    except (FileNotFoundError, _json.JSONDecodeError, PermissionError) as exc:
        return {"success": False, "error": f"Cannot read project file: {exc}"}

    board = data.get("board")
    if not isinstance(board, dict):
        return {"success": False, "error": "No 'board' section in project file."}

    bootstrapped = False
    ds = board.get("design_settings")
    if not isinstance(ds, dict):
        ds = {}
        board["design_settings"] = ds
        bootstrapped = True

    rules = ds.get("rules")
    malformed_rules = "rules" in ds and not isinstance(rules, dict)
    if not isinstance(rules, dict):
        rules = dict(_KICAD_DEFAULT_DESIGN_RULES)
        ds["rules"] = rules
        bootstrapped = True

    changed: list[str] = []
    for user_key, value in updates.items():
        pro_key = _DESIGN_RULE_FIELD_MAP[user_key]
        old_val = rules.get(pro_key)
        if pro_key == "min_resolved_spokes":
            rules[pro_key] = int(value)
            unit = ""
        else:
            rules[pro_key] = float(value)
            unit = "mm"
        if bootstrapped:
            changed.append(f"{user_key}: default {old_val}{unit} → {value}{unit}")
        else:
            changed.append(f"{user_key}: {old_val}mm → {value}mm")

    if not changed and not bootstrapped:
        return {"success": True, "updated": [], "message": "No matching fields found to update."}

    try:
        bak_path = atomic_write_text(pro_file, _json.dumps(data, indent=2), create_backup=True)
    except OSError as exc:
        return {"success": False, "error": f"Failed to write project file: {exc}"}

    log.info("Updated design rules in %s: %s", pro_file, changed)
    if bootstrapped:
        log.info("Bootstrapped board.design_settings.rules in %s from KiCad defaults", pro_file)
        preamble = (
            "Created 'board.design_settings.rules' with KiCad 10 defaults "
            f"({len(_KICAD_DEFAULT_DESIGN_RULES)} fields); "
        )
        if malformed_rules:
            preamble += "replaced a malformed 'rules' block. Review the values before running DRC. "
        else:
            preamble += "review the values before running DRC. "
        return {
            "success": True,
            "updated": changed,
            "backup_path": bak_path,
            "bootstrapped": True,
            "warning": (
                preamble + f"Changes saved to {pro_file}. Reopen the project in KiCad "
                "for design rules to take effect."
            ),
        }

    return {
        "success": True,
        "updated": changed,
        "backup_path": bak_path,
        "warning": f"Changes saved to {pro_file}. Reopen the project in KiCad for design rules to take effect.",
    }


def get_custom_rules_from_file(pcb_file: str) -> dict[str, Any]:
    """Read custom design rules from the ``.kicad_dru`` file.

    KiCad 10.0 stores custom DRC rules in the .kicad_dru file, not in
    .kicad_pcb.  This function derives the dru path from the pcb path.

    Args:
        pcb_file: Absolute path to the ``.kicad_pcb`` file (used to
                  derive the ``.kicad_dru`` path).

    Returns:
        ``{"success": True, "rules": [...]}`` with a list of custom
        rule dicts, or an error dict.
    """
    dru_file = _dru_path(pcb_file)

    if not os.path.exists(dru_file):
        return {"success": True, "rules": [], "message": "No .kicad_dru file found."}

    try:
        tree = _load_dru(dru_file)
    except _DRU_PARSE_ERRORS as exc:
        return {"success": False, "error": str(exc)}

    rules: list[dict[str, Any]] = []
    for item in tree:
        if isinstance(item, list) and len(item) >= 2 and _str_symbol(item[0]) == "rule":
            try:
                rules.append(_parse_custom_rule(item))
            except (ValueError, TypeError, IndexError) as exc:
                # A half-parsed rule set would silently drop DRC checks.
                return {
                    "success": False,
                    "error": f"Cannot parse custom rule '{_str_symbol(item[1])}': {exc}",
                }

    return {"success": True, "rules": rules}


def _coerce_rule_number(label: str, value: Any) -> tuple[float | None, str | None]:
    """Validate one numeric rule slot.

    ``bool`` is rejected even though it is an ``int`` subclass: ``True``
    would otherwise silently write ``1mm``.  Non-finite values are
    rejected too — ``nanmm``/``infmm`` would corrupt the file.
    """
    if value is None:
        return None, None
    if isinstance(value, bool):
        return None, f"{label} must be a number, not a boolean."
    if not isinstance(value, int | float):
        return None, f"{label} must be a number, got {type(value).__name__}."
    number = float(value)
    if not math.isfinite(number):
        return None, f"{label} must be a finite number."
    return number, None


def add_custom_rule_to_file(
    pcb_file: str,
    name: str,
    condition: str,
    constraint_type: str,
    value: float | None = None,
    severity: str = "error",
    min: float | None = None,
    max: float | None = None,
) -> dict[str, Any]:
    """Append a custom design rule to the ``.kicad_dru`` file.

    KiCad 10.0 stores custom DRC rules in .kicad_dru.  If the file does
    not exist yet, it is created with a ``(version 1)`` header.

    Two mutually exclusive shapes are written:

    * ``value`` alone — ``(constraint <type> (min <value>mm))``, byte-identical
      to the single-value form this writer has always produced.
    * ``min`` and/or ``max`` — ``(constraint <type> (min <v>mm) (max <v>mm))``,
      omitting whichever bound was not given.  Both together are the
      length-tuning shape.

    Passing both ``value`` and a bound, or none of them, is a hard error and
    nothing is written.

    Args:
        pcb_file: Absolute path to the ``.kicad_pcb`` file (used to
                  derive the ``.kicad_dru`` path).
        name: Human-readable rule name (a Symbol, no quotes).
        condition: Lisp-style condition expression (e.g.
                   ``"A.NetClass == 'HV'"``).
        constraint_type: One of ``clearance``, ``track_width``, ``hole_size``,
                         ``annular_width``, ``length``, ``skew``, etc.
        value: Single constraint value in millimeters.  Mutually exclusive
            with ``min``/``max``.
        severity: ``"error"``, ``"warning"``, ``"ignore"``, or ``"exclusion"``.
        min: Lower bound in millimeters.
        max: Upper bound in millimeters.

    Returns:
        ``{"success": True, "rule": {...}, ...}`` or an error dict.
    """
    valid_severities = {"error", "warning", "ignore", "exclusion"}
    if severity not in valid_severities:
        return {
            "success": False,
            "error": f"Invalid severity '{severity}'. Must be one of {sorted(valid_severities)}.",
        }

    single_value, err = _coerce_rule_number("value", value)
    if err:
        return {"success": False, "error": err}
    lower, err = _coerce_rule_number("min", min)
    if err:
        return {"success": False, "error": err}
    upper, err = _coerce_rule_number("max", max)
    if err:
        return {"success": False, "error": err}

    has_value = single_value is not None
    has_bounds = lower is not None or upper is not None
    if has_value and has_bounds:
        return {
            "success": False,
            "error": (
                "Provide either 'value' or 'min'/'max', not both: "
                "a rule constraint carries one single value or explicit bounds."
            ),
        }
    if not has_value and not has_bounds:
        return {
            "success": False,
            "error": "Provide 'value', or at least one of 'min'/'max'.",
        }

    dru_file = _dru_path(pcb_file)

    # Load existing dru or create new tree
    if os.path.exists(dru_file):
        try:
            tree = _load_dru(dru_file)
        except _DRU_PARSE_ERRORS as exc:
            return {"success": False, "error": str(exc)}
    else:
        tree = [sexpdata.Symbol("version"), 1]

    # Build the new rule sexp in dru format:
    # (rule Name (condition "...") (constraint type (min 0.4mm)) (severity error))
    if has_bounds:
        bounds: list[Any] = []
        if lower is not None:
            bounds.append([sexpdata.Symbol("min"), _format_dru_value(lower)])
        if upper is not None:
            bounds.append([sexpdata.Symbol("max"), _format_dru_value(upper)])
        constraint_node: list[Any] = [
            sexpdata.Symbol("constraint"),
            sexpdata.Symbol(constraint_type),
            *bounds,
        ]
    else:
        constraint_node = [
            sexpdata.Symbol("constraint"),
            sexpdata.Symbol(constraint_type),
            [sexpdata.Symbol("min"), _format_dru_value(single_value)],
        ]
    rule_sexp: list[Any] = [
        sexpdata.Symbol("rule"),
        sexpdata.Symbol(name),
        [sexpdata.Symbol("condition"), condition],
        constraint_node,
        [sexpdata.Symbol("severity"), sexpdata.Symbol(severity)],
    ]
    tree.append(rule_sexp)

    try:
        bak_path = _save_dru(dru_file, tree)
    except OSError as exc:
        return {"success": False, "error": f"Failed to save dru file: {exc}"}

    constraint: dict[str, Any] = {"type": constraint_type}
    if has_bounds:
        if lower is not None:
            constraint["min"] = lower
        if upper is not None:
            constraint["max"] = upper
    else:
        constraint["min"] = single_value
    rule_dict = {
        "name": name,
        "condition": condition,
        "constraint": constraint,
        "severity": severity,
    }
    return {"success": True, "rule": rule_dict, "backup_path": bak_path}


def remove_custom_rule_from_file(pcb_file: str, rule_name: str) -> dict[str, Any]:
    """Remove a custom design rule by name from the ``.kicad_dru`` file.

    A ``.bak`` backup is created automatically.

    Args:
        pcb_file: Absolute path to the ``.kicad_pcb`` file (used to
                  derive the ``.kicad_dru`` path).
        rule_name: Name of the custom rule to remove (matches the ``name`` argument
                   from ``add_custom_rule``).

    Returns:
        ``{"success": True, "removed": rule_name, "backup_path": ...}`` or error.
    """
    dru_file = _dru_path(pcb_file)

    if not os.path.exists(dru_file):
        return {"success": False, "error": "No .kicad_dru file found."}

    try:
        tree = _load_dru(dru_file)
    except _DRU_PARSE_ERRORS as exc:
        return {"success": False, "error": str(exc)}

    removed = None
    new_tree: list[Any] = []
    for item in tree:
        if isinstance(item, list) and len(item) >= 2 and _str_symbol(item[0]) == "rule":
            if _str_symbol(item[1]) == rule_name:
                removed = item
                continue
        new_tree.append(item)

    if removed is None:
        return {"success": False, "error": f"Custom rule '{rule_name}' not found."}

    # Replace tree in-place
    tree.clear()
    tree.extend(new_tree)

    try:
        bak_path = _save_dru(dru_file, tree)
    except OSError as exc:
        return {"success": False, "error": f"Failed to save dru file: {exc}"}

    log.info("Removed custom rule '%s' from %s", rule_name, dru_file)
    return {"success": True, "removed": rule_name, "backup_path": bak_path}


# Constraint bound keys in a dru ``(constraint <type> (min|max|opt <val>))``.
_BOUND_KEYS = frozenset({"min", "max", "opt"})


def _parse_constraint(item: list[Any]) -> dict[str, Any]:
    """Parse a ``(constraint <type> ...)`` sexp into a dict.

    Handles the dru form ``(constraint clearance (min 0.4mm) (max 0.5mm))``
    where a constraint may carry any number of bounds, and the legacy flat
    form ``(constraint clearance min 0.4)``.  Every other element is kept
    under ``args``, rendered as a string, in file order.
    """
    con: dict[str, Any] = {"type": _str_symbol(item[1])}
    elems = item[2:]
    i = 0
    while i < len(elems):
        elem = elems[i]
        if isinstance(elem, list) and len(elem) >= 2 and _str_symbol(elem[0]) in _BOUND_KEYS:
            key = _str_symbol(elem[0])
            con[key] = _parse_dru_value(elem[1])
            i += 1
            continue
        key = _str_symbol(elem)
        if key in _BOUND_KEYS and i + 1 < len(elems):
            # Legacy flat form: ``min 0.4`` → key, value as siblings.
            con[key] = _parse_dru_value(elems[i + 1])
            i += 2
            continue
        con.setdefault("args", []).append(_str_symbol(elem))
        i += 1
    return con


def _parse_custom_rule(rule_sexp: list[Any]) -> dict[str, Any]:
    """Parse a single ``(rule ...)`` sexp into a dict.

    Every ``(constraint ...)`` child is parsed and kept, in file order, under
    ``constraints`` — a rule may declare more than one constraint.
    """
    rule: dict[str, Any] = {"name": _str_symbol(rule_sexp[1])}
    constraints: list[dict[str, Any]] = []

    for item in rule_sexp[2:]:
        if not isinstance(item, list) or len(item) < 2:
            continue
        tag = _str_symbol(item[0])
        if tag == "condition":
            rule["condition"] = item[1]
        elif tag == "severity":
            rule["severity"] = _str_symbol(item[1])
        elif tag == "constraint":
            constraints.append(_parse_constraint(item))

    if constraints:
        rule["constraints"] = constraints
    return rule
