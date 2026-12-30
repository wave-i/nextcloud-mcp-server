"""MCP_ALLOW_MAIL_TRASH: a message may go into its own account's trash, once.

With MCP_DISABLE_DESTRUCTIVE_TOOLS on and MCP_ALLOW_MAIL_TRASH on as well,
``nc_mail_move_message`` may move a message into the trash mailbox of its own
account (``trashMailboxId``, itself). Junk, ``junk=True``, a subfolder or
look-alike of the trash, another account's trash, an unknown mailbox and a
message already in the trash stay refused, before anything is sent. So does a
trash that any sign also calls junk, or that is inside another bin. Every move,
also out of the trash, is sent once; a lost answer is reported as unclear and
not repeated.
``nc_mail_delete_message`` stays refused.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from nextcloud_client.mail import MailClient

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.destructive_tools import (
    check_destructive_switch,
    mail_trash_allowed,
)
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.mail import configure_mail_tools

pytestmark = pytest.mark.unit

SWITCH = "MCP_DISABLE_DESTRUCTIVE_TOOLS"
ALLOW = "MCP_ALLOW_MAIL_TRASH"

INBOX, TRASH, TRASH_OLD, JUNK, JUNK_SUB, PROJECTS, PAPIERKORB = 1, 3, 4, 5, 6, 7, 8
OTHER_INBOX, OTHER_TRASH = 21, 22


def _mailbox(database_id: int, name: str, special_use=(), **extra) -> dict:
    return {
        "databaseId": database_id,
        "name": name,
        "specialUse": list(special_use),
        "delimiter": ".",
        **extra,
    }


def _accounts(retention: int | None = None, trash_id: int | None = TRASH):
    account_1 = {
        "id": 1,
        "trashMailboxId": trash_id,
        "junkMailboxId": JUNK,
        "trashRetentionDays": retention,
    }
    mailboxes_1 = [
        _mailbox(INBOX, "INBOX", ["inbox"]),
        _mailbox(TRASH, "Trash", ["trash"]),
        _mailbox(TRASH_OLD, "Trash.old"),
        _mailbox(JUNK, "Junk", ["junk"]),
        _mailbox(JUNK_SUB, "Junk.2026"),
        _mailbox(PROJECTS, "Projects"),
        _mailbox(PAPIERKORB, "Archive.Papierkorb"),
    ]
    account_2 = {"id": 2, "trashMailboxId": OTHER_TRASH}
    mailboxes_2 = [_mailbox(OTHER_INBOX, "INBOX"), _mailbox(OTHER_TRASH, "Trash")]
    return [account_1, account_2], {1: mailboxes_1, 2: mailboxes_2}


def _fake_mail(source: int | None = INBOX, **accounts: Any) -> AsyncMock:
    listed, mailboxes = _accounts(**accounts)
    mail = AsyncMock()
    mail.list_accounts.return_value = listed
    mail.get_mailboxes.side_effect = lambda account_id: mailboxes[account_id]
    mail.get_message_record.return_value = {"databaseId": 42, "mailboxId": source}
    return mail


@pytest.fixture
def switches():
    def apply(switch: Any = True, allow: Any = True) -> None:
        set_override(SWITCH, switch)
        set_override(ALLOW, allow)
        _reload_config()

    yield apply
    set_override(SWITCH, _DEFAULTS[SWITCH.lower()])
    set_override(ALLOW, _DEFAULTS[ALLOW.lower()])
    _reload_config()


@pytest.fixture(autouse=True)
def basicauth_mode():
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


def _move_tool(mocker, mail: AsyncMock):
    client = SimpleNamespace(mail=mail)

    async def fake_get_client(ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.mail.get_client", side_effect=fake_get_client
    )
    mcp = MCPServer(name="test-mail-trash")
    configure_mail_tools(mcp)
    return mcp._tool_manager.get_tool("nc_mail_move_message").fn


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


# --- allowed -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("retention", "note"),
    [
        (None, "retention is off: the Mail app does not empty the trash"),
        (0, "retention is off"),
        (30, "retention is 30 days: the Mail app deletes a message for good"),
    ],
)
async def test_a_message_goes_into_its_own_trash_once(
    mocker, switches, retention, note
):
    switches()
    mail = _fake_mail(retention=retention)
    move = _move_tool(mocker, mail)

    result = await move(42, TRASH, _ctx())

    mail.get_message_record.assert_awaited_once_with(42)
    mail.move_message.assert_awaited_once_with(42, TRASH)
    assert "moved to the trash mailbox 3" in result.message
    assert note in result.message


async def test_an_unknown_retention_is_not_called_off(mocker, switches):
    switches()
    mail = _fake_mail()
    del mail.list_accounts.return_value[0]["trashRetentionDays"]

    result = await _move_tool(mocker, mail)(42, TRASH, _ctx())

    assert "is unknown" in result.message
    assert "retention is off" not in result.message
    assert "mail provider may have its own rule" in result.message


async def test_a_message_in_junk_may_go_to_the_trash(mocker, switches):
    switches()
    mail = _fake_mail(source=JUNK)

    await _move_tool(mocker, mail)(42, TRASH, _ctx())

    mail.move_message.assert_awaited_once_with(42, TRASH)


async def test_ordinary_sorting_is_unchanged(mocker, switches):
    switches()
    mail = _fake_mail()

    await _move_tool(mocker, mail)(42, PROJECTS, _ctx())

    mail.move_message.assert_awaited_once_with(42, PROJECTS)
    mail.get_message_record.assert_not_awaited()


# --- refused, nothing sent ----------------------------------------------------

REFUSED = {
    "junk": (JUNK, INBOX, "is the junk mailbox or inside it"),
    "junk-subfolder": (JUNK_SUB, INBOX, "is the junk mailbox or inside it"),
    "trash-subfolder": (TRASH_OLD, INBOX, "only the account's own trash mailbox"),
    "trash-look-alike": (PAPIERKORB, INBOX, "only the account's own trash mailbox"),
    "other-accounts-trash": (OTHER_TRASH, INBOX, "may only go to its own account"),
    "unknown-mailbox": (999, INBOX, "was not found in any mail account"),
    "already-in-trash": (TRASH, TRASH, "is already in the trash (mailbox 3)"),
    "below-the-trash": (TRASH, TRASH_OLD, "is already in the trash (mailbox 4)"),
    "unknown-source": (TRASH, None, "may only go to its own account"),
}


@pytest.mark.parametrize("case", REFUSED)
async def test_refused_before_anything_is_sent(mocker, switches, case):
    destination, source, why = REFUSED[case]
    switches()
    mail = _fake_mail(source=source)

    with pytest.raises(ToolError) as e:
        await _move_tool(mocker, mail)(42, destination, _ctx())

    assert why in str(e.value)
    assert str(e.value).startswith(
        f"nc_mail_move_message: refused on this server because {SWITCH} is set."
    )
    mail.move_message.assert_not_awaited()


async def test_no_trash_mailbox_set_is_refused(mocker, switches):
    switches()
    mail = _fake_mail(trash_id=None)

    with pytest.raises(ToolError, match=r"\(none is set\)"):
        await _move_tool(mocker, mail)(42, TRASH, _ctx())

    mail.move_message.assert_not_awaited()


JUNK_WINS = "is the junk mailbox or inside it"
CONTRADICTIONS = {
    # The account names mailbox 3 as its trash, and another sign disagrees.
    "flagged-junk": ({TRASH: {"specialUse": ["junk"]}}, {}, JUNK_WINS),
    "flagged-both": ({TRASH: {"specialUse": ["trash", "junk"]}}, {}, JUNK_WINS),
    "junk-by-role": ({TRASH: {"specialRole": "junk"}}, {}, JUNK_WINS),
    "junk-by-name": ({TRASH: {"displayName": "Spam"}}, {}, JUNK_WINS),
    "equal-ids": ({}, {"junkMailboxId": TRASH}, JUNK_WINS),
    "below-junk": ({TRASH: {"name": "Junk.Trash"}}, {}, JUNK_WINS),
    "below-another-trash": (
        {TRASH: {"name": "Archive.Papierkorb.Bin"}},
        {},
        "is inside another trash mailbox",
    ),
}


@pytest.mark.parametrize("case", CONTRADICTIONS)
async def test_a_contradictory_trash_takes_nothing(mocker, switches, case):
    boxes, settings, why = CONTRADICTIONS[case]
    switches()
    listed, mailboxes = _accounts()
    listed[0].update(settings)
    for mailbox in mailboxes[1]:
        mailbox.update(boxes.get(mailbox["databaseId"], {}))
    mail = _fake_mail()
    mail.list_accounts.return_value = listed
    mail.get_mailboxes.side_effect = lambda account_id: mailboxes[account_id]

    with pytest.raises(ToolError, match=why):
        await _move_tool(mocker, mail)(42, TRASH, _ctx())

    mail.get_message_record.assert_not_awaited()
    mail.move_message.assert_not_awaited()


async def test_a_message_that_cannot_be_looked_at_is_refused(mocker, switches):
    switches()
    mail = _fake_mail()
    mail.get_message_record.side_effect = httpx2.ConnectError("down")

    with pytest.raises(ToolError, match="could not be looked at"):
        await _move_tool(mocker, mail)(42, TRASH, _ctx())

    mail.move_message.assert_not_awaited()


@pytest.mark.parametrize("allow", [False, "false"])
async def test_without_the_opt_in_the_trash_stays_refused(mocker, switches, allow):
    switches(allow=allow)
    mail = _fake_mail(retention=14)

    with pytest.raises(ToolError) as e:
        await _move_tool(mocker, mail)(42, TRASH, _ctx())

    assert "is the trash mailbox or inside it" in str(e.value)
    assert "retention is 14 days" in str(e.value)
    mail.get_message_record.assert_not_awaited()
    mail.move_message.assert_not_awaited()


async def test_the_opt_in_does_nothing_while_the_switch_is_off(mocker, switches):
    switches(switch=False, allow=True)
    mail = _fake_mail()

    await _move_tool(mocker, mail)(42, TRASH, _ctx())

    mail.move_message.assert_awaited_once_with(42, TRASH)
    mail.list_accounts.assert_not_awaited()


# --- the answer ---------------------------------------------------------------


def _status(code: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("POST", "http://nc/apps/mail/api/messages/42/move")
    return httpx2.HTTPStatusError(
        "x", request=request, response=httpx2.Response(code, request=request)
    )


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (httpx2.ReadTimeout("slow"), "(ReadTimeout)"),
        (httpx2.RemoteProtocolError("cut"), "(RemoteProtocolError)"),
        (ValueError("not JSON"), "(ValueError)"),
        (RuntimeError("unreadable"), "(RuntimeError)"),
        (_status(500), "(HTTP 500)"),
        (_status(502), "(HTTP 502)"),
        (_status(429), "(HTTP 429)"),
    ],
)
@pytest.mark.parametrize(
    ("source", "destination"),
    [(INBOX, TRASH), (TRASH, INBOX), (INBOX, PROJECTS)],
    ids=["into-the-trash", "out-of-the-trash", "sorting"],
)
async def test_a_lost_answer_is_unclear_and_not_repeated(
    mocker, switches, error, why, source, destination
):
    switches()
    mail = _fake_mail(source=source)
    mail.move_message.side_effect = error

    with pytest.raises(MCPError) as e:
        await _move_tool(mocker, mail)(42, destination, _ctx())

    assert "was sent once and got no clear answer " + why in str(e.value)
    assert "It is not repeated." in str(e.value)
    assert "List both the destination and the mailbox the message was in" in str(
        e.value
    )
    assert "Nothing was moved" not in str(e.value)
    mail.move_message.assert_awaited_once_with(42, destination)


@pytest.mark.parametrize(
    "error", [httpx2.ConnectError("no"), httpx2.ConnectTimeout("no")]
)
async def test_a_move_that_never_went_out_says_nothing_was_moved(
    mocker, switches, error
):
    switches()
    mail = _fake_mail()
    mail.move_message.side_effect = error

    with pytest.raises(MCPError, match="the move was not sent. Nothing was moved."):
        await _move_tool(mocker, mail)(42, TRASH, _ctx())


@pytest.mark.parametrize("code", [400, 403, 404])
async def test_a_clear_refusal_by_the_mail_app(mocker, switches, code):
    switches()
    mail = _fake_mail()
    mail.move_message.side_effect = _status(code)

    with pytest.raises(MCPError) as e:
        await _move_tool(mocker, mail)(42, TRASH, _ctx())

    assert f"The Mail app refused the move (HTTP {code}). Nothing was moved." in str(
        e.value
    )


@pytest.mark.parametrize("answer", ["timeout", 423, 503])
@pytest.mark.parametrize("destination", [TRASH, INBOX])
async def test_the_client_sends_the_move_exactly_once(answer, destination):
    # 423 and 503 are answers the client otherwise sends a POST again for.
    sent: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.path)
        if answer == "timeout":
            raise httpx2.ReadTimeout("slow", request=request)
        return httpx2.Response(answer, request=request)

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(handler)
    )
    client = MailClient(http, "dot")

    with pytest.raises((httpx2.ReadTimeout, httpx2.HTTPStatusError)):
        await client.move_message(42, destination)

    assert sent == ["/index.php/apps/mail/api/messages/42/move"]


# --- what stays refused -------------------------------------------------------


def _server(mocker) -> NextcloudMCPServer:
    client = SimpleNamespace(mail=_fake_mail())

    async def fake_get_client(ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.mail.get_client", side_effect=fake_get_client
    )
    mcp = NextcloudMCPServer("test")
    configure_mail_tools(mcp)
    return mcp


async def test_permanent_delete_stays_hidden_and_refused(mocker, switches):
    switches()
    mcp = _server(mocker)

    names = {tool.name for tool in await mcp.list_tools()}
    assert "nc_mail_delete_message" not in names
    assert "nc_mail_move_message" in names
    with pytest.raises(ToolError, match="permanently deletes data"):
        await mcp.call_tool("nc_mail_delete_message", {"message_id": 42})
    with pytest.raises(ToolError, match="sends or shares"):
        await mcp.call_tool(
            "nc_mail_send_message",
            {
                "account_id": 1,
                "to": [{"email": "a@example.org"}],
                "subject": "s",
                "body": "b",
            },
        )


async def test_marking_junk_stays_refused(mocker, switches):
    switches()
    mcp = _server(mocker)

    with pytest.raises(ToolError, match="junk=True can make the Mail app"):
        await mcp.call_tool("nc_mail_set_flags", {"message_id": 42, "junk": True})


def test_an_unrecognised_opt_in_stops_start_up(switches):
    switches(allow="maybe")

    assert mail_trash_allowed() is False
    with pytest.raises(RuntimeError, match=ALLOW):
        check_destructive_switch()
