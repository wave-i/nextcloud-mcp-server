"""With the destructive switch on, events that have attendees are not updated.

Nextcloud mails every attendee when such an event changes, whichever field it
was, so refusing the ``attendees`` argument alone is not enough.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.calendar import CalendarClient, EventHasAttendeesError

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.server.calendar import configure_calendar_tools

pytestmark = pytest.mark.unit

_KEY = "MCP_DISABLE_DESTRUCTIVE_TOOLS"
RID = "2026-11-24T18:00:00+00:00"


def _ical(*extra: str, override: tuple[str, ...] = ()) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//test//EN",
        "BEGIN:VEVENT",
        "UID:ev-1",
        "DTSTAMP:20261101T000000Z",
        "DTSTART:20261117T180000Z",
        "DTEND:20261117T190000Z",
        "RRULE:FREQ=WEEKLY;COUNT=4",
        "SUMMARY:Yoga",
        *extra,
        "END:VEVENT",
    ]
    if override:
        lines += [
            "BEGIN:VEVENT",
            "UID:ev-1",
            "DTSTAMP:20261101T000000Z",
            "RECURRENCE-ID:20261124T180000Z",
            "DTSTART:20261124T180000Z",
            "DTEND:20261124T190000Z",
            "SUMMARY:Yoga",
            *override,
            "END:VEVENT",
        ]
    return "\r\n".join([*lines, "END:VCALENDAR", ""])


PLAIN = _ical("DESCRIPTION:ATTENDEE:is only a word here")
WITH_ATTENDEES = {
    "plain property": _ical("ATTENDEE:mailto:guest@example.com"),
    "with parameters": _ical("ATTENDEE;RSVP=TRUE:mailto:guest@example.com"),
    "lower case": _ical("attendee:mailto:guest@example.com"),
    "folded name": _ical("ATTEN\r\n DEE:mailto:guest@example.com"),
    "grouped": _ical("a.ATTENDEE:mailto:guest@example.com"),
    "one occurrence only": _ical(override=("ATTENDEE:mailto:guest@example.com",)),
}


@pytest.fixture
def switch():
    def _apply(value: str) -> None:
        set_override(_KEY, value)
        _reload_config()

    yield _apply
    set_override(_KEY, _DEFAULTS[_KEY.lower()])
    _reload_config()


@pytest.fixture
def stored(mocker):
    """A real CalendarClient behind the tool, reading ``ical`` and recording PUTs."""

    def _apply(ical: str):
        client = CalendarClient.__new__(CalendarClient)
        event = mocker.Mock(data=ical, url="https://x/ev-1.ics")
        event.load = mocker.Mock(return_value=None)
        mocker.patch.object(client, "_ensure_calendar_home", mocker.AsyncMock())
        mocker.patch.object(
            client, "_get_calendar", mocker.AsyncMock(return_value=mocker.Mock())
        )
        mocker.patch.object(
            client, "_async_object_by_uid", mocker.AsyncMock(return_value=event)
        )
        mocker.patch.object(
            client, "_organizer_address", mocker.AsyncMock(return_value=None)
        )
        put = mocker.patch.object(
            client, "_conditional_put", mocker.AsyncMock(return_value='"n"')
        )
        mocker.patch(
            "nextcloud_mcp_server.server.calendar.get_client",
            mocker.AsyncMock(return_value=mocker.MagicMock(calendar=client)),
        )
        mocker.patch(
            "nextcloud_mcp_server.auth.scope_authorization.get_settings",
            return_value=mocker.MagicMock(enable_login_flow=False),
        )
        return client, put

    return _apply


async def _update(mocker, **kwargs):
    mcp = MCPServer("test")
    configure_calendar_tools(mcp)
    return await mcp._tool_manager.get_tool("nc_calendar_update_event").fn(
        calendar_name="Personal",
        event_uid="ev-1",
        ctx=mocker.MagicMock(),
        description="note",
        etag='"e"',
        **kwargs,
    )


@pytest.mark.parametrize("recurrence_id", [None, RID])
@pytest.mark.parametrize("ical", WITH_ATTENDEES.values(), ids=WITH_ATTENDEES.keys())
async def test_switch_on_refuses_an_event_with_attendees(
    switch, stored, mocker, ical, recurrence_id
):
    switch("true")
    _, put = stored(ical)

    with pytest.raises(ToolError, match="has attendees.*Ask the user"):
        await _update(mocker, recurrence_id=recurrence_id)

    put.assert_not_called()


@pytest.mark.parametrize("recurrence_id", [None, RID])
async def test_switch_on_still_updates_an_event_without_attendees(
    switch, stored, mocker, recurrence_id
):
    switch("true")
    _, put = stored(PLAIN)

    await _update(mocker, recurrence_id=recurrence_id)

    put.assert_awaited_once()


@pytest.mark.parametrize("recurrence_id", [None, RID])
async def test_switch_off_updates_an_event_with_attendees(
    switch, stored, mocker, recurrence_id
):
    switch("false")
    _, put = stored(WITH_ATTENDEES["with parameters"])

    await _update(mocker, recurrence_id=recurrence_id)

    put.assert_awaited_once()


async def test_unknown_occurrence_is_still_its_own_error(switch, stored, mocker):
    switch("true")
    _, put = stored(PLAIN)

    with pytest.raises(ToolError) as caught:
        await _update(mocker, recurrence_id="2026-11-25T18:00:00+00:00")

    assert "attendees" not in str(caught.value)
    put.assert_not_called()


@pytest.mark.parametrize(("refuse", "updated"), [(True, 0), (False, 1)])
async def test_bulk_update_leaves_events_with_attendees_alone(
    stored, mocker, refuse, updated
):
    client, put = stored(WITH_ATTENDEES["plain property"])
    found = [{"uid": "ev-1", "calendar_name": "personal", "title": "Yoga"}]
    mocker.patch.object(
        client, "search_events_across_calendars", mocker.AsyncMock(return_value=found)
    )
    mocker.patch.object(client, "_bulk_targets", return_value=(found, []))

    result = await client.bulk_update_events(
        {}, {"description": "note"}, refuse_attendees=refuse
    )

    assert result["updated_count"] == updated
    assert result["failed_count"] == 1 - updated
    assert put.await_count == updated


async def test_client_error_is_a_value_error(stored):
    client, _ = stored(WITH_ATTENDEES["plain property"])

    with pytest.raises(EventHasAttendeesError):
        await client.update_event("p", "ev-1", {"title": "x"}, refuse_attendees=True)

    assert issubclass(EventHasAttendeesError, ValueError)
