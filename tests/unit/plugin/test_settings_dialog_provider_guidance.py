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
_REQUIRED_APPLY_FIELDS = {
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


def _try_class_literal(cls: ast.ClassDef, name: str):
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(stmt.value)
    return None


def _class_literal(cls: ast.ClassDef, name: str):
    value = _try_class_literal(cls, name)
    if value is None:
        pytest.fail(f"SettingsDialog has no class attribute {name!r}")
    return value


def _class_method(cls: ast.ClassDef, name: str) -> ast.FunctionDef:
    for stmt in cls.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name == name:
            return stmt
    pytest.fail(f"SettingsDialog has no method {name!r}")


def _self_attr(node: ast.expr) -> str | None:
    """``self._foo`` -> ``"_foo"``; anything else -> ``None``."""
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    ):
        return node.attr
    return None


def _is_static_text_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and ast.unparse(node.func) == "wx.StaticText"
    )


def _label_expressions(call: ast.Call) -> list[ast.expr]:
    """Candidate label arguments (positional or ``label=`` keyword)."""
    return list(call.args) + [kw.value for kw in call.keywords if kw.arg == "label"]


def _guidance_static_text(cls: ast.ClassDef) -> tuple[str, ast.Assign]:
    """Find the ``self.<attr> = wx.StaticText(..., self._PROVIDER_GUIDANCE)`` assignment."""
    build_ui = _class_method(cls, "_build_ui")
    matches: list[tuple[str, ast.Assign]] = []
    for node in ast.walk(build_ui):
        if not isinstance(node, ast.Assign) or not _is_static_text_call(node.value):
            continue
        if not any(
            _self_attr(expr) == "_PROVIDER_GUIDANCE" for expr in _label_expressions(node.value)
        ):
            continue
        for target in node.targets:
            attr = _self_attr(target)
            if attr is not None:
                matches.append((attr, node))
    assert len(matches) == 1, "expected one self.<attr> = wx.StaticText(..., _PROVIDER_GUIDANCE)"
    return matches[0]


def _method_calls_on_attr(node: ast.AST, attr: str, method: str) -> list[ast.Call]:
    """Every ``self.<attr>.<method>(...)`` call inside *node*."""
    return [
        sub
        for sub in ast.walk(node)
        if isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Attribute)
        and sub.func.attr == method
        and _self_attr(sub.func.value) == attr
    ]


def _is_provider_label(node: ast.AST) -> bool:
    if not _is_static_text_call(node):
        return False
    return any(
        isinstance(expr, ast.Constant) and expr.value == "LLM Provider:"
        for expr in _label_expressions(node)
    )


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


def test_guidance_is_visible_wrapped_and_added_before_provider_row() -> None:
    cls = _dialog_class()
    build_ui = _class_method(cls, "_build_ui")
    guidance_attr, _assignment = _guidance_static_text(cls)

    # The guidance must be wrapped to the dialog width (constant or literal).
    wrap_calls = _method_calls_on_attr(build_ui, guidance_attr, "Wrap")
    assert len(wrap_calls) == 1, "guidance StaticText must call Wrap(...)"
    widths = []
    for arg in list(wrap_calls[0].args) + [kw.value for kw in wrap_calls[0].keywords]:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, int):
            widths.append(arg.value)
        else:
            attr = _self_attr(arg)
            value = _try_class_literal(cls, attr) if attr else None
            if isinstance(value, int):
                widths.append(value)
    assert widths, "Wrap(...) width must be an integer or a SettingsDialog integer constant"
    assert 200 <= widths[0] <= _DIALOG_WIDTH

    # The guidance must be added to a sizer (spans the form)...
    adds = [
        call
        for call in ast.walk(build_ui)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "Add"
        and call.args
        and _self_attr(call.args[0]) == guidance_attr
    ]
    assert len(adds) == 1, "guidance StaticText must be added to a sizer"
    guidance_add = adds[0]

    # ...and appear before the Provider selector row, so it is visible on open.
    provider_adds = [
        call
        for call in ast.walk(build_ui)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "Add"
        and any(_is_provider_label(arg) for arg in call.args)
    ]
    assert len(provider_adds) == 1, "expected one sizer Add for the Provider label row"
    assert guidance_add.lineno < provider_adds[0].lineno, (
        "guidance must be added above the Provider selector row"
    )


def test_apply_to_persists_required_settings_fields() -> None:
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
    missing = _REQUIRED_APPLY_FIELDS - fields
    assert not missing, f"apply_to no longer persists: {sorted(missing)}"
