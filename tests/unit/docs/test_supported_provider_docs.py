"""Guard the supported LLM provider/API-format docs (issue #573).

Users must be able to see, before and while configuring the plugin, that only
four LLM API formats are implemented and that a custom endpoint must speak the
selected provider's format.  These checks are plain text parsing: no wx, no
KiCad, no network.
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
README = REPO_ROOT / "README.md"
README_CN = REPO_ROOT / "README_CN.md"
PLUGIN_README = REPO_ROOT / "kicad_plugin" / "README.md"
PLUGIN_UX = REPO_ROOT / "docs" / "plugin" / "plugin_ux.md"

_PROVIDER_SECTION = {
    README: "### Supported LLM providers and API formats",
    README_CN: "### 支持的 LLM 提供商与 API 格式",
    PLUGIN_README: "### Supported LLM providers and API formats",
}

# Tokens each localized supported-provider section must carry.  The API names
# are product names and stay in English in both READMEs.
_ENGLISH_TOKENS = (
    "openai",
    "chat completions",
    "anthropic",
    "messages",
    "ollama",
    "native",
    "bedrock",
    "invokemodel",
    "custom",
    "not supported",
    "tool calling",
    "vision",
)
_CHINESE_TOKENS = (
    "openai",
    "chat completions",
    "anthropic",
    "messages",
    "ollama",
    "原生",
    "bedrock",
    "invokemodel",
    "自定义",
    "不支持",
    "工具调用",
    "图像",
)
_PLUGIN_UX_TOKENS = (
    "openai",
    "chat completions",
    "anthropic",
    "messages",
    "ollama",
    "native",
    "bedrock",
    "invokemodel",
    "custom",
    "not supported",
    "tool calling",
    "vision",
)

# Each provider's table row (not merely the prose bullets) must pair the
# provider with the API format it selects.
_ENGLISH_ROW_TOKENS = {
    "openai": ("chat completions",),
    "anthropic": ("messages",),
    "ollama": ("native",),
    "bedrock": ("invokemodel",),
}
_CHINESE_ROW_TOKENS = {
    "openai": ("chat completions",),
    "anthropic": ("messages",),
    "ollama": ("原生",),
    "bedrock": ("invokemodel",),
}
_PROVIDER_ROW = re.compile(r"^\|\s*`(openai|anthropic|ollama|bedrock)`\s*\|\s*(.*?)\s*\|\s*$")


def _provider_rows(section: str) -> dict[str, str]:
    rows: dict[str, str] = {}
    for line in section.splitlines():
        match = _PROVIDER_ROW.match(line.strip())
        if match:
            rows[match.group(1)] = match.group(2)
    return rows


def _section(text: str, heading: str) -> str:
    """Return *heading* and its body, up to the next heading of same/higher level."""
    lines = text.splitlines()
    try:
        start = lines.index(heading)
    except ValueError:
        pytest.fail(f"missing section heading {heading!r}")
    level = len(heading) - len(heading.lstrip("#"))
    for end in range(start + 1, len(lines)):
        line = lines[end]
        if line.startswith("#") and len(line) - len(line.lstrip("#")) <= level:
            return "\n".join(lines[start:end])
    return "\n".join(lines[start:])


@pytest.mark.parametrize(
    ("path", "heading", "tokens"),
    [
        (README, _PROVIDER_SECTION[README], _ENGLISH_TOKENS),
        (README_CN, _PROVIDER_SECTION[README_CN], _CHINESE_TOKENS),
        (PLUGIN_README, _PROVIDER_SECTION[PLUGIN_README], _ENGLISH_TOKENS),
    ],
    ids=["README", "README_CN", "PLUGIN_README"],
)
def test_supported_providers_section_lists_formats_and_limits(
    path: Path, heading: str, tokens: tuple[str, ...]
) -> None:
    section = _section(path.read_text(encoding="utf-8"), heading)
    lowered = section.lower()
    for token in tokens:
        assert token in lowered, f"{path.name}: supported-provider section lacks {token!r}"
    assert "Server → Settings" in section


@pytest.mark.parametrize(
    ("path", "heading", "row_tokens"),
    [
        (README, _PROVIDER_SECTION[README], _ENGLISH_ROW_TOKENS),
        (README_CN, _PROVIDER_SECTION[README_CN], _CHINESE_ROW_TOKENS),
        (PLUGIN_README, _PROVIDER_SECTION[PLUGIN_README], _ENGLISH_ROW_TOKENS),
    ],
    ids=["README", "README_CN", "PLUGIN_README"],
)
def test_supported_providers_table_maps_each_provider_to_its_api_format(
    path: Path, heading: str, row_tokens: dict[str, tuple[str, ...]]
) -> None:
    section = _section(path.read_text(encoding="utf-8"), heading)
    rows = _provider_rows(section)
    assert set(rows) == set(row_tokens), (
        f"{path.name}: supported-provider table rows drifted; got {sorted(rows)}"
    )
    for provider, tokens in row_tokens.items():
        row = rows[provider].lower()
        for token in tokens:
            assert token in row, (
                f"{path.name}: `{provider}` table row does not name {token!r}: {rows[provider]!r}"
            )


def test_plugin_ux_settings_panel_matches_supported_providers() -> None:
    section = _section(
        PLUGIN_UX.read_text(encoding="utf-8"),
        "## 7. Settings Panel",
    )
    lowered = section.lower()
    for token in _PLUGIN_UX_TOKENS:
        assert token in lowered, f"plugin_ux.md settings panel lacks {token!r}"
    assert "Server → Settings" in section
