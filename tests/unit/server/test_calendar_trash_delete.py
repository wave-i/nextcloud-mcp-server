"""MCP_ALLOW_CALENDAR_EVENT_DELETE: one delete that stays restorable.

With MCP_DISABLE_DESTRUCTIVE_TOOLS on, ``nc_calendar_delete_event`` may stay
available for whole events, which Nextcloud moves into the calendar trash bin.
An event with attendees, a single date of a series, and a server whose trash
bin would not keep the event are all refused before anything is deleted.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from nextcloud_client.calendar import (
    MIN_TRASHBIN_RETENTION_SECONDS,
    CalendarClient,
    CalendarTrashbinUnavailableError,
    EventHasAttendeesError,
)
from nextcloud_client.dav_errors import DavPreconditionFailed

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.destructive_tools import check_destructive_switch
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.calendar import configure_calendar_tools

pytestmark = pytest.mark.unit

_SWITCH = "MCP_DISABLE_DESTRUCTIVE_TOOLS"
_ALLOW = "MCP_ALLOW_CALENDAR_EVENT_DELETE"
RID = "2026-11-24T18:00:00+00:00"
THIRTY_DAYS = 30 * 24 * 60 * 60

PLAIN = "\r\n".join(
    [
        "BEGIN:VCALENDAR",
        "BEGIN:VEVENT",
        "UID:ev-1",
        "DTSTART:20261117T180000Z",
        "SUMMARY:Yoga",
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ]
)
WITH_ATTENDEE = PLAIN.replace(
    "SUMMARY:Yoga", "SUMMARY:Yoga\r\nATTENDEE;RSVP=TRUE:mailto:guest@example.com"
)


def _retention_body(seconds: int) -> bytes:
    return (
        '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
        "<d:href>/remote.php/dav/calendars/agent/trashbin/</d:href><d:propstat>"
        '<d:prop><x1:trash-bin-retention-duration xmlns:x1="http://nextcloud.com/ns">'
        f"{seconds}</x1:trash-bin-retention-duration></d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        "</d:multistatus>"
    ).encode()


@pytest.fixture
def flags():
    def _apply(switch, allow) -> None:
        set_override(_SWITCH, switch)
        set_override(_ALLOW, allow)
        _reload_config()

    yield _apply
    set_override(_SWITCH, _DEFAULTS[_SWITCH.lower()])
    set_override(_ALLOW, _DEFAULTS[_ALLOW.lower()])
    _reload_config()


@pytest.fixture
def stored(mocker):
    """A real CalendarClient whose DAV requests are recorded, not sent."""

    def _apply(ical: str, *, retention: int | None = THIRTY_DAYS, delete_status=204):
        client = CalendarClient.__new__(CalendarClient)
        client._calendar_home_url = "https://x/remote.php/dav/calendars/agent/"
        event = mocker.Mock(data=ical, url="https://x/ev-1.ics", etag='"e1"')
        event.load = mocker.Mock(return_value=None)
        mocker.patch.object(client, "_ensure_calendar_home", mocker.AsyncMock())
        mocker.patch.object(
            client, "_get_calendar", mocker.AsyncMock(return_value=mocker.Mock())
        )
        mocker.patch.object(
            client, "_async_object_by_uid", mocker.AsyncMock(return_value=event)
        )
        legacy_delete = mocker.patch.object(client, "_delete_dav_object")

        async def request(url, method, body="", headers=None):
            if method == "PROPFIND":
                if retention is None:
                    return mocker.Mock(status=404, raw=b"")
                return mocker.Mock(status=207, raw=_retention_body(retention))
            return mocker.Mock(status=delete_status, raw=b"")

        dav = mocker.Mock()
        dav.request = mocker.AsyncMock(side_effect=request)
        client._dav_client = dav
        mocker.patch(
            "nextcloud_mcp_server.server.calendar.get_client",
            mocker.AsyncMock(return_value=mocker.MagicMock(calendar=client)),
        )
        mocker.patch(
            "nextcloud_mcp_server.auth.scope_authorization.get_settings",
            return_value=mocker.MagicMock(enable_login_flow=False),
        )
        return client, dav, legacy_delete

    return _apply


def _deletes(dav) -> list:
    return [c for c in dav.request.await_args_list if c.args[1] == "DELETE"]


def _server() -> NextcloudMCPServer:
    mcp = NextcloudMCPServer("test")
    configure_calendar_tools(mcp)
    return mcp


async def _delete(**kwargs):
    arguments = {"calendar_name": "personal", "event_uid": "ev-1", **kwargs}
    return await _server().call_tool("nc_calendar_delete_event", arguments)


# --- listing -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("switch", "allow", "listed"),
    [
        (False, False, True),
        (False, True, True),
        (True, False, False),
        (True, True, True),
    ],
)
async def test_listing(flags, switch, allow, listed):
    flags(switch, allow)

    names = {tool.name for tool in await _server().list_tools()}

    assert ("nc_calendar_delete_event" in names) is listed


async def test_allow_keeps_no_other_destructive_tool(flags):
    flags(True, True)
    mcp = _server()

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=True))
    async def nc_notes_delete_note() -> str:
        return "deleted"

    names = {tool.name for tool in await mcp.list_tools()}

    assert "nc_calendar_delete_event" in names
    assert "nc_notes_delete_note" not in names
    assert "nc_calendar_delete_todo" not in names
    with pytest.raises(ToolError, match="permanently deletes"):
        await mcp.call_tool("nc_notes_delete_note", {})


# --- the call ----------------------------------------------------------------


async def test_whole_event_goes_to_the_trash_bin_guarded_by_its_etag(flags, stored):
    flags(True, True)
    _, dav, legacy = stored(PLAIN)

    result = await _delete()

    (delete,) = _deletes(dav)
    assert delete.args[0] == "https://x/ev-1.ics"
    assert delete.args[3] == {"If-Match": '"e1"'}
    legacy.assert_not_called()
    assert "trash bin" in str(result)
    assert "30 days" in str(result)


async def test_event_with_attendees_is_refused(flags, stored):
    flags(True, True)
    _, dav, _ = stored(WITH_ATTENDEE)

    with pytest.raises(ToolError, match="when it is deleted.*delete it in Nextcloud"):
        await _delete()

    assert _deletes(dav) == []


async def test_one_date_of_a_series_is_refused(flags, stored):
    flags(True, True)
    _, dav, _ = stored(PLAIN)

    with pytest.raises(ToolError, match="one date"):
        await _delete(recurrence_id=RID)

    dav.request.assert_not_awaited()


@pytest.mark.parametrize(
    "retention", [None, 0, MIN_TRASHBIN_RETENTION_SECONDS - 1], ids=str
)
async def test_short_or_unknown_retention_is_refused(flags, stored, retention):
    flags(True, True)
    _, dav, _ = stored(PLAIN, retention=retention)

    with pytest.raises(ToolError, match="trash bin on this server would not keep"):
        await _delete()

    assert _deletes(dav) == []


async def test_a_changed_event_is_not_deleted(flags, stored):
    flags(True, True)
    client, _, _ = stored(PLAIN, delete_status=412)

    with pytest.raises(DavPreconditionFailed):
        await client.delete_event_to_trash("personal", "ev-1")


async def test_switch_on_without_allow_still_refuses(flags, stored):
    flags(True, False)
    _, dav, legacy = stored(PLAIN)

    with pytest.raises(ToolError, match="permanently deletes"):
        await _delete()

    dav.request.assert_not_awaited()
    legacy.assert_not_called()


async def test_switch_off_keeps_the_old_delete(flags, stored):
    flags(False, True)
    _, dav, legacy = stored(WITH_ATTENDEE)
    legacy.return_value = {"success": True, "status_code": 204}

    await _delete()

    legacy.assert_called_once()
    assert _deletes(dav) == []


# --- client and start-up -----------------------------------------------------


async def test_client_errors_are_value_errors(stored):
    client, _, _ = stored(WITH_ATTENDEE)
    with pytest.raises(EventHasAttendeesError):
        await client.delete_event_to_trash("personal", "ev-1")

    client, _, _ = stored(PLAIN, retention=0)
    with pytest.raises(CalendarTrashbinUnavailableError):
        await client.delete_event_to_trash("personal", "ev-1")

    assert issubclass(CalendarTrashbinUnavailableError, ValueError)


@pytest.mark.parametrize("value", ["maybe", ""])
def test_unrecognised_allow_value_stops_start_up(flags, value):
    flags(False, value)

    with pytest.raises(RuntimeError, match=_ALLOW):
        check_destructive_switch()
