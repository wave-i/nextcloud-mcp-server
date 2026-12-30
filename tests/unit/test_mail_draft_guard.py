"""MCP_DISABLE_DESTRUCTIVE_TOOLS and drafts: only into a clear Drafts mailbox.

Mail writes a draft to whatever mailbox the account's ``draftsMailboxId``
names. With the switch on, ``nc_mail_save_draft`` looks at that mailbox first,
also when no signature is wanted, and stages nothing unless it is this
account's own, outside trash and junk, and has no other role.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.server.mail import configure_mail_tools

pytestmark = pytest.mark.unit

SWITCH = "MCP_DISABLE_DESTRUCTIVE_TOOLS"
INBOX, DRAFTS, TRASH, JUNK, OTHER_DRAFTS = 1, 2, 3, 4, 22


@pytest.fixture
def switch():
    def apply(value: Any) -> None:
        set_override(SWITCH, value)
        _reload_config()

    yield apply
    set_override(SWITCH, _DEFAULTS[SWITCH.lower()])
    _reload_config()


@pytest.fixture(autouse=True)
def basicauth_mode():
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


def _fake_mail(settings: dict | None = None, boxes: dict | None = None) -> AsyncMock:
    def box(database_id: int, name: str, role: str, account: int = 1) -> dict:
        return {
            "databaseId": database_id,
            "accountId": account,
            "name": name,
            "specialUse": [role],
            "specialRole": role,
            "delimiter": ".",
        }

    account = {
        "id": 1,
        "draftsMailboxId": DRAFTS,
        "trashMailboxId": TRASH,
        "junkMailboxId": JUNK,
        **(settings or {}),
    }
    mailboxes = {
        1: [
            box(INBOX, "INBOX", "inbox"),
            box(DRAFTS, "Drafts", "drafts"),
            box(TRASH, "Trash", "trash"),
            box(JUNK, "Junk", "junk"),
        ],
        2: [box(OTHER_DRAFTS, "Drafts", "drafts", account=2)],
    }
    for mailbox in mailboxes[1]:
        mailbox.update((boxes or {}).get(mailbox["databaseId"], {}))
    mail = AsyncMock()
    mail.list_accounts.return_value = [account, {"id": 2, "draftsMailboxId": 22}]
    mail.get_mailboxes.side_effect = lambda account_id: mailboxes[account_id]
    mail.save_draft.return_value = {
        "draft": {"id": 42, "accountId": 1},
        "response": {"status": "success", "data": "Message moved to IMAP"},
    }
    return mail


async def _save(mocker, mail: AsyncMock, account_id: int = 1, **extra: Any):
    async def fake_get_client(ctx):
        return SimpleNamespace(mail=mail)

    mocker.patch(
        "nextcloud_mcp_server.server.mail.get_client", side_effect=fake_get_client
    )
    mcp = MCPServer(name="test-mail-draft-guard")
    configure_mail_tools(mcp)
    save = mcp._tool_manager.get_tool("nc_mail_save_draft").fn
    ctx = SimpleNamespace(request_context=SimpleNamespace())
    return await save(account_id, [], "s", "b", ctx, **extra)


@pytest.mark.parametrize(
    "boxes",
    [
        {},
        {DRAFTS: {"specialUse": [], "specialRole": 0, "name": "INBOX.Entwürfe"}},
    ],
    ids=["flagged", "only-the-setting"],
)
async def test_a_clear_drafts_mailbox_takes_the_draft(mocker, switch, boxes):
    switch(True)
    mail = _fake_mail(boxes=boxes)

    await _save(mocker, mail)

    mail.save_draft.assert_awaited_once()


BIN = "is the {} mailbox or inside it, where a draft can be deleted"
REFUSED = {
    "unset": ({"draftsMailboxId": None}, {}, "has no Drafts mailbox set"),
    "gone": ({"draftsMailboxId": 99}, {}, "is not one of its mailboxes"),
    "other-account": (
        {"draftsMailboxId": OTHER_DRAFTS},
        {},
        "is not one of its mailboxes",
    ),
    "foreign-in-the-list": (
        {},
        {DRAFTS: {"accountId": 2}},
        "is not one of its mailboxes",
    ),
    "set-to-junk": ({"draftsMailboxId": JUNK}, {}, BIN.format("junk")),
    "set-to-trash": ({"draftsMailboxId": TRASH}, {}, BIN.format("trash")),
    "also-the-junk-setting": ({"junkMailboxId": DRAFTS}, {}, BIN.format("junk")),
    "also-the-trash-setting": ({"trashMailboxId": DRAFTS}, {}, BIN.format("trash")),
    "also-flagged-junk": (
        {},
        {DRAFTS: {"specialUse": ["drafts", "junk"]}},
        BIN.format("junk"),
    ),
    "named-spam": ({}, {DRAFTS: {"displayName": "Spam"}}, BIN.format("junk")),
    "below-trash": ({}, {DRAFTS: {"name": "Trash.Drafts"}}, BIN.format("trash")),
    "below-junk": ({}, {DRAFTS: {"name": "Junk.Drafts"}}, BIN.format("junk")),
    "set-to-inbox": ({"draftsMailboxId": INBOX}, {}, "is also its inbox mailbox"),
    "also-sent": ({"sentMailboxId": DRAFTS}, {}, "is also its sent mailbox"),
}


@pytest.mark.parametrize("include_signature", [True, False])
@pytest.mark.parametrize("case", REFUSED)
async def test_refused_before_anything_is_staged(
    mocker, switch, case, include_signature
):
    settings, boxes, why = REFUSED[case]
    switch(True)
    mail = _fake_mail(settings, boxes)

    with pytest.raises(ToolError) as e:
        # is_html=False and no signature: the path that reads no account else.
        await _save(mocker, mail, is_html=False, include_signature=include_signature)

    assert why in str(e.value)
    assert str(e.value).startswith(
        f"nc_mail_save_draft: refused on this server because {SWITCH} is set. "
    )
    assert "Nothing was sent and no draft was saved." in str(e.value)
    mail.save_draft.assert_not_awaited()


async def test_an_unknown_account_is_refused(mocker, switch):
    switch(True)
    mail = _fake_mail()

    with pytest.raises(ToolError, match="mail account 0 was not found"):
        await _save(mocker, mail, account_id=0)

    mail.save_draft.assert_not_awaited()


@pytest.mark.parametrize("call", ["list_accounts", "get_mailboxes"])
async def test_a_failed_look_is_refused(mocker, switch, call):
    switch(True)
    mail = _fake_mail()
    getattr(mail, call).side_effect = httpx2.ReadTimeout("https://nc/secret")

    with pytest.raises(ToolError, match="could not be checked") as e:
        await _save(mocker, mail)

    assert "secret" not in str(e.value)
    mail.save_draft.assert_not_awaited()


async def test_without_the_switch_mail_picks_the_mailbox(mocker, switch):
    switch(False)
    mail = _fake_mail({"draftsMailboxId": None})

    await _save(mocker, mail, is_html=False, include_signature=False)

    mail.list_accounts.assert_not_awaited()
    mail.save_draft.assert_awaited_once()
