from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("mcp.server.mcpserver",
                    reason="the MCP extra is not installed (pip install -e .[mcp])")

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from openttdgen import mcp_server  # noqa: E402
from openttdgen.scnservice import ScnService  # noqa: E402
from test_scnservice import SL_VERSION, TOWN_NAMES, _synthetic_payload  # noqa: E402

from openttdgen.openttd.container import Container, write_container  # noqa: E402  isort:skip


@pytest.fixture
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write_container(tmp_path / "template.scn",
                    Container("none", SL_VERSION, 0, _synthetic_payload()))
    monkeypatch.setattr(mcp_server, "service",
                        mcp_server.Guarded(ScnService(roots=[tmp_path])))
    return tmp_path


def call(name: str, **kwargs):
    async def go():
        result = await mcp_server.mcp.call_tool(name, kwargs)
        return json.loads(result.content[0].text)
    return asyncio.run(go())


def test_every_tool_is_registered() -> None:
    names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert {"open_scn", "read_towns", "delete_town", "save_scn",
            "overview"} <= names
    for tool in asyncio.run(mcp_server.mcp.list_tools()):
        assert tool.description, "%s has no description for the client" % tool.name


def test_a_read_round_trips_through_the_server(served: Path) -> None:
    handle = call("open_scn", path="template.scn")["handle"]
    assert call("inspect_scn", handle=handle)["tile_types"]["house"] == 4
    rows = call("read_towns", handle=handle)["rows"]
    assert [r["name"] for r in rows] == list(TOWN_NAMES)


def test_delete_and_save_through_the_server(served: Path) -> None:
    handle = call("open_scn", path="template.scn")["handle"]
    assert call("delete_town", handle=handle, index=0)["applied_on_save"] is True
    saved = call("save_scn", handle=handle, out_path="out.scn")
    assert saved["towns"]["towns_after"] == 2
    assert saved["towns"]["tiles_remapped"] == 3


def test_expected_failures_keep_their_message(served: Path) -> None:
    with pytest.raises(ToolError, match="outside the allowed roots"):
        call("open_scn", path=str(served.parent / "elsewhere.scn"))

    handle = call("open_scn", path="template.scn")["handle"]
    with pytest.raises(ToolError, match="limit is 4096"):
        call("read_tiles", handle=handle, x=0, y=0, width=100, height=100)
    with pytest.raises(ToolError, match="outside 64x64 map"):
        call("read_tiles", handle=handle, x=999, y=0, width=2, height=2)
    with pytest.raises(ToolError, match="tiles from the map edge"):
        call("move_town", handle=handle, index=0, x=2, y=2)