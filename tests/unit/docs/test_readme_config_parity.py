"""Guard the localized docs against drifting from the canonical English README.

The Chinese README documents the same plugin settings as the English one, and
the plugin README is shipped inside the release archive, so it must not tell
installed users to run a source-checkout-only import.  These checks are plain
text parsing: no wx, no KiCad, no network.
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
README = REPO_ROOT / "README.md"
README_CN = REPO_ROOT / "README_CN.md"
PLUGIN_README = REPO_ROOT / "kicad_plugin" / "README.md"

_SETTINGS_HEADERS = {
    README: "| Setting | Description | Default |",
    README_CN: "| 设置项 | 说明 | 默认值 |",
}

_KEY_CELL = re.compile(r"^`([a-z][a-z0-9_]*)`$")
_CHECKOUT_QUALIFIER = re.compile(r"source checkout|checkout|源码检出|git clone", re.IGNORECASE)
_CHECKOUT_IMPORT = re.compile(r"\b(?:from|import)\s+kicad_plugin\b")


def _settings_keys(path: Path, header: str) -> list[str]:
    """Return the settings keys from the table introduced by *header*.

    Every row of the settings table starts with a backticked key in its first
    cell.  Parsing stops at the first row that does not, so tool-reference
    tables elsewhere in the README are never picked up.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    try:
        start = lines.index(header)
    except ValueError:
        pytest.fail(f"{path.name}: missing settings table header {header!r}")

    keys: list[str] = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        first_cell = line.strip().strip("|").split("|", 1)[0].strip()
        match = _KEY_CELL.match(first_cell)
        if match is None:
            break
        keys.append(match.group(1))
    return keys


def _section(text: str, heading: str) -> str:
    """Return *heading* and its body, up to the next level-two heading."""
    lines = text.splitlines()
    try:
        start = lines.index(heading)
    except ValueError:
        pytest.fail(f"missing section heading {heading!r}")
    for end in range(start + 1, len(lines)):
        if lines[end].startswith("## "):
            return "\n".join(lines[start:end])
    return "\n".join(lines[start:])


def test_settings_tables_document_the_same_keys():
    en_keys = _settings_keys(README, _SETTINGS_HEADERS[README])
    cn_keys = _settings_keys(README_CN, _SETTINGS_HEADERS[README_CN])

    assert len(en_keys) >= 12
    assert len(cn_keys) == len(set(cn_keys)), "duplicate key in README_CN settings table"
    assert set(cn_keys) == set(en_keys), (
        "README_CN settings table drifted from README: "
        f"missing={sorted(set(en_keys) - set(cn_keys))}, "
        f"extra={sorted(set(cn_keys) - set(en_keys))}"
    )


@pytest.mark.parametrize("readme", [README, README_CN], ids=["en", "cn"])
def test_readme_documents_amazon_bedrock(readme: Path):
    lines = readme.read_text(encoding="utf-8").splitlines()
    assert "### Amazon Bedrock" in lines


def test_readmes_qualify_schematic_reload_support():
    en = README.read_text(encoding="utf-8")
    cn = README_CN.read_text(encoding="utf-8")
    assert "Explicit tool to reload KiCad documents" in en
    assert "on KiCad 10 use manual File → Revert" in en
    assert "automatic end-of-turn refresh is PCB-only" in en
    assert "explicit `reload_kicad` tool can reload schematics when requested" in en
    assert "automatic end-of-turn refresh remains PCB-only" in en
    assert "显式重新加载文档的专用工具" in cn
    assert "KiCad 10 需手动 File → Revert" in cn
    assert "回合结束后的自动刷新仅限 PCB" in cn
    assert "显式调用 `reload_kicad` 工具可按请求重载原理图" in cn
    assert "回合结束后的自动刷新仍仅限 PCB" in cn


def test_plugin_development_snippet_is_checkout_scoped():
    section = _section(
        PLUGIN_README.read_text(encoding="utf-8"),
        "## Development",
    )

    first_import = _CHECKOUT_IMPORT.search(section)
    if first_import is None:
        return
    assert _CHECKOUT_QUALIFIER.search(section, 0, first_import.start()), (
        "kicad_plugin/README.md shows a `kicad_plugin.*` import without first "
        "restricting the Development snippet to a source checkout; installed "
        "plugin directories are themselves the package"
    )
