"""Unit tests for MCP_DISABLE_DESTRUCTIVE_TOOLS.

With the switch on, tools annotated ``destructive_hint=True`` (permanent
deletes) disappear from ``tools/list`` and are refused in ``tools/call``;
everything else, including recoverable operations like moving to trash, is
untouched. With the switch off (the default) nothing changes.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.errors import NextcloudMCPServer

pytestmark = pytest.mark.unit

_KEY = "MCP_DISABLE_DESTRUCTIVE_TOOLS"


@pytest.fixture
def set_flag():
    """Set the switch to a raw value, then restore the default."""

    def _apply(value) -> None:
        set_override(_KEY, value)
        _reload_config()

    yield _apply
    set_override(_KEY, _DEFAULTS[_KEY.lower()])
    _reload_config()


def _server() -> NextcloudMCPServer:
    """One permanent delete, one recoverable trash, one read."""
    mcp = NextcloudMCPServer("test")

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True))
    async def nc_notes_delete_note() -> str:
        return "deleted"

    @mcp.tool(annotations=ToolAnnotations(idempotent_hint=False))
    async def collectives_trash_page() -> str:
        return "trashed"

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def nc_notes_get_note() -> str:
        return "note"

    return mcp


async def test_off_by_default_lists_everything():
    names = {tool.name for tool in await _server().list_tools()}

    assert names == {
        "nc_notes_delete_note",
        "collectives_trash_page",
        "nc_notes_get_note",
    }


async def test_on_hides_only_destructive_tools(set_flag):
    set_flag(True)

    names = {tool.name for tool in await _server().list_tools()}

    assert names == {"collectives_trash_page", "nc_notes_get_note"}


async def test_on_refuses_a_destructive_call_from_a_stale_tool_list(set_flag):
    set_flag(True)

    with pytest.raises(ToolError) as exc_info:
        await _server().call_tool("nc_notes_delete_note", {})

    assert "MCP_DISABLE_DESTRUCTIVE_TOOLS" in str(exc_info.value)


async def test_on_still_runs_recoverable_and_read_tools(set_flag):
    set_flag(True)
    mcp = _server()

    trashed = await mcp.call_tool("collectives_trash_page", {})
    note = await mcp.call_tool("nc_notes_get_note", {})

    assert not trashed.is_error
    assert not note.is_error


@pytest.mark.parametrize("value", ["true", "1", True])
async def test_env_spellings_turn_it_on(set_flag, value):
    set_flag(value)

    names = {tool.name for tool in await _server().list_tools()}

    assert "nc_notes_delete_note" not in names


def _overwrite_server() -> NextcloudMCPServer:
    """Stand-ins with the real names and the overwrite arguments."""
    mcp = NextcloudMCPServer("test")

    @mcp.tool()
    async def nc_webdav_write_file(path: str, if_match: str | None = None) -> str:
        return "written"

    @mcp.tool()
    async def nc_webdav_move_resource(
        source_path: str,
        destination_path: str,
        overwrite: bool = False,
        if_destination_match: str | None = None,
    ) -> str:
        return "moved"

    @mcp.tool()
    async def nc_webdav_copy_resource(
        source_path: str,
        destination_path: str,
        overwrite: bool = False,
        if_destination_match: str | None = None,
    ) -> str:
        return "copied"

    return mcp


_FORCED = [
    ("nc_webdav_write_file", {"path": "a.md", "if_match": "*"}),
    ("nc_webdav_write_file", {"path": "a.md", "if_match": ' "*" '}),
    ("nc_webdav_write_file", {"path": "a.md", "if_match": "W/*"}),
    (
        "nc_webdav_move_resource",
        {"source_path": "a", "destination_path": "b", "overwrite": True},
    ),
    (
        "nc_webdav_move_resource",
        {"source_path": "a", "destination_path": "b", "overwrite": "yes"},
    ),
    (
        "nc_webdav_move_resource",
        {"source_path": "a", "destination_path": "b", "overwrite": 1},
    ),
    (
        "nc_webdav_move_resource",
        {
            "source_path": "a",
            "destination_path": "b",
            "overwrite": True,
            "if_destination_match": "",
        },
    ),
    (
        "nc_webdav_copy_resource",
        {"source_path": "a", "destination_path": "b", "overwrite": True},
    ),
    (
        "nc_webdav_copy_resource",
        {"source_path": "a", "destination_path": "b", "overwrite": "on"},
    ),
    # A copy or move may not replace anything, even an etag-checked version.
    (
        "nc_webdav_copy_resource",
        {
            "source_path": "a",
            "destination_path": "b",
            "overwrite": True,
            "if_destination_match": '"abc"',
        },
    ),
    (
        "nc_webdav_move_resource",
        {
            "source_path": "a",
            "destination_path": "b",
            "overwrite": True,
            "if_destination_match": '"abc"',
        },
    ),
]

_GUARDED = [
    ("nc_webdav_write_file", {"path": "a.md"}),
    ("nc_webdav_write_file", {"path": "a.md", "if_match": '"abc123"'}),
    ("nc_webdav_move_resource", {"source_path": "a", "destination_path": "b"}),
    (
        "nc_webdav_move_resource",
        {"source_path": "a", "destination_path": "b", "overwrite": False},
    ),
    (
        "nc_webdav_move_resource",
        {"source_path": "a", "destination_path": "b", "overwrite": "false"},
    ),
    (
        "nc_webdav_copy_resource",
        {"source_path": "a", "destination_path": "b", "overwrite": 0},
    ),
]


@pytest.mark.parametrize(("name", "arguments"), _FORCED)
async def test_on_refuses_forced_overwrites(set_flag, name, arguments):
    set_flag(True)

    with pytest.raises(ToolError) as exc_info:
        await _overwrite_server().call_tool(name, arguments)

    assert "MCP_DISABLE_DESTRUCTIVE_TOOLS" in str(exc_info.value)


@pytest.mark.parametrize(("name", "arguments"), _GUARDED)
async def test_on_runs_version_checked_writes(set_flag, name, arguments):
    set_flag(True)

    result = await _overwrite_server().call_tool(name, arguments)

    assert not result.is_error


@pytest.mark.parametrize(("name", "arguments"), _FORCED)
async def test_off_leaves_forced_overwrites_alone(name, arguments):
    result = await _overwrite_server().call_tool(name, arguments)

    assert not result.is_error


@pytest.mark.parametrize("value", ["ture", "enabled", "2", "true!", ""])
async def test_unrecognised_value_fails_closed(set_flag, value):
    set_flag(value)

    names = {tool.name for tool in await _server().list_tools()}

    assert "nc_notes_delete_note" not in names
    with pytest.raises(ToolError):
        await _overwrite_server().call_tool(
            "nc_webdav_write_file", {"path": "a.md", "if_match": "*"}
        )


@pytest.mark.parametrize("value", ["false", "0", "off", False])
async def test_recognised_false_spellings_keep_it_off(set_flag, value):
    set_flag(value)

    names = {tool.name for tool in await _server().list_tools()}

    assert "nc_notes_delete_note" in names


_SENDING = sorted(
    {
        "nc_mail_send_message",
        "nc_share_create",
        "nc_share_create_public_link",
        "nc_share_update",
        "talk_send_message",
        "talk_create_conversation",
        "talk_add_participant",
        "talk_react",
        "nc_cookbook_import_recipe",
    }
)


def _sending_server() -> NextcloudMCPServer:
    """Stand-ins with the real names of the sending tools, plus one read."""
    mcp = NextcloudMCPServer("test")
    for name in _SENDING:

        async def _tool() -> str:
            return "sent"

        mcp.add_tool(_tool, name=name)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def nc_share_list() -> str:
        return "shares"

    return mcp


def test_sending_list_matches_the_module():
    from nextcloud_mcp_server.destructive_tools import SENDING_TOOLS

    assert sorted(SENDING_TOOLS) == _SENDING


def test_sending_tools_exist_under_these_names():
    """A renamed tool would silently slip past the switch."""
    from pathlib import Path

    import nextcloud_mcp_server

    source = "\n".join(
        path.read_text()
        for path in Path(nextcloud_mcp_server.__file__).parent.rglob("*.py")
    )
    for name in _SENDING:
        assert f"async def {name}(" in source, name


async def test_off_lists_sending_tools():
    names = {tool.name for tool in await _sending_server().list_tools()}

    assert set(_SENDING) <= names


async def test_on_hides_sending_tools(set_flag):
    set_flag(True)

    names = {tool.name for tool in await _sending_server().list_tools()}

    assert names == {"nc_share_list"}


@pytest.mark.parametrize("name", _SENDING)
async def test_on_refuses_each_sending_tool(set_flag, name):
    set_flag(True)

    with pytest.raises(ToolError) as exc_info:
        await _sending_server().call_tool(name, {})

    assert "MCP_DISABLE_DESTRUCTIVE_TOOLS" in str(exc_info.value)


async def test_on_still_runs_share_list(set_flag):
    set_flag(True)

    result = await _sending_server().call_tool("nc_share_list", {})

    assert not result.is_error


@pytest.mark.parametrize("value", ["ture", "enabled", "2", "true!", "", "  "])
def test_unknown_value_stops_start_up(set_flag, value):
    from nextcloud_mcp_server.destructive_tools import check_destructive_switch

    set_flag(value)

    with pytest.raises(RuntimeError, match="MCP_DISABLE_DESTRUCTIVE_TOOLS"):
        check_destructive_switch()


@pytest.mark.parametrize("value", ["true", "false", "1", "0", "off", True, False])
def test_known_value_starts(set_flag, value):
    from nextcloud_mcp_server.destructive_tools import check_destructive_switch

    set_flag(value)

    check_destructive_switch()


def test_start_up_runs_the_check():
    """Both entry points call it after the last tool registration."""
    from pathlib import Path

    import nextcloud_mcp_server

    root = Path(nextcloud_mcp_server.__file__).parent
    for module in ("app.py", "stdio.py"):
        text = (root / module).read_text()
        assert "    check_destructive_switch()\n" in text, module


_ATTENDEE_TOOLS = sorted(
    {
        "nc_calendar_create_event",
        "nc_calendar_update_event",
        "nc_calendar_create_meeting",
    }
)


def _calendar_server() -> NextcloudMCPServer:
    """Stand-ins with the real names and an attendees argument."""
    mcp = NextcloudMCPServer("test")
    for name in _ATTENDEE_TOOLS:

        async def _tool(title: str = "", attendees: str | None = None) -> str:
            return "saved"

        mcp.add_tool(_tool, name=name)
    return mcp


def test_attendee_list_matches_the_module():
    from nextcloud_mcp_server.destructive_tools import ATTENDEE_TOOLS

    assert sorted(ATTENDEE_TOOLS) == _ATTENDEE_TOOLS


def test_attendee_tools_exist_and_take_attendees():
    import re
    from pathlib import Path

    import nextcloud_mcp_server

    source = (
        Path(nextcloud_mcp_server.__file__).parent / "server" / "calendar.py"
    ).read_text()
    for name in _ATTENDEE_TOOLS:
        match = re.search(rf"async def {name}\((.*?)\)\s*(?:->[^:]*)?:", source, re.S)
        assert match, name
        assert re.search(r"\battendees\s*:", match.group(1)), name


@pytest.mark.parametrize("name", _ATTENDEE_TOOLS)
@pytest.mark.parametrize("attendees", ["a@example.org", " b@example.org, ", ["x"]])
async def test_on_refuses_attendees(set_flag, name, attendees):
    set_flag(True)

    with pytest.raises(ToolError) as exc_info:
        await _calendar_server().call_tool(name, {"title": "t", "attendees": attendees})

    assert "MCP_DISABLE_DESTRUCTIVE_TOOLS" in str(exc_info.value)


@pytest.mark.parametrize("name", _ATTENDEE_TOOLS)
@pytest.mark.parametrize(
    "arguments",
    [{"title": "t"}, {"attendees": ""}, {"attendees": " , "}, {"attendees": None}],
)
async def test_on_allows_events_without_attendees(set_flag, name, arguments):
    set_flag(True)

    names = {tool.name for tool in await _calendar_server().list_tools()}
    result = await _calendar_server().call_tool(name, arguments)

    assert name in names
    assert not result.is_error


@pytest.mark.parametrize("name", _ATTENDEE_TOOLS)
async def test_off_allows_attendees(name):
    result = await _calendar_server().call_tool(name, {"attendees": "a@example.org"})

    assert not result.is_error


def _multi_action_server() -> NextcloudMCPServer:
    """Stand-ins with the real names and dispatch arguments."""
    mcp = NextcloudMCPServer("test")

    @mcp.tool()
    async def nc_calendar_bulk_operations(operation: str) -> str:
        return operation

    @mcp.tool()
    async def nc_calendar_manage_calendar(action: str) -> str:
        return action

    return mcp


_MULTI_REFUSED = [
    ("nc_calendar_bulk_operations", {"operation": "delete"}),
    ("nc_calendar_bulk_operations", {"operation": "move"}),
    ("nc_calendar_bulk_operations", {"operation": "Delete"}),
    ("nc_calendar_bulk_operations", {"operation": " delete"}),
    ("nc_calendar_manage_calendar", {"action": "delete"}),
    ("nc_calendar_manage_calendar", {"action": "DELETE"}),
]

_MULTI_ALLOWED = [
    ("nc_calendar_bulk_operations", {"operation": "update"}),
    ("nc_calendar_manage_calendar", {"action": "list"}),
    ("nc_calendar_manage_calendar", {"action": "create"}),
    ("nc_calendar_manage_calendar", {"action": "update"}),
]


@pytest.mark.parametrize(("name", "arguments"), _MULTI_REFUSED)
async def test_on_refuses_calendar_deletes_in_multi_action_tools(
    set_flag, name, arguments
):
    set_flag(True)

    with pytest.raises(ToolError) as exc_info:
        await _multi_action_server().call_tool(name, arguments)

    assert "MCP_DISABLE_DESTRUCTIVE_TOOLS" in str(exc_info.value)


@pytest.mark.parametrize(("name", "arguments"), _MULTI_ALLOWED)
async def test_on_runs_the_safe_calendar_actions(set_flag, name, arguments):
    set_flag(True)

    result = await _multi_action_server().call_tool(name, arguments)

    assert not result.is_error


@pytest.mark.parametrize(("name", "arguments"), _MULTI_REFUSED)
async def test_off_leaves_multi_action_tools_alone(name, arguments):
    result = await _multi_action_server().call_tool(name, arguments)

    assert not result.is_error


def test_multi_action_tools_still_dispatch_on_these_names():
    """If upstream renames the argument or the delete branch, this must fail."""
    from pathlib import Path

    import nextcloud_mcp_server

    source = (
        Path(nextcloud_mcp_server.__file__).parent / "server" / "calendar.py"
    ).read_text()
    assert "async def nc_calendar_bulk_operations(\n        operation: str," in source
    assert 'if operation == "delete":' in source
    assert 'elif operation == "move":' in source
    assert "async def nc_calendar_manage_calendar(\n        action: str," in source
    assert 'elif action == "delete":' in source


@pytest.fixture
def env_flag(monkeypatch):
    """Set the switch through the environment, as on a server."""

    def _apply(value: str) -> None:
        monkeypatch.setenv(_KEY, value)
        _reload_config()

    yield _apply
    monkeypatch.delenv(_KEY, raising=False)
    _reload_config()


def test_empty_env_value_reaches_the_switch_as_empty(env_flag):
    """dynaconf must hand over "" for KEY=, not None: None would mean off."""
    from nextcloud_mcp_server.config import cfg
    from nextcloud_mcp_server.destructive_tools import check_destructive_switch

    env_flag("")

    assert cfg(_KEY, False) == ""
    with pytest.raises(RuntimeError, match=_KEY):
        check_destructive_switch()


@pytest.mark.parametrize(("value", "on"), [("true", True), ("false", False)])
def test_env_values_reach_the_switch(env_flag, value, on):
    from nextcloud_mcp_server.destructive_tools import (
        check_destructive_switch,
        destructive_tools_disabled,
    )

    env_flag(value)

    check_destructive_switch()
    assert destructive_tools_disabled() is on
