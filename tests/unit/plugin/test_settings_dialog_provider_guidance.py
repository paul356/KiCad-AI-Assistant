"""Guard the settings dialog's visible provider/API-format guidance (issue #573).

wx may not be installed in the test environment, so the dialog source is
inspected as an AST.  The guidance must be visible in the form (wrapped, not
tooltip-only), cover all four supported API formats and the unsupported
native-format limitation, and the dialog's provider choices and persisted
fields must stay unchanged.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_DIALOG = Path(__file__).resolve().parents[3] / "kicad_plugin" / "ui" / "settings_dialog.py"
_SOURCE = _DIALOG.read_text(encoding="utf-8")
_TREE = ast.parse(_SOURCE, filename=str(_DIALOG))
_DIALOG_WIDTH = 560

_EXPECTED_PROVIDERS = ["openai", "anthropic", "ollama", "bedrock"]
_EXPECTED_APPLY_FIELDS = {
    "llm_provider",
    "llm_api_key",
    "llm_model",
    "llm_supports_vision",
    "llm_base_url",
    "llm_aws_region",
    "llm_aws_access_key_id",
    "llm_aws_secret_access_key",
    "llm_aws_session_token",
    "llm_user_agent",
    "python_executable",
    "server_port",
    "mcp_tool_timeout_seconds",
    "show_tool_log",
    "llm_context_tokens",
    "llm_compact_threshold",
    "llm_compact_target_threshold",
    "llm_keep_recent_turns",
    "llm_max_tokens",
}


def _dialog_class() -> ast.ClassDef:
    """Return the real (wx-backed) SettingsDialog class, skipping the stub."""
    for node in ast.walk(_TREE):
        if isinstance(node, ast.ClassDef) and node.name == "SettingsDialog":
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "_PROVIDERS" for t in stmt.targets
                ):
                    return node
    pytest.fail("settings_dialog.py has no wx SettingsDialog class with _PROVIDERS")


def _class_literal(cls: ast.ClassDef, name: str):
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(stmt.value)
    pytest.fail(f"SettingsDialog has no class attribute {name!r}")


def _class_method(cls: ast.ClassDef, name: str) -> ast.FunctionDef:
    for stmt in cls.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name == name:
            return stmt
    pytest.fail(f"SettingsDialog has no method {name!r}")


def test_provider_choices_are_unchanged() -> None:
    cls = _dialog_class()
    assert _class_literal(cls, "_PROVIDERS") == _EXPECTED_PROVIDERS


def test_guidance_text_covers_all_supported_formats_and_limitations() -> None:
    cls = _dialog_class()
    guidance = _class_literal(cls, "_PROVIDER_GUIDANCE").lower()

    for provider in _EXPECTED_PROVIDERS:
        assert provider in guidance, f"guidance does not mention {provider!r}"
    for token in (
        "openai chat completions",
        "anthropic messages",
        "ollama native",
        "bedrock runtime native invokemodel",
        "custom endpoint",
        "not supported",
        "tool calling",
        "vision",
        "passed through",
    ):
        assert token in guidance, f"guidance lacks {token!r}"


def test_guidance_is_visible_wrapped_and_added_to_the_form() -> None:
    cls = _dialog_class()
    wrap = _class_literal(cls, "_GUIDANCE_WRAP")
    assert isinstance(wrap, int)
    assert 200 <= wrap <= _DIALOG_WIDTH

    build_ui = _class_method(cls, "_build_ui")
    source = ast.get_source_segment(_SOURCE, build_ui) or ""

    assert "self._provider_guidance = wx.StaticText(" in source
    assert "label=self._PROVIDER_GUIDANCE" in source
    assert "self._provider_guidance.Wrap(self._GUIDANCE_WRAP)" in source
    # Added to the scrolling form's outer sizer (full width, above the grid).
    assert "form.Add(self._provider_guidance" in source
    assert "form.Add(grid" in source
    # Placed near the top, before the Provider selector row.
    assert source.index("form.Add(self._provider_guidance") < source.index('label="LLM Provider:"')


def test_apply_to_persists_the_same_settings_fields() -> None:
    cls = _dialog_class()
    apply_to = _class_method(cls, "apply_to")
    fields = set()
    for node in ast.walk(apply_to):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "settings"
                ):
                    fields.add(target.attr)
    assert fields == _EXPECTED_APPLY_FIELDS
