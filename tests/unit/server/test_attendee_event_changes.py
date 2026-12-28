"""MCP_ALLOW_ATTENDEE_EVENT_CHANGES: change and delete events that have guests.

With MCP_DISABLE_DESTRUCTIVE_TOOLS on, an event that already has attendees is
normally left alone, because Nextcloud mails them on any change. The opt-in
lets updates and trash-bin deletes through and says in the answer that the
guests are mailed. Adding attendees, bulk changes and meetings stay refused.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.destructive_tools import (
    blocked_call_reason,
    check_destructive_switch,
)
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.calendar import configure_calendar_tools

from .test_calendar_trash_delete import PLAIN, WITH_ATTENDEE, _deletes, stored  # noqa: F401

pytestmark = pytest.mark.unit

_KEYS = (
    "MCP_DISABLE_DESTRUCTIVE_TOOLS",
    "MCP_ALLOW_CALENDAR_EVENT_DELETE",
    "MCP_ALLOW_ATTENDEE_EVENT_CHANGES",
)


@pytest.fixture
def flags():
    def _apply(switch, delete, attendees) -> None:
        for key, value in zip(_KEYS, (switch, delete, attendees), strict=True):
            set_override(key, value)
        _reload_config()

    yield _apply
    for key in _KEYS:
        set_override(key, _DEFAULTS[key.lower()])
    _reload_config()


def _server() -> NextcloudMCPServer:
    mcp = NextcloudMCPServer("test")
    configure_calendar_tools(mcp)
    return mcp


async def _delete():
    return await _server().call_tool(
        "nc_calendar_delete_event", {"calendar_name": "personal", "event_uid": "ev-1"}
    )


def _puts(client) -> list:
    return client._conditional_put.await_args_list


@pytest.fixture
def updatable(stored, mocker):  # noqa: F811
    """The stored-event fixture, with the update write recorded instead of sent."""

    def _apply(ical: str):
        client, dav, legacy = stored(ical)
        mocker.patch.object(
            client, "_conditional_put", mocker.AsyncMock(return_value='"e2"')
        )
        mocker.patch.object(
            client, "_organizer_address", mocker.AsyncMock(return_value=None)
        )
        return client

    return _apply


async def _update(**kwargs):
    arguments = {
        "calendar_name": "personal",
        "event_uid": "ev-1",
        "title": "Yoga (moved)",
        **kwargs,
    }
    return await _server().call_tool("nc_calendar_update_event", arguments)


def test_default_is_off():
    assert _DEFAULTS["mcp_allow_attendee_event_changes"] is False


# --- update ------------------------------------------------------------------


async def test_update_of_event_with_guests_is_refused_without_the_opt_in(
    flags, updatable
):
    flags(True, False, False)
    client = updatable(WITH_ATTENDEE)

    with pytest.raises(ToolError, match="attendees"):
        await _update()

    assert _puts(client) == []


async def test_update_of_event_with_guests_goes_through_and_says_they_are_mailed(
    flags, updatable
):
    flags(True, False, True)
    client = updatable(WITH_ATTENDEE)

    result = await _update()

    assert len(_puts(client)) == 1
    assert "emails each of them" in str(result)


async def test_update_of_event_without_guests_has_no_notice(flags, updatable):
    flags(True, False, True)
    updatable(PLAIN)

    result = await _update()

    assert "emails" not in str(result)


async def test_adding_guests_stays_refused(flags, updatable):
    flags(True, False, True)
    client = updatable(WITH_ATTENDEE)

    with pytest.raises(ToolError, match="invitation"):
        await _update(attendees="new@example.com")

    assert _puts(client) == []


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("nc_calendar_create_meeting", {"attendees": "a@example.com"}),
        ("nc_calendar_create_event", {"attendees": "a@example.com"}),
        ("nc_calendar_bulk_operations", {"operation": "delete"}),
    ],
)
def test_the_opt_in_leaves_other_refusals_alone(flags, name, arguments):
    flags(True, True, True)

    assert blocked_call_reason(name, arguments) is not None


# --- delete into the trash bin -----------------------------------------------


async def test_delete_of_event_with_guests_needs_the_opt_in(flags, stored):  # noqa: F811
    flags(True, True, False)
    _, dav, _ = stored(WITH_ATTENDEE)

    with pytest.raises(ToolError, match="attendees"):
        await _delete()

    assert _deletes(dav) == []


async def test_delete_of_event_with_guests_goes_to_the_trash_and_says_so(
    flags,
    stored,  # noqa: F811
):
    flags(True, True, True)
    _, dav, _ = stored(WITH_ATTENDEE)

    result = await _delete()

    (delete,) = _deletes(dav)
    assert delete.args[3] == {"If-Match": '"e1"'}
    assert "trash bin" in str(result)
    assert "cancellation" in str(result)


async def test_the_opt_in_alone_does_not_bring_back_delete(flags):
    flags(True, False, True)

    names = {tool.name for tool in await _server().list_tools()}

    assert "nc_calendar_delete_event" not in names


@pytest.mark.parametrize("value", ["", "maybe"])
def test_unrecognised_value_stops_start_up(flags, value):
    flags(True, False, value)

    with pytest.raises(RuntimeError, match="MCP_ALLOW_ATTENDEE_EVENT_CHANGES"):
        check_destructive_switch()
