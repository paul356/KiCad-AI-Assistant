"""Guard the supported LLM provider/API-format docs (issue #573).

Users must be able to see, before and while configuring the plugin, that only
four LLM API formats are implemented and that a custom endpoint must speak the
selected provider's format.  These checks are plain text parsing: no wx, no
KiCad, no network.
"""

from __future__ import annotations

from pathlib import Path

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
    # Each provider row names its wire format.
    assert "openai" in lowered and "chat completions" in lowered
    assert "anthropic" in lowered and "messages" in lowered
    assert "ollama" in lowered and ("native" in lowered or "原生" in lowered)
    assert "bedrock" in lowered and "invokemodel" in lowered


def test_plugin_ux_settings_panel_matches_supported_providers() -> None:
    section = _section(
        PLUGIN_UX.read_text(encoding="utf-8"),
        "## 7. Settings Panel",
    )
    lowered = section.lower()
    for token in _PLUGIN_UX_TOKENS:
        assert token in lowered, f"plugin_ux.md settings panel lacks {token!r}"
    assert "Server → Settings" in section
