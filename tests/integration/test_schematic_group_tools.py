"""Integration tests for schematic symbol group MCP tools.

Covers the retained group CRUD surface:
  - assign_symbols_to_group
  - list_symbol_groups
  - get_symbol_group

The tests start a real MCP server subprocess (plugin profile) and talk
to it over the streamable-http JSON-RPC transport.  Mutation tests use
tmp_path copies of the fixture schematic.

Run:
    uv run python -m pytest tests/integration/test_schematic_group_tools.py -v
"""

from __future__ import annotations

import itertools
import json
import os
import shutil
import socket
import subprocess
import sys
import time

import pytest

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
SCH_FIXTURE = os.path.join(FIXTURE_DIR, "test_schematic.kicad_sch")


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_port(port: int, timeout: float = 20.0, interval: float = 0.3) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(interval)
    return False


def _mcp_post(port: int, payload: dict, session_id: str | None = None) -> tuple[dict, str | None]:
    import urllib.request

    url = f"http://127.0.0.1:{port}/mcp"
    data = json.dumps(payload).encode()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["mcp-session-id"] = session_id

    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=30) as resp:
        returned_session_id = resp.headers.get("mcp-session-id", session_id)
        raw = resp.read().decode()

    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            json_str = line[len("data:") :].strip()
            if json_str:
                return json.loads(json_str), returned_session_id

    return json.loads(raw), returned_session_id


_call_id = itertools.count(900)


def _call_tool(port: int, session_id: str | None, name: str, arguments: dict) -> dict:
    response, _ = _mcp_post(
        port,
        {
            "jsonrpc": "2.0",
            "id": next(_call_id),
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        session_id,
    )
    assert "error" not in response, f"JSON-RPC error calling {name!r}: {response['error']}"
    result = response.get("result", {})
    content = result.get("content", [])
    text_block = next((c["text"] for c in content if c.get("type") == "text"), None)
    assert text_block is not None, f"No text content in tools/call response for {name!r}: {result}"
    if result.get("isError"):
        return {"error": text_block}
    return json.loads(text_block)


@pytest.fixture(scope="module")
def mcp_server():
    port = _find_free_port()
    env = os.environ.copy()
    env.update(
        {
            "MCP_TRANSPORT": "streamable-http",
            "MCP_PORT": str(port),
            "MCP_HOST": "127.0.0.1",
            "KICAD_MCP_PROFILE": "plugin",
        }
    )
    env.pop("http_proxy", None)
    env.pop("HTTP_PROXY", None)

    proc = subprocess.Popen(
        [sys.executable, "-m", "kcaa.server"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if not _wait_for_port(port, timeout=20):
        proc.terminate()
        proc.wait()
        pytest.skip("MCP server did not start — skipping schematic group integration tests")

    init_payload = {
        "jsonrpc": "2.0",
        "id": 0,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "schematic-group-integration-test", "version": "1"},
        },
    }
    try:
        _, session_id = _mcp_post(port, init_payload)
    except Exception as exc:
        proc.terminate()
        proc.wait()
        pytest.skip(f"MCP initialize failed: {exc}")

    yield port, session_id

    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _copy_sch(tmp_path, name: str = "test.kicad_sch") -> str:
    dst = tmp_path / name
    shutil.copy2(SCH_FIXTURE, dst)
    return str(dst)


class TestAssignListGet:
    GROUP = "int_test_power"

    def test_assign_and_list(self, mcp_server, tmp_path):
        port, sid = mcp_server
        sch = _copy_sch(tmp_path)
        r1 = _call_tool(
            port,
            sid,
            "assign_symbols_to_group",
            {"schematic_path": sch, "references": ["R1", "R2", "R3"], "group_name": self.GROUP},
        )
        assert sorted(r1["assigned"]) == ["R1", "R2", "R3"], r1
        assert r1["not_found"] == []
        assert os.path.isfile(r1["backup_path"])

        r2 = _call_tool(port, sid, "list_symbol_groups", {"schematic_path": sch})
        assert r2["group_count"] == 1
        group = r2["groups"][0]
        assert group["group_name"] == self.GROUP
        assert group["member_count"] == 3
        assert sorted(group["members"]) == ["R1", "R2", "R3"]

    def test_get_group_returns_members(self, mcp_server, tmp_path):
        port, sid = mcp_server
        sch = _copy_sch(tmp_path)
        _call_tool(
            port,
            sid,
            "assign_symbols_to_group",
            {"schematic_path": sch, "references": ["R1", "R4"], "group_name": "g1"},
        )
        r = _call_tool(port, sid, "get_symbol_group", {"schematic_path": sch, "group_name": "g1"})
        assert r["group_name"] == "g1"
        assert r["member_count"] == 2
        assert {m["reference"] for m in r["members"]} == {"R1", "R4"}
        assert r["anchor_ref"] in ("R1", "R4")
        assert r["bbox"]["min_x"] <= r["bbox"]["max_x"]

    def test_unassign_moves_to_empty_group(self, mcp_server, tmp_path):
        port, sid = mcp_server
        sch = _copy_sch(tmp_path)
        _call_tool(
            port,
            sid,
            "assign_symbols_to_group",
            {"schematic_path": sch, "references": ["R1"], "group_name": "g1"},
        )
        r = _call_tool(
            port,
            sid,
            "assign_symbols_to_group",
            {"schematic_path": sch, "references": ["R1"], "group_name": ""},
        )
        assert r["group_name"] == "(unassigned)"
        listed = _call_tool(port, sid, "list_symbol_groups", {"schematic_path": sch})
        assert listed["group_count"] == 0

    def test_reassign_to_new_group(self, mcp_server, tmp_path):
        port, sid = mcp_server
        sch = _copy_sch(tmp_path)
        _call_tool(
            port,
            sid,
            "assign_symbols_to_group",
            {"schematic_path": sch, "references": ["R1", "R2"], "group_name": "g1"},
        )
        _call_tool(
            port,
            sid,
            "assign_symbols_to_group",
            {"schematic_path": sch, "references": ["R2"], "group_name": "g2"},
        )
        g1 = _call_tool(port, sid, "get_symbol_group", {"schematic_path": sch, "group_name": "g1"})
        g2 = _call_tool(port, sid, "get_symbol_group", {"schematic_path": sch, "group_name": "g2"})
        assert {m["reference"] for m in g1["members"]} == {"R1"}
        assert {m["reference"] for m in g2["members"]} == {"R2"}


class TestErrorCases:
    def test_non_sch_file_returns_error(self, mcp_server, tmp_path):
        port, sid = mcp_server
        txt = tmp_path / "test.txt"
        txt.write_text("not a schematic")
        result = _call_tool(
            port,
            sid,
            "assign_symbols_to_group",
            {"schematic_path": str(txt), "references": ["R1"], "group_name": "g"},
        )
        assert "error" in result

    def test_nonexistent_file_returns_error(self, mcp_server):
        port, sid = mcp_server
        result = _call_tool(
            port,
            sid,
            "list_symbol_groups",
            {"schematic_path": "/nonexistent/file.kicad_sch"},
        )
        assert "error" in result

    def test_unknown_group_returns_error(self, mcp_server, tmp_path):
        port, sid = mcp_server
        sch = _copy_sch(tmp_path)
        result = _call_tool(
            port,
            sid,
            "get_symbol_group",
            {"schematic_path": sch, "group_name": "nonexistent"},
        )
        assert "error" in result

    def test_assign_nonexistent_references(self, mcp_server, tmp_path):
        port, sid = mcp_server
        sch = _copy_sch(tmp_path)
        result = _call_tool(
            port,
            sid,
            "assign_symbols_to_group",
            {"schematic_path": sch, "references": ["U99", "U100"], "group_name": "g"},
        )
        assert "error" in result
