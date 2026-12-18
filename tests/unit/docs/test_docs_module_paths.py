"""Guard docs against naming Python modules that do not exist.

Architecture trees and design notes drift faster than the code: a module can be
renamed, moved, or never land while the docs keep naming it.  Every
``kcaa/*.py`` path mentioned in the docs (top-level, ``utils/``, ``tools/``,
``router/``, …) must resolve to a real file, so a stale reference fails CI
instead of misleading readers.
"""

from __future__ import annotations

from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parents[3]
DOC_FILES = sorted((REPO_ROOT / "docs").rglob("*.md")) + [
    REPO_ROOT / "README.md",
    REPO_ROOT / "README_CN.md",
]

# Matches any repo path under kcaa/ ending in .py — top-level modules included
# (kcaa/server.py), not just the utils/ and tools/ subpackages.
_MODULE_PATH = re.compile(r"kcaa/[\w./-]+\.py")

# Planned files the docs intentionally name before they exist.  Each entry
# needs an explicit reason here; the paths this guard was introduced to catch
# (python_path.py, env.py, drc_history.py) must never be added.
ALLOWED_MISSING = {
    "kcaa/tools/vlm_route_feedback_tools.py": (
        "docs/plans/vlm-feedback-routing.md describes Plan B, a proposed "
        "integration that was not implemented"
    ),
    "kcaa/utils/ipc_drc.py": (
        "docs/drc-ipc-design.md is preserved historical design context; the IPC "
        "DRC module was deleted when run_drc_check moved to headless kicad-cli (#437)"
    ),
}

# Modules that were referenced by the docs but never existed.  They may not be
# exempted above: a reference to them must only pass if the module is created.
FORBIDDEN_PATHS = {
    "kcaa/utils/python_path.py",
    "kcaa/utils/env.py",
    "kcaa/utils/drc_history.py",
}

# Sample references that must keep matching, so the regex cannot quietly be
# narrowed back to a subpackage-only pattern (which once let a phantom
# top-level kcaa/config.py reference pass).
REGEX_SAMPLES = {
    "kcaa/config.py",  # top-level module
    "kcaa/server.py",  # top-level module
    "kcaa/utils/file_utils.py",  # utils subpackage
    "kcaa/tools/drc_tools.py",  # tools subpackage
    "kcaa/router/router.py",  # deeper subpackage
}


def _doc_references() -> list[tuple[Path, int, str]]:
    refs: list[tuple[Path, int, str]] = []
    for doc in DOC_FILES:
        for lineno, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for match in _MODULE_PATH.finditer(line):
                refs.append((doc, lineno, match.group(0)))
    return refs


def test_module_path_regex_covers_top_level_and_subpackages():
    """The scan pattern must see top-level kcaa/ modules, not only subpackages."""
    for sample in REGEX_SAMPLES:
        assert _MODULE_PATH.fullmatch(sample), (
            f"_MODULE_PATH no longer matches {sample!r}; the docs scan would "
            "silently ignore such references"
        )


def test_docs_reference_only_existing_modules():
    refs = _doc_references()
    assert refs, "no kcaa module paths found in the docs; the scan regex broke"

    missing = [
        (doc.relative_to(REPO_ROOT), lineno, module)
        for doc, lineno, module in refs
        if module not in ALLOWED_MISSING and not (REPO_ROOT / module).is_file()
    ]

    assert not missing, "docs reference non-existent modules:\n" + "\n".join(
        f"  {doc}:{lineno}: {module}" for doc, lineno, module in missing
    )


def test_ghost_modules_are_not_exempted():
    overlap = FORBIDDEN_PATHS & set(ALLOWED_MISSING)
    assert not overlap, f"never allowlist ghost modules: {sorted(overlap)}"


def test_allowlist_entries_still_referenced():
    """An allowlist entry whose reference is gone from the docs is stale rot."""
    referenced = {module for _, _, module in _doc_references()}
    stale = sorted(set(ALLOWED_MISSING) - referenced)
    assert not stale, (
        "ALLOWED_MISSING entries no longer appear in any doc; remove them "
        f"(and their reasons): {stale}"
    )
