"""
Differential-pair detection and netclass resolution for PCB nets.

Two pair conventions are recognised and cross-checked:

1. **Net-name suffix** — ``..._P`` / ``..._N``.  Only this convention names
   the two electrical sides, so it is the source of ``role``.
2. **Explicit netclass marking** — either two netclasses whose names differ
   only by a ``_P`` / ``_N`` suffix (each holding exactly one net), or one
   netclass whose name contains ``DIFF`` or ``PAIR`` and that holds exactly
   two nets.  Anything ambiguous is left unpaired rather than guessed.

When both conventions apply they must agree on the partner; a net's pair is
only reported when the two sources do not contradict each other.

Net→netclass resolution mirrors the query tools: the project file's explicit
``net_settings.nets`` table wins, then the first matching
``netclass_patterns`` glob (``fnmatch``, case-sensitive).
"""

from __future__ import annotations

import fnmatch
import json
import re
from typing import Any

__all__ = [
    "load_net_settings",
    "pair_infos",
    "resolve_net_classes",
    "split_pair_suffix",
]

_PAIR_SUFFIX_RE = re.compile(r"^(?P<base>.+)_(?P<role>[PN])$")
_CLASS_PAIR_RE = re.compile(r"^(?P<base>.+)_(?P<role>[PN])$")
_PAIR_CLASS_HINT_RE = re.compile(r"DIFF|PAIR", re.IGNORECASE)


def split_pair_suffix(name: str) -> tuple[str, str] | None:
    """Return ``(base, "P"|"N")`` for a ``_P``/``_N`` net name, else ``None``."""
    match = _PAIR_SUFFIX_RE.match(name)
    if match is None:
        return None
    return match.group("base"), match.group("role")


def load_net_settings(pro_file: str) -> dict[str, Any] | None:
    """Return a project file's ``net_settings`` dict, or ``None``."""
    try:
        with open(pro_file, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    ns = data.get("net_settings")
    return ns if isinstance(ns, dict) else None


def resolve_net_classes(net_settings: dict[str, Any], net_names: list[str]) -> dict[str, str]:
    """Resolve each net's netclass from a project's ``net_settings``.

    Args:
        net_settings: The ``net_settings`` dict from a ``.kicad_pro``.
        net_names: Every net name to resolve.

    Returns:
        ``{net_name: netclass}`` for nets the project assigns; unassigned
        nets are absent from the dict.
    """
    ns = net_settings
    net_set = set(net_names)
    out: dict[str, str] = {}

    # Explicit per-net assignments win.
    for entry in ns.get("nets", []):
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        netclass = entry.get("netclass") or entry.get("class")
        if isinstance(name, str) and isinstance(netclass, str) and name in net_set:
            out[name] = netclass

    # Pattern assignments: first match wins.
    for pattern in ns.get("netclass_patterns", []):
        if not isinstance(pattern, dict):
            continue
        glob = pattern.get("pattern")
        netclass = pattern.get("netclass")
        if not isinstance(glob, str) or not isinstance(netclass, str):
            continue
        for name in net_set:
            if name not in out and fnmatch.fnmatchcase(name, glob):
                out[name] = netclass
    return out


def _numeric(fields: dict[str, Any], key: str) -> float | None:
    value = fields.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _name_pairs(net_set: set[str]) -> dict[str, tuple[str, str]]:
    """``{net: (partner, role)}`` from the ``_P``/``_N`` name convention."""
    out: dict[str, tuple[str, str]] = {}
    for name in net_set:
        split = split_pair_suffix(name)
        if split is None:
            continue
        base, role = split
        partner = f"{base}_{'N' if role == 'P' else 'P'}"
        if partner in net_set:
            out[name] = (partner, role)
    return out


def _netclass_pairs(
    net_to_class: dict[str, str],
    classes: dict[str, dict[str, Any]],
) -> dict[str, tuple[str, str | None, str | None]]:
    """``{net: (partner, role, netclass)}`` from explicit netclass marking."""
    nets_by_class: dict[str, list[str]] = {}
    for name, netclass in net_to_class.items():
        nets_by_class.setdefault(netclass, []).append(name)
    for members in nets_by_class.values():
        members.sort()

    out: dict[str, tuple[str, str | None, str | None]] = {}

    # Two classes named <base>_P and <base>_N, one net each.
    for class_name, members in nets_by_class.items():
        match = _CLASS_PAIR_RE.match(class_name)
        if match is None or len(members) != 1:
            continue
        role = match.group("role")
        other_name = f"{match.group('base')}_{'N' if role == 'P' else 'P'}"
        other_members = nets_by_class.get(other_name, [])
        if len(other_members) != 1 or other_name not in classes:
            continue
        net = members[0]
        partner = other_members[0]
        if net == partner:
            continue
        out[net] = (partner, role, class_name)
        out[partner] = (net, "N" if role == "P" else "P", other_name)

    # One class whose name marks it as a differential pair and that holds
    # exactly two nets.
    for class_name, members in nets_by_class.items():
        if len(members) != 2 or not _PAIR_CLASS_HINT_RE.search(class_name):
            continue
        first, second = members
        if first in out or second in out:
            continue
        first_split = split_pair_suffix(first)
        second_split = split_pair_suffix(second)
        if (
            first_split is not None
            and second_split is not None
            and first_split[1] != second_split[1]
        ):
            out[first] = (second, first_split[1], class_name)
            out[second] = (first, second_split[1], class_name)
        else:
            # No suffix tells the sides apart; the pair is still explicit.
            out[first] = (second, None, class_name)
            out[second] = (first, None, class_name)

    return out


def pair_infos(
    net_names: list[str],
    net_to_class: dict[str, str],
    classes: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Describe each net's differential-pair membership.

    Args:
        net_names: Every net on the board.
        net_to_class: Net→netclass resolution (see
            :func:`resolve_net_classes`).
        classes: Netclass name→raw class dict (``diff_pair_gap`` etc.).

    Returns:
        ``{net: {"pair", "role", "gap", "width", "pair_source"}}``.  On a
        contradiction between the two conventions, that net's ``pair`` and
        ``role`` are ``None`` and ``pair_conflict`` is ``True``; a partner
        agreement with contradictory roles keeps the pair, drops ``role``
        and sets ``pair_role_conflict``.
    """
    net_set = set(net_names)
    name_pairs = _name_pairs(net_set)
    class_pairs = _netclass_pairs(net_to_class, classes)
    default_fields = classes.get("Default", {})

    infos: dict[str, dict[str, Any]] = {}
    for net in net_names:
        pair: str | None = None
        role: str | None = None
        source: str | None = None
        conflict = False
        role_conflict = False

        if net in name_pairs:
            pair, role = name_pairs[net]
            source = "name"
        if net in class_pairs:
            class_partner, class_role, _ = class_pairs[net]
            if pair is None:
                pair, role, source = class_partner, class_role, "netclass"
            elif pair != class_partner:
                pair, role, source, conflict = None, None, None, True
            else:
                source = "name+netclass"
                if role is not None and class_role is not None and role != class_role:
                    role = None
                    role_conflict = True

        netclass = net_to_class.get(net)
        fields = classes.get(netclass, {}) if netclass is not None else default_fields
        info: dict[str, Any] = {
            "pair": pair,
            "role": role,
            "gap": _numeric(fields, "diff_pair_gap"),
            "width": _numeric(fields, "diff_pair_width"),
            "pair_source": source,
        }
        if conflict:
            info["pair_conflict"] = True
        if role_conflict:
            info["pair_role_conflict"] = True
        infos[net] = info
    return infos
