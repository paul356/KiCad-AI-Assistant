"""Unit tests for kcaa/tools/pcb_text_tools.py (issue #402).

Covers board-level ``gr_text`` CRUD: add/list round-trips, layer and
silkscreen-minimum rejection without writes, escaping, rotation/position
updates, single-item deletion, the post-write read-back verification and
the documented bbox estimate.
"""

import asyncio
import json
import os
import shutil

import pytest
import sexpdata

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
BOARD_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_with_text.kicad_pcb")
PRO_FIXTURE = os.path.join(FIXTURE_DIR, "test_board_with_text.kicad_pro")


class _MockMCP:
    def __init__(self):
        self.tools: dict = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _get_tools() -> dict:
    from kcaa.tools.pcb_text_tools import register_pcb_text_tools

    mock = _MockMCP()
    register_pcb_text_tools(mock)
    return mock.tools


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def tools():
    return _get_tools()


@pytest.fixture
def board_copy(tmp_path):
    """Copy the text fixture board plus its project file to a temp dir."""
    board = tmp_path / "test_board_with_text.kicad_pcb"
    pro = tmp_path / "test_board_with_text.kicad_pro"
    shutil.copy(BOARD_FIXTURE, board)
    shutil.copy(PRO_FIXTURE, pro)
    return str(board)


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _gr_text_nodes(path: str) -> list[list]:
    data = sexpdata.loads(_read_text(path))
    return [node for node in data if isinstance(node, list) and node and str(node[0]) == "gr_text"]


def _item(tools, path, uuid):
    result = _run(tools["pcb_list_text"](pcb_path=path))
    for item in result["items"]:
        if item["uuid"] == uuid:
            return item
    raise AssertionError(f"uuid {uuid} not listed")


# ---------------------------------------------------------------------------
# 1. add → list round-trip
# ---------------------------------------------------------------------------


def test_add_then_list_round_trip(tools, board_copy):
    result = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="HELLO", layer="F.SilkS", x=10, y=5)
    )
    assert "error" not in result
    assert result["uuid"]
    assert result["layer"] == "F.SilkS"
    assert result["at"] == {"x": 10.0, "y": 5.0, "rotation": 0.0}
    assert set(result["bbox"]) == {"x1", "y1", "x2", "y2"}
    assert result["pcb_path"] == board_copy
    assert result["backup_path"] == board_copy + ".bak"
    assert os.path.exists(result["backup_path"])

    listed = _run(tools["pcb_list_text"](pcb_path=board_copy))
    item = next(i for i in listed["items"] if i["uuid"] == result["uuid"])
    assert item["text"] == "HELLO"
    assert item["layer"] == "F.SilkS"
    assert item["at"] == result["at"]
    assert item["size"] == {"height": 1.0, "width": 1.0}
    assert item["thickness"] == pytest.approx(0.15)
    assert item["bold"] is False
    assert item["italic"] is False
    assert item["justify"] == []
    assert item["mirror"] is False
    assert item["locked"] is False
    assert set(item["bbox"]) == {"x1", "y1", "x2", "y2"}
    # 5 chars at 1.1 × size plus half the 0.15 mm stroke on each side.
    assert item["bbox"]["x2"] - item["bbox"]["x1"] == pytest.approx(5 * 1.1 + 0.15)
    assert _item(tools, board_copy, result["uuid"])["uuid"] == result["uuid"]
    assert listed["count"] == 8

    # center emits no justify clause at all.
    raw = _read_text(board_copy)
    node_line = next(line for line in raw.splitlines() if '"HELLO"' in line)
    assert "justify" not in node_line


def test_add_dry_run_writes_nothing(tools, board_copy):
    before = open(board_copy, "rb").read()
    result = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="DRY",
            layer="F.SilkS",
            x=5,
            y=5,
            dry_run=True,
        )
    )
    assert result["dry_run"] is True
    assert result["uuid"] is None
    assert result["backup_path"] is None
    assert set(result["bbox"]) == {"x1", "y1", "x2", "y2"}
    assert open(board_copy, "rb").read() == before
    assert not os.path.exists(board_copy + ".bak")


# ---------------------------------------------------------------------------
# 2. mirror defaults
# ---------------------------------------------------------------------------


def test_back_side_defaults_to_mirrored(tools, board_copy):
    result = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="BACK", layer="B.SilkS", x=10, y=10)
    )
    item = _item(tools, board_copy, result["uuid"])
    assert item["mirror"] is True
    node_line = next(line for line in _read_text(board_copy).splitlines() if '"BACK"' in line)
    assert "mirror" in node_line


def test_explicit_mirror_wins_and_front_defaults_false(tools, board_copy):
    back = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="BACK",
            layer="B.SilkS",
            x=10,
            y=10,
            mirror=False,
        )
    )
    assert _item(tools, board_copy, back["uuid"])["mirror"] is False

    front = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="FRONT", layer="F.SilkS", x=20, y=10)
    )
    assert _item(tools, board_copy, front["uuid"])["mirror"] is False

    explicit_front = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="FRONT2",
            layer="F.SilkS",
            x=30,
            y=10,
            mirror=True,
        )
    )
    assert _item(tools, board_copy, explicit_front["uuid"])["mirror"] is True


# ---------------------------------------------------------------------------
# 3. disallowed layers never write
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("layer", ["F.Cu", "B.Cu", "Edge.Cuts", "Margin", "F.CrtYd"])
def test_disallowed_layer_rejected_without_write(tools, board_copy, layer):
    before = open(board_copy, "rb").read()
    result = _run(tools["pcb_add_text"](pcb_path=board_copy, text="NOPE", layer=layer, x=1, y=1))
    assert "error" in result
    assert layer in result["error"]
    assert "not a text layer" in result["error"]
    assert "F.SilkS" in result["error"]
    assert open(board_copy, "rb").read() == before
    assert not os.path.exists(board_copy + ".bak")


# ---------------------------------------------------------------------------
# 4. silkscreen minimums
# ---------------------------------------------------------------------------


def test_explicit_size_below_silk_minimum_rejected(tools, board_copy):
    before = open(board_copy, "rb").read()
    result = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="TINY",
            layer="F.SilkS",
            x=5,
            y=5,
            size=(0.5, 0.5),
        )
    )
    assert result["error"].startswith("size 0.5 mm is below the silkscreen minimum 0.8 mm")
    assert "min_text_height" in result["error"]
    assert open(board_copy, "rb").read() == before

    # No minimum is enforced on fab layers.
    fab = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="TINY",
            layer="F.Fab",
            x=5,
            y=5,
            size=(0.5, 0.5),
        )
    )
    assert "error" not in fab
    assert _item(tools, board_copy, fab["uuid"])["size"] == {
        "height": 0.5,
        "width": 0.5,
    }


def test_explicit_thickness_below_silk_minimum_rejected(tools, board_copy):
    result = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="THIN",
            layer="F.SilkS",
            x=5,
            y=5,
            thickness=0.02,
        )
    )
    assert "thickness 0.02 mm is below the silkscreen minimum 0.08 mm" in result["error"]
    assert "min_text_thickness" in result["error"]


def test_omitted_size_clamps_up_to_project_minimum(tools, tmp_path, board_copy):
    pro = tmp_path / "test_board_with_text.kicad_pro"
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"]["rules"]["min_text_height"] = 2.5
    data["board"]["design_settings"]["rules"]["min_text_thickness"] = 0.2
    pro.write_text(json.dumps(data), encoding="utf-8")

    result = _run(tools["pcb_add_text"](pcb_path=board_copy, text="BIG", layer="F.SilkS", x=5, y=5))
    assert "error" not in result
    item = _item(tools, board_copy, result["uuid"])
    assert item["size"] == {"height": 2.5, "width": 2.5}
    assert item["thickness"] == pytest.approx(0.2)

    # An explicit default-sized item is below that project minimum.
    rejected = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="BIG",
            layer="F.SilkS",
            x=15,
            y=5,
            size=(1.0, 1.0),
        )
    )
    assert "below the silkscreen minimum 2.5 mm" in rejected["error"]


# ---------------------------------------------------------------------------
# 5. escaping
# ---------------------------------------------------------------------------


def test_quotes_backslash_and_newline_round_trip(tools, board_copy):
    text = 'a "quoted" \\ backslash\nsecond'
    result = _run(tools["pcb_add_text"](pcb_path=board_copy, text=text, layer="F.Fab", x=10, y=10))
    assert "error" not in result

    raw = _read_text(board_copy)
    node_line = next(line for line in raw.splitlines() if "quoted" in line)
    assert '\\"' in node_line
    assert "\\\\" in node_line
    assert "\\n" in node_line

    # The in-memory list and a fresh sexpdata parse both recover the string.
    assert _item(tools, board_copy, result["uuid"])["text"] == text
    nodes = [node for node in _gr_text_nodes(board_copy) if node[1] == text]
    assert len(nodes) == 1


# ---------------------------------------------------------------------------
# 6. rotation / position
# ---------------------------------------------------------------------------


def test_rotation_and_position_update(tools, board_copy):
    at_ninety = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="ROT",
            layer="F.SilkS",
            x=10,
            y=10,
            rotation=90,
        )
    )
    assert at_ninety["at"]["rotation"] == 90.0
    bbox90 = at_ninety["bbox"]

    at_zero = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="ROT",
            layer="F.SilkS",
            x=30,
            y=10,
            rotation=0,
        )
    )
    bbox0 = at_zero["bbox"]
    width0 = bbox0["x2"] - bbox0["x1"]
    height0 = bbox0["y2"] - bbox0["y1"]
    width90 = bbox90["x2"] - bbox90["x1"]
    height90 = bbox90["y2"] - bbox90["y1"]
    assert width90 == pytest.approx(height0)
    assert height90 == pytest.approx(width0)

    updated = _run(
        tools["pcb_update_text"](
            pcb_path=board_copy,
            uuid=at_ninety["uuid"],
            rotation=180,
            x=40,
            y=20,
        )
    )
    assert "error" not in updated
    assert updated["updated"] == {"x": 40.0, "y": 20.0, "rotation": 180.0}

    item = _item(tools, board_copy, at_ninety["uuid"])
    assert item["at"] == {"x": 40.0, "y": 20.0, "rotation": 180.0}
    assert item["uuid"] == at_ninety["uuid"]


# ---------------------------------------------------------------------------
# 7. update semantics
# ---------------------------------------------------------------------------


def test_update_changes_one_field_at_a_time(tools, board_copy):
    added = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="ORIGINAL", layer="F.SilkS", x=10, y=10)
    )
    uuid = added["uuid"]

    changed = _run(tools["pcb_update_text"](pcb_path=board_copy, uuid=uuid, text="UPDATED"))
    assert changed["updated"] == {"text": "UPDATED"}
    assert _item(tools, board_copy, uuid)["text"] == "UPDATED"

    changed = _run(tools["pcb_update_text"](pcb_path=board_copy, uuid=uuid, layer="F.Fab"))
    assert changed["updated"] == {"layer": "F.Fab"}
    assert _item(tools, board_copy, uuid)["layer"] == "F.Fab"

    changed = _run(tools["pcb_update_text"](pcb_path=board_copy, uuid=uuid, size=(1.5, 2.0)))
    assert changed["updated"] == {"size": {"height": 1.5, "width": 2.0}}
    assert _item(tools, board_copy, uuid)["size"] == {"height": 1.5, "width": 2.0}

    changed = _run(tools["pcb_update_text"](pcb_path=board_copy, uuid=uuid, justify="left top"))
    assert changed["updated"] == {"justify": ["left", "top"]}
    assert _item(tools, board_copy, uuid)["justify"] == ["left", "top"]

    # Style flags.
    changed = _run(
        tools["pcb_update_text"](
            pcb_path=board_copy, uuid=uuid, bold=True, italic=True, locked=True
        )
    )
    assert changed["updated"] == {"bold": True, "italic": True, "locked": True}
    item = _item(tools, board_copy, uuid)
    assert (item["bold"], item["italic"], item["locked"]) == (True, True, True)

    # Unknown uuid.
    missing = _run(
        tools["pcb_update_text"](
            pcb_path=board_copy, uuid="00000000-0000-0000-0000-000000000000", text="X"
        )
    )
    assert missing["error"] == ("No text item with uuid '00000000-0000-0000-0000-000000000000'")

    # Invalid target layer is rejected without a write.
    before = open(board_copy, "rb").read()
    rejected = _run(tools["pcb_update_text"](pcb_path=board_copy, uuid=uuid, layer="F.Cu"))
    assert "not a text layer" in rejected["error"]
    assert open(board_copy, "rb").read() == before


def test_update_dry_run_leaves_file_untouched(tools, board_copy):
    added = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="KEEP", layer="F.SilkS", x=10, y=10)
    )
    before = open(board_copy, "rb").read()
    result = _run(
        tools["pcb_update_text"](
            pcb_path=board_copy, uuid=added["uuid"], text="CHANGED", dry_run=True
        )
    )
    assert result["dry_run"] is True
    assert result["updated"] == {"text": "CHANGED"}
    assert result["backup_path"] is None
    assert open(board_copy, "rb").read() == before
    assert _item(tools, board_copy, added["uuid"])["text"] == "KEEP"


# ---------------------------------------------------------------------------
# 8. delete
# ---------------------------------------------------------------------------


def test_delete_removes_exactly_one_item(tools, board_copy):
    removed = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="BYE", layer="F.SilkS", x=10, y=10)
    )
    remaining = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="STAY", layer="F.SilkS", x=20, y=10)
    )
    texts_before = {node[1] for node in _gr_text_nodes(board_copy)}
    lines_before = len(
        [
            node
            for node in sexpdata.loads(_read_text(board_copy))
            if isinstance(node, list) and node and str(node[0]) == "gr_line"
        ]
    )

    result = _run(tools["pcb_delete_text"](pcb_path=board_copy, uuid=removed["uuid"]))
    assert "error" not in result
    assert result["removed"]["uuid"] == removed["uuid"]
    assert result["removed"]["text"] == "BYE"
    assert result["backup_path"] == board_copy + ".bak"

    texts_after = {node[1] for node in _gr_text_nodes(board_copy)}
    assert texts_after == texts_before - {"BYE"}
    assert "STAY" in texts_after
    assert _item(tools, board_copy, remaining["uuid"])["text"] == "STAY"
    lines_after = len(
        [
            node
            for node in sexpdata.loads(_read_text(board_copy))
            if isinstance(node, list) and node and str(node[0]) == "gr_line"
        ]
    )
    assert lines_after == lines_before


def test_delete_unknown_uuid_errors(tools, board_copy):
    result = _run(
        tools["pcb_delete_text"](pcb_path=board_copy, uuid="00000000-0000-0000-0000-000000000000")
    )
    assert result["error"] == ("No text item with uuid '00000000-0000-0000-0000-000000000000'")


# ---------------------------------------------------------------------------
# 9. post-write verification is live
# ---------------------------------------------------------------------------


def test_read_back_verification_detects_tampered_style(tools, board_copy, monkeypatch):
    from kcaa.tools import pcb_text_tools

    real_save_pcb = pcb_text_tools.save_pcb
    original = open(board_copy, "rb").read()

    def tampering_save(path, data):
        backup = real_save_pcb(path, data)
        # Simulate a writer that silently drops style tokens after saving.
        raw = _read_text(path)
        raw = raw.replace("(justify left top mirror)", "(justify left top)")
        raw = raw.replace(" bold", "")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(raw)
        return backup

    monkeypatch.setattr(pcb_text_tools, "save_pcb", tampering_save)

    result = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="VERIFY",
            layer="B.SilkS",
            x=10,
            y=10,
            bold=True,
            justify="left top",
        )
    )
    assert "error" in result
    assert "Post-write verification failed" in result["error"]
    assert "bold is False, expected True" in result["error"]
    assert "mirror is False, expected True" in result["error"]
    assert "the change was rolled back" in result["error"]
    # Rollback restored the exact pre-write bytes.
    assert open(board_copy, "rb").read() == original


def test_read_back_verification_detects_text_tamper(tools, board_copy, monkeypatch):
    from kcaa.tools import pcb_text_tools

    real_save_pcb = pcb_text_tools.save_pcb
    original = open(board_copy, "rb").read()

    def tampering_save(path, data):
        backup = real_save_pcb(path, data)
        raw = _read_text(path).replace('"VERIFY"', '"TAMPERED"')
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(raw)
        return backup

    monkeypatch.setattr(pcb_text_tools, "save_pcb", tampering_save)

    result = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="VERIFY", layer="F.SilkS", x=10, y=10)
    )
    assert "error" in result
    assert "Post-write verification failed" in result["error"]
    assert "text is 'TAMPERED'" in result["error"]
    assert "the change was rolled back" in result["error"]
    assert open(board_copy, "rb").read() == original


# ---------------------------------------------------------------------------
# 10. bbox model
# ---------------------------------------------------------------------------


def test_bbox_model_constants_drive_dimensions():
    from kcaa.utils.pcb_text_utils import _CHAR_ADVANCE_FACTOR, LINE_PITCH_FACTOR, text_bbox

    single = text_bbox("ABCD", 0.0, 0.0, 0.0, 1.0, 1.0, [])
    assert single["x2"] - single["x1"] == pytest.approx(4 * _CHAR_ADVANCE_FACTOR)
    assert single["y2"] - single["y1"] == pytest.approx(1.0)

    two_lines = text_bbox("AB\nCD", 0.0, 0.0, 0.0, 1.0, 1.0, [])
    assert two_lines["y2"] - two_lines["y1"] == pytest.approx(1.0 + LINE_PITCH_FACTOR)

    # Justification moves the anchor to the requested edge.
    left_top = text_bbox("AB", 10.0, 20.0, 0.0, 1.0, 1.0, ["left", "top"])
    assert left_top["x1"] == pytest.approx(10.0)
    assert left_top["y1"] == pytest.approx(20.0)
    assert left_top["x2"] == pytest.approx(10.0 + 2 * _CHAR_ADVANCE_FACTOR)
    assert left_top["y2"] == pytest.approx(21.0)


# ---------------------------------------------------------------------------
# User layers: UI aliases map to canonical file tokens and get declared
# ---------------------------------------------------------------------------


def test_user_drawings_alias_writes_canonical_layer(tools, board_copy):
    result = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="DWG", layer="User.Drawings", x=10, y=10)
    )
    assert "error" not in result
    assert result["layer"] == "User.Drawings"

    raw = _read_text(board_copy)
    # The file must use the canonical token; kicad-cli rejects the alias.
    # The fixture already carries one Dwgs.User text, so the added item
    # makes two canonical layer clauses and no alias spelling.
    assert '(layer "Dwgs.User")' in raw
    assert raw.count('(layer "Dwgs.User")') == 2
    assert '(layer "User.Drawings")' not in raw
    assert '(17 "Dwgs.User" user "User.Drawings")' in raw

    # Both the UI name and the file token filter to the same items.
    by_alias = _run(tools["pcb_list_text"](pcb_path=board_copy, layer="User.Drawings"))
    by_canonical = _run(tools["pcb_list_text"](pcb_path=board_copy, layer="Dwgs.User"))
    assert result["uuid"] in {item["uuid"] for item in by_alias["items"]}
    assert by_alias["count"] == by_canonical["count"] == 2
    assert all(item["layer"] == "User.Drawings" for item in by_alias["items"])


def test_user_layer_declared_once_and_round_trips(tools, board_copy):
    first = _run(tools["pcb_add_text"](pcb_path=board_copy, text="U1", layer="User.9", x=10, y=10))
    second = _run(tools["pcb_add_text"](pcb_path=board_copy, text="U2", layer="User.9", x=20, y=10))
    assert first["layer"] == second["layer"] == "User.9"

    raw = _read_text(board_copy)
    assert '(55 "User.9" user)' in raw
    assert raw.count('(55 "User.9" user)') == 1
    assert _item(tools, board_copy, first["uuid"])["layer"] == "User.9"
    assert _item(tools, board_copy, second["uuid"])["layer"] == "User.9"


def test_update_to_user_comments_writes_canonical_layer(tools, board_copy):
    added = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="NOTE", layer="F.SilkS", x=10, y=10)
    )
    changed = _run(
        tools["pcb_update_text"](pcb_path=board_copy, uuid=added["uuid"], layer="User.Comments")
    )
    assert changed["updated"] == {"layer": "User.Comments"}

    raw = _read_text(board_copy)
    assert '(layer "Cmts.User")' in raw
    assert '(19 "Cmts.User" user "User.Comments")' in raw
    assert _item(tools, board_copy, added["uuid"])["layer"] == "User.Comments"


# ---------------------------------------------------------------------------
# Element names inside text literals must survive the write path
# ---------------------------------------------------------------------------


def test_element_names_in_text_survive_add_and_update(tools, board_copy):
    text = "see (gr_line (start 0 0)) and (uuid abc) here"
    added = _run(tools["pcb_add_text"](pcb_path=board_copy, text=text, layer="F.SilkS", x=10, y=10))
    assert "error" not in added
    assert _item(tools, board_copy, added["uuid"])["text"] == text

    updated_text = "GND (net 3)"
    updated = _run(
        tools["pcb_update_text"](pcb_path=board_copy, uuid=added["uuid"], text=updated_text)
    )
    assert "error" not in updated

    assert _item(tools, board_copy, added["uuid"])["text"] == updated_text
    nodes = [node for node in _gr_text_nodes(board_copy) if node[1] == updated_text]
    assert len(nodes) == 1


# ---------------------------------------------------------------------------
# Missing / unparseable boards return error dicts instead of raising
# ---------------------------------------------------------------------------


def test_list_text_missing_board_returns_error(tools, tmp_path):
    result = _run(tools["pcb_list_text"](pcb_path=str(tmp_path / "missing.kicad_pcb")))
    assert result["error"].startswith("Failed to read PCB file:")


def test_list_text_unparseable_board_returns_error(tools, tmp_path):
    bad = tmp_path / "broken.kicad_pcb"
    bad.write_text("(kicad_pcb", encoding="utf-8")
    result = _run(tools["pcb_list_text"](pcb_path=str(bad)))
    assert result["error"].startswith("Failed to read PCB file:")


def test_update_text_missing_board_returns_error(tools, tmp_path):
    result = _run(
        tools["pcb_update_text"](pcb_path=str(tmp_path / "missing.kicad_pcb"), uuid="x", text="y")
    )
    assert result["error"].startswith("Failed to read PCB file:")


def test_delete_text_missing_board_returns_error(tools, tmp_path):
    result = _run(tools["pcb_delete_text"](pcb_path=str(tmp_path / "missing.kicad_pcb"), uuid="x"))
    assert result["error"].startswith("Failed to read PCB file:")


# ---------------------------------------------------------------------------
# Update validates the effective layer with the effective size
# ---------------------------------------------------------------------------


def test_update_layer_move_to_silk_checks_existing_size(tools, board_copy):
    added = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="SMALL",
            layer="F.Fab",
            x=10,
            y=10,
            size=(0.3, 0.3),
        )
    )
    assert "error" not in added
    before = open(board_copy, "rb").read()

    for target in ("F.SilkS", "B.SilkS"):
        result = _run(
            tools["pcb_update_text"](pcb_path=board_copy, uuid=added["uuid"], layer=target)
        )
        assert "below the silkscreen minimum 0.8 mm" in result["error"]
        assert "min_text_height" in result["error"]
        assert open(board_copy, "rb").read() == before

    # The same move succeeds once the size is raised in the same call.
    result = _run(
        tools["pcb_update_text"](
            pcb_path=board_copy,
            uuid=added["uuid"],
            layer="F.SilkS",
            size=(1.0, 1.0),
        )
    )
    assert "error" not in result
    assert result["updated"] == {
        "layer": "F.SilkS",
        "size": {"height": 1.0, "width": 1.0},
    }


# ---------------------------------------------------------------------------
# bbox: mirror anchoring and stroke inflation
# ---------------------------------------------------------------------------


def test_bbox_mirror_flips_horizontal_anchor():
    from kcaa.utils.pcb_text_utils import _CHAR_ADVANCE_FACTOR, text_bbox

    normal = text_bbox("AB", 10.0, 20.0, 0.0, 1.0, 1.0, ["left"])
    mirrored = text_bbox("AB", 10.0, 20.0, 0.0, 1.0, 1.0, ["left"], mirror=True)

    assert normal["x1"] == pytest.approx(10.0)
    assert normal["x2"] == pytest.approx(10.0 + 2 * _CHAR_ADVANCE_FACTOR)
    assert mirrored["x2"] == pytest.approx(10.0)
    assert mirrored["x1"] == pytest.approx(10.0 - 2 * _CHAR_ADVANCE_FACTOR)


def test_bbox_includes_half_stroke_on_every_side():
    from kcaa.utils.pcb_text_utils import text_bbox

    thin = text_bbox("AB", 0.0, 0.0, 0.0, 1.0, 1.0, [])
    thick = text_bbox("AB", 0.0, 0.0, 0.0, 1.0, 1.0, [], thickness=0.4)

    assert thick["x1"] == pytest.approx(thin["x1"] - 0.2)
    assert thick["x2"] == pytest.approx(thin["x2"] + 0.2)
    assert thick["y1"] == pytest.approx(thin["y1"] - 0.2)
    assert thick["y2"] == pytest.approx(thin["y2"] + 0.2)


def test_update_rolls_back_on_verification_failure(tools, board_copy, monkeypatch):
    added = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="KEEP", layer="F.SilkS", x=10, y=10)
    )
    original = open(board_copy, "rb").read()

    from kcaa.tools import pcb_text_tools

    real_save_pcb = pcb_text_tools.save_pcb

    def tampering_save(path, data):
        backup = real_save_pcb(path, data)
        raw = _read_text(path).replace('"CHANGED"', '"TAMPERED"')
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(raw)
        return backup

    monkeypatch.setattr(pcb_text_tools, "save_pcb", tampering_save)

    result = _run(tools["pcb_update_text"](pcb_path=board_copy, uuid=added["uuid"], text="CHANGED"))
    assert "Post-write verification failed" in result["error"]
    assert "text is 'TAMPERED'" in result["error"]
    assert "the change was rolled back" in result["error"]
    assert open(board_copy, "rb").read() == original


# ---------------------------------------------------------------------------
# Every style flag is verified and rolled back on tamper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "stripped"),
    [
        ("italic", " italic"),
        ("justify", "(justify left top)"),
        ("locked", "(locked yes)"),
    ],
)
def test_style_field_tamper_is_rejected_and_rolled_back(
    tools, board_copy, monkeypatch, field, stripped
):
    from kcaa.tools import pcb_text_tools

    real_save_pcb = pcb_text_tools.save_pcb
    original = open(board_copy, "rb").read()

    def tampering_save(path, data):
        backup = real_save_pcb(path, data)
        raw = _read_text(path).replace(stripped, "", 1)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(raw)
        return backup

    monkeypatch.setattr(pcb_text_tools, "save_pcb", tampering_save)

    result = _run(
        tools["pcb_add_text"](
            pcb_path=board_copy,
            text="STYLE",
            layer="F.SilkS",
            x=10,
            y=10,
            italic=True,
            justify="left top",
            locked=True,
        )
    )
    assert "Post-write verification failed" in result["error"]
    assert f"{field} is" in result["error"]
    assert "the change was rolled back" in result["error"]
    assert open(board_copy, "rb").read() == original


# ---------------------------------------------------------------------------
# Stored (not just requested) silk thickness is validated on update
# ---------------------------------------------------------------------------

_THIN_SILK_BOARD = """(kicad_pcb
	(version 20260206)
	(generator "pcbnew")
	(generator_version "10.0")
	(layers
		(0 "F.Cu" signal)
		(2 "B.Cu" signal)
		(5 "F.SilkS" user "F.Silkscreen")
	)
	(gr_text "THIN"
		(at 10 10)
		(layer "F.SilkS")
		(uuid "u-thin")
		(effects
			(font
				(size 1 1)
				(thickness 0.05)
			)
		)
	)
	(gr_text "AUTO"
		(at 20 10)
		(layer "F.SilkS")
		(uuid "u-auto")
		(effects
			(font
				(size 1 1)
			)
		)
	)
	(embedded_fonts no)
)
"""


def test_update_refuses_stored_subminimum_silk_thickness(tools, tmp_path):
    board = tmp_path / "thin.kicad_pcb"
    board.write_text(_THIN_SILK_BOARD, encoding="utf-8")
    (tmp_path / "thin.kicad_pro").write_text(
        json.dumps(
            {
                "board": {
                    "design_settings": {
                        "rules": {"min_text_height": 0.8, "min_text_thickness": 0.08}
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    before = open(board, "rb").read()

    refused = _run(tools["pcb_update_text"](pcb_path=str(board), uuid="u-thin", text="X"))
    assert "thickness 0.05 mm is below the silkscreen minimum 0.08 mm" in refused["error"]
    assert "min_text_thickness" in refused["error"]
    assert open(board, "rb").read() == before

    # A stored 0 thickness means KiCad's automatic stroke and is accepted.
    accepted = _run(tools["pcb_update_text"](pcb_path=str(board), uuid="u-auto", text="Y"))
    assert "error" not in accepted
    assert _item(tools, str(board), "u-auto")["text"] == "Y"


def test_update_layer_move_preserves_mirror_when_omitted(tools, board_copy):
    front = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="FRONT", layer="F.SilkS", x=10, y=10)
    )
    assert _item(tools, board_copy, front["uuid"])["mirror"] is False

    moved = _run(tools["pcb_update_text"](pcb_path=board_copy, uuid=front["uuid"], layer="B.SilkS"))
    assert "mirror" not in moved["updated"]
    assert _item(tools, board_copy, front["uuid"])["mirror"] is False

    back = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="BACK", layer="B.SilkS", x=20, y=10)
    )
    assert _item(tools, board_copy, back["uuid"])["mirror"] is True

    moved_back = _run(
        tools["pcb_update_text"](pcb_path=board_copy, uuid=back["uuid"], layer="F.SilkS")
    )
    assert "mirror" not in moved_back["updated"]
    assert _item(tools, board_copy, back["uuid"])["mirror"] is True

    # An explicit mirror wins over the preserved value, both ways.
    explicit_on = _run(
        tools["pcb_update_text"](
            pcb_path=board_copy, uuid=front["uuid"], layer="B.SilkS", mirror=True
        )
    )
    assert explicit_on["updated"]["mirror"] is True
    assert _item(tools, board_copy, front["uuid"])["mirror"] is True

    explicit_off = _run(
        tools["pcb_update_text"](pcb_path=board_copy, uuid=front["uuid"], mirror=False)
    )
    assert explicit_off["updated"]["mirror"] is False
    assert _item(tools, board_copy, front["uuid"])["mirror"] is False


def test_update_with_unchanged_values_writes_nothing(tools, board_copy):
    added = _run(
        tools["pcb_add_text"](pcb_path=board_copy, text="NOOP", layer="F.SilkS", x=10, y=10)
    )
    backup = board_copy + ".bak"
    assert os.path.exists(backup)
    os.remove(backup)  # start from a state with no backup present

    before_bytes = open(board_copy, "rb").read()
    before_mtime = os.stat(board_copy).st_mtime_ns

    result = _run(
        tools["pcb_update_text"](
            pcb_path=board_copy,
            uuid=added["uuid"],
            text="NOOP",
            layer="F.SilkS",
            x=10,
            y=10,
            rotation=0,
            size=(1.0, 1.0),
            thickness=0.15,
            bold=False,
            italic=False,
            justify="center",
            mirror=False,
            locked=False,
        )
    )

    assert "error" not in result
    assert result["updated"] == {}
    assert result["backup_path"] is None
    assert open(board_copy, "rb").read() == before_bytes
    assert os.stat(board_copy).st_mtime_ns == before_mtime
    assert not os.path.exists(backup)
