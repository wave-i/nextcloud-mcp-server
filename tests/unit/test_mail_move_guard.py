"""MCP_DISABLE_DESTRUCTIVE_TOOLS and mail: no delete by another name.

With the switch on, ``nc_mail_delete_message`` is refused (it is annotated
destructive). A move into the trash or the junk mailbox would do the same thing
with a delay, since the Mail app can empty the trash after a retention period
and providers purge junk. These tests pin that such a move, and ``junk=True``
on ``nc_mail_set_flags``, are refused, that ordinary sorting still works, and
that the check fails closed.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.destructive_tools import mail_move_refusal
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.mail import configure_mail_tools

pytestmark = pytest.mark.unit

_KEY = "MCP_DISABLE_DESTRUCTIVE_TOOLS"

INBOX, ARCHIVE, TRASH, TRASH_OLD, JUNK, PROJECTS, TRASHY = 1, 2, 3, 4, 5, 6, 7
OTHER_INBOX, OTHER_TRASH = 21, 22


def _mailbox(database_id, name, special_use=(), **extra):
    return {
        "databaseId": database_id,
        "name": name,
        "specialUse": list(special_use),
        **extra,
    }


_ACCOUNT_1 = {"id": 1, "trashMailboxId": TRASH, "junkMailboxId": None}
_MAILBOXES_1 = [
    _mailbox(INBOX, "INBOX", ["inbox"], delimiter="."),
    _mailbox(ARCHIVE, "Archive", ["archive"], delimiter="."),
    _mailbox(TRASH, "Trash", ["trash"], delimiter="."),
    _mailbox(TRASH_OLD, "Trash.old", delimiter="."),
    _mailbox(JUNK, "Junk", ["junk"], delimiter="."),
    _mailbox(PROJECTS, "Projects", delimiter="."),
    _mailbox(TRASHY, "Trashy", delimiter="."),
]
# A second account whose trash is known only from the account record, with no
# special-use flag and no delimiter on the mailboxes.
_ACCOUNT_2 = {"id": 2, "trashMailboxId": OTHER_TRASH}
_MAILBOXES_2 = [
    _mailbox(OTHER_INBOX, "INBOX"),
    _mailbox(OTHER_TRASH, "Deleted Items"),
]


def _fake_mail() -> AsyncMock:
    mail = AsyncMock()
    mail.list_accounts.return_value = [_ACCOUNT_1, _ACCOUNT_2]
    mail.get_mailboxes.side_effect = lambda account_id: {
        1: _MAILBOXES_1,
        2: _MAILBOXES_2,
    }[account_id]
    return mail


@pytest.fixture
def set_flag():
    def _apply(value) -> None:
        set_override(_KEY, value)
        _reload_config()

    yield _apply
    set_override(_KEY, _DEFAULTS[_KEY.lower()])
    _reload_config()


@pytest.mark.parametrize(
    "destination",
    [TRASH, TRASH_OLD, JUNK, OTHER_TRASH],
    ids=["trash", "trash-subfolder", "junk", "trash-by-account-id"],
)
async def test_refuses_a_move_into_the_bins(destination):
    reason = await mail_move_refusal(_fake_mail(), destination)

    assert reason is not None
    assert f"mailbox {destination}" in reason


@pytest.mark.parametrize(
    "destination",
    [INBOX, ARCHIVE, PROJECTS, TRASHY, OTHER_INBOX],
    ids=["inbox", "archive", "custom-folder", "name-starts-with-trash", "other-inbox"],
)
async def test_allows_sorting_into_other_mailboxes(destination):
    assert await mail_move_refusal(_fake_mail(), destination) is None


async def test_refuses_by_special_role_alone():
    mail = AsyncMock()
    mail.list_accounts.return_value = [{"id": 1}]
    mail.get_mailboxes.return_value = [_mailbox(9, "Bin", specialRole="trash")]

    assert await mail_move_refusal(mail, 9) is not None


async def test_subfolder_without_a_known_delimiter_is_still_inside():
    mail = AsyncMock()
    mail.list_accounts.return_value = [{"id": 1}]
    mail.get_mailboxes.return_value = [
        _mailbox(3, "Trash", ["trash"]),
        _mailbox(4, "Trash/2026"),
    ]

    assert await mail_move_refusal(mail, 4) is not None


async def test_unknown_destination_is_refused():
    reason = await mail_move_refusal(_fake_mail(), 999)

    assert reason is not None
    assert "not found" in reason


async def test_failed_lookup_is_refused():
    mail = AsyncMock()
    mail.list_accounts.side_effect = RuntimeError("Nextcloud down")

    reason = await mail_move_refusal(mail, INBOX)

    assert reason is not None
    assert "could not be checked" in reason


# --- the tool itself --------------------------------------------------------


@pytest.fixture(autouse=True)
def basicauth_mode():
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture
def move_tool(mocker):
    mail = _fake_mail()
    client = SimpleNamespace(mail=mail)

    async def fake_get_client(ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.mail.get_client", side_effect=fake_get_client
    )
    mcp = MCPServer(name="test-mail-move")
    configure_mail_tools(mcp)
    tool = mcp._tool_manager.get_tool("nc_mail_move_message")
    return tool.fn, mail


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


async def test_on_the_tool_refuses_a_move_into_trash(set_flag, move_tool):
    set_flag(True)
    move, mail = move_tool

    with pytest.raises(ToolError) as exc_info:
        await move(42, TRASH, _ctx())

    assert _KEY in str(exc_info.value)
    mail.move_message.assert_not_awaited()


async def test_on_the_tool_still_sorts(set_flag, move_tool):
    set_flag(True)
    move, mail = move_tool

    await move(42, PROJECTS, _ctx())

    mail.move_message.assert_awaited_once_with(42, PROJECTS)


async def test_off_the_tool_moves_without_a_lookup(move_tool):
    move, mail = move_tool

    await move(42, TRASH, _ctx())

    mail.move_message.assert_awaited_once_with(42, TRASH)
    mail.list_accounts.assert_not_awaited()


# --- junk flag --------------------------------------------------------------


def _flags_server() -> NextcloudMCPServer:
    mcp = NextcloudMCPServer("test")

    @mcp.tool()
    async def nc_mail_set_flags(
        message_id: int,
        seen: bool | None = None,
        flagged: bool | None = None,
        answered: bool | None = None,
        junk: bool | None = None,
    ) -> str:
        return "ok"

    return mcp


@pytest.mark.parametrize("junk", [True, "true", 1, "yes"])
async def test_on_refuses_marking_junk(set_flag, junk):
    set_flag(True)

    with pytest.raises(ToolError) as exc_info:
        await _flags_server().call_tool(
            "nc_mail_set_flags", {"message_id": 1, "junk": junk}
        )

    assert _KEY in str(exc_info.value)


@pytest.mark.parametrize(
    "arguments",
    [
        {"message_id": 1, "seen": True},
        {"message_id": 1, "junk": False},
        {"message_id": 1, "junk": None, "flagged": True},
    ],
)
async def test_on_allows_other_flags(set_flag, arguments):
    set_flag(True)

    result = await _flags_server().call_tool("nc_mail_set_flags", arguments)

    assert not result.is_error


async def test_off_allows_marking_junk():
    result = await _flags_server().call_tool(
        "nc_mail_set_flags", {"message_id": 1, "junk": True}
    )

    assert not result.is_error


# --- name fallback (no SPECIAL-USE, no role guessed) ------------------------


@pytest.mark.parametrize(
    "name",
    [
        "Trash",
        "Deleted Items",
        "Papierkorb",
        "Gelöschte Elemente",
        "JUNK",
        "Spam",
        "Junk E-mail",
        "INBOX.Deleted Messages",
        "Archive/Spam",
    ],
)
async def test_refuses_a_bin_known_only_by_name(name):
    mail = AsyncMock()
    mail.list_accounts.return_value = [{"id": 1}]
    mail.get_mailboxes.return_value = [_mailbox(1, "INBOX"), _mailbox(9, name)]

    assert await mail_move_refusal(mail, 9) is not None


async def test_refuses_a_bin_known_only_by_display_name():
    mail = AsyncMock()
    mail.list_accounts.return_value = [{"id": 1}]
    mail.get_mailboxes.return_value = [
        _mailbox(9, "Gel&APY-schte Elemente", displayName="Gelöschte Elemente")
    ]

    assert await mail_move_refusal(mail, 9) is not None


async def test_refuses_a_subfolder_of_a_bin_known_only_by_name():
    mail = AsyncMock()
    mail.list_accounts.return_value = [{"id": 1}]
    mail.get_mailboxes.return_value = [
        _mailbox(8, "Papierkorb", delimiter="/"),
        _mailbox(9, "Papierkorb/2026", delimiter="/"),
    ]

    assert await mail_move_refusal(mail, 9) is not None


@pytest.mark.parametrize("name", ["Trash talk", "Spammers list", "Projects.Junkyard"])
async def test_names_that_only_contain_a_bin_word_are_allowed(name):
    mail = AsyncMock()
    mail.list_accounts.return_value = [{"id": 1}]
    mail.get_mailboxes.return_value = [_mailbox(9, name, delimiter=".")]

    assert await mail_move_refusal(mail, 9) is None
