"""Operator switch that keeps destructive tools away from MCP clients.

With ``MCP_DISABLE_DESTRUCTIVE_TOOLS=true`` every tool annotated
``destructive_hint=True`` (permanent deletes, per ADR-017) is hidden from
``tools/list`` and refused in ``tools/call``. Recoverable operations -- moving
to trash, restoring, removing a tag -- are not marked destructive and stay
available, so an agent can still tidy up while nothing it does is permanent.

The same switch refuses ``nc_webdav_write_file`` with ``if_match="*"``, which
replaces a file without checking which version it replaces; the etag-guarded
write stays available, so an agent can still change a file it has read. A move
or copy never replaces anything at its destination: ``overwrite=True`` and
``if_destination_match`` are refused for both, and the request carries
``Overwrite: F``, so a file that appears there at the last moment is kept.

It also hides and refuses the tools that act towards other people in the
user's name (``SENDING_TOOLS``): sending mail, creating or widening shares,
sending in Talk, and importing a recipe from a URL (Nextcloud fetches any
address it is given). They are not destructive, but they reach outside the
user's own account. Calendar events stay available, but a call that names
attendees is refused, because Nextcloud mails them an invitation. Updating an
event that already has attendees is refused for the same reason
(``attendee_update_refusal``).

Moving mail into the trash or the junk mailbox is refused too
(``mail_move_refusal``): the Mail app can empty the trash on its own after a
retention period, and providers purge junk, so such a move is a delete with a
delay. Marking a message as junk is refused for the same reason, since the Mail
app may move it to the junk mailbox.

With ``MCP_ALLOW_MAIL_TRASH=true`` as well, one such move stays available:
``nc_mail_move_message`` into the account's own trash mailbox, for a message
of that account that is not already in the trash (``mail_move_check``). The
move is sent once. Junk, a subfolder of the trash, another account's trash and
``nc_mail_delete_message`` (which expunges a message already in the trash) stay
refused. The variable does nothing while the switch is off.

With ``MCP_ALLOW_CALENDAR_EVENT_DELETE=true`` as well, one delete stays
available: ``nc_calendar_delete_event`` for a whole event, which Nextcloud moves
into the calendar trash bin (the owner's, for a shared calendar). Only then, and
only for an event without attendees, on a server whose trash bin keeps it for a
day or more; deleting one date of a series is still refused, because that
rewrites the series and leaves nothing in the trash bin. The variable does
nothing while the switch is off, and like the switch it stops start-up on a
value that is neither true nor false.

Useful for deployments that hand an agent broad write access but want deletes
to stay a human action. Off by default. The switch fails closed: a value that
is neither a recognised true nor a recognised false spelling (empty counts as
neither) stops start-up
(``check_destructive_switch``), and if one appears later it counts as on, so a
typo cannot silently re-enable deletes.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import logging
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.config import cfg
from nextcloud_mcp_server.utils.parsing import _FALSE, _TRUE

logger = logging.getLogger(__name__)

_KEY = "MCP_DISABLE_DESTRUCTIVE_TOOLS"
_ALLOW_EVENT_DELETE_KEY = "MCP_ALLOW_CALENDAR_EVENT_DELETE"
_ALLOW_FILE_TRASH_KEY = "MCP_ALLOW_FILE_TRASH"
_ALLOW_ATTENDEE_EVENTS_KEY = "MCP_ALLOW_ATTENDEE_EVENT_CHANGES"
_ALLOW_MAIL_TRASH_KEY = "MCP_ALLOW_MAIL_TRASH"
_OPT_IN_KEYS = (
    _ALLOW_EVENT_DELETE_KEY,
    _ALLOW_FILE_TRASH_KEY,
    _ALLOW_ATTENDEE_EVENTS_KEY,
    _ALLOW_MAIL_TRASH_KEY,
)

# Destructive by annotation, but with the opt-in above they only ever move a
# whole event into the calendar trash bin (see ``calendar_event_delete_allowed``).
TRASH_DELETE_TOOLS = frozenset({"nc_calendar_delete_event"})

# Destructive by annotation, but it only ever deletes into a trash bin and
# refuses where it cannot tell that it would (see ``file_trash_allowed``).
FILE_TRASH_TOOLS = frozenset({"nc_webdav_move_to_trash"})

# Not destructive, but they act towards other people in the user's name.
SENDING_TOOLS = frozenset(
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

# Allowed, but not with attendees: Nextcloud sends each one an iMIP invitation.
ATTENDEE_TOOLS = frozenset(
    {
        "nc_calendar_create_event",
        "nc_calendar_update_event",
        "nc_calendar_create_meeting",
    }
)

# Values pydantic's lax bool mode reads as False. Anything else passed as a
# bool argument may become True, so only these count as "off".
_LAX_FALSE = frozenset({"0", "off", "f", "false", "n", "no"})

# Mailbox roles a move must not reach: the Mail app can empty the trash after a
# retention period, and providers purge junk.
_BIN_ROLES = ("trash", "junk")

# Folder names that mean trash or junk, for a server without SPECIAL-USE where
# the Mail app guessed no role either. Compared case-insensitively against the
# last segment of the mailbox name and against its display name.
_BIN_NAMES = {
    "trash": frozenset(
        {
            "trash",
            "deleted",
            "deleted items",
            "deleted messages",
            "papierkorb",
            "gelöschte elemente",
            "gelöschte objekte",
        }
    ),
    "junk": frozenset({"junk", "junk e-mail", "junk email", "spam", "bulk mail"}),
}


def _read_switch() -> bool | None:
    """True or False for a recognised value, None for anything else."""
    value = cfg(_KEY, False)
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    word = str(value).strip().lower()
    if word == "":
        # Elsewhere an empty flag means off. Here it is too easy to leave
        # behind by mistake, so it counts as unknown.
        return None
    if word in _TRUE:
        return True
    if word in _FALSE:
        return False
    return None


def _read_opt_in(key: str) -> bool | None:
    """True or False for a recognised value, None for anything else."""
    value = cfg(key, False)
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    word = str(value).strip().lower()
    if word == "":
        return None
    if word in _TRUE:
        return True
    if word in _FALSE:
        return False
    return None


def calendar_event_delete_allowed() -> bool:
    """Whether whole events may be deleted into the trash bin under the switch.

    An unrecognised value counts as no: unlike the switch itself, the safe
    reading of a typo here is the narrower one.
    """
    return _read_opt_in(_ALLOW_EVENT_DELETE_KEY) is True


def file_trash_allowed() -> bool:
    """Whether files and folders may be moved into a trash bin under the switch."""
    return _read_opt_in(_ALLOW_FILE_TRASH_KEY) is True


def mail_trash_allowed() -> bool:
    """Whether a message may be moved into its account's own trash mailbox."""
    return _read_opt_in(_ALLOW_MAIL_TRASH_KEY) is True


def attendee_event_changes_allowed() -> bool:
    """Whether events that already have attendees may be changed or deleted.

    Nextcloud mails the attendees on either. Adding attendees, bulk changes and
    meetings stay refused; deleting still needs MCP_ALLOW_CALENDAR_EVENT_DELETE.
    """
    return _read_opt_in(_ALLOW_ATTENDEE_EVENTS_KEY) is True


def check_destructive_switch() -> None:
    """Stop start-up on a value that is neither true nor false."""
    if _read_switch() is None:
        raise RuntimeError(
            f"{_KEY} has an unrecognised value; set it to true or false. "
            "The server does not start, so a typo cannot re-enable deletes."
        )
    for key in _OPT_IN_KEYS:
        if _read_opt_in(key) is None:
            raise RuntimeError(
                f"{key} has an unrecognised value; set it to true or false."
            )
    if _read_switch():
        logger.info(
            "%s is on: permanent deletes, forced overwrites, sending, sharing, "
            "invitations and recipe imports from a URL are refused",
            _KEY,
        )
        if calendar_event_delete_allowed():
            logger.info(
                "%s is on: whole calendar events without attendees may be "
                "deleted into the calendar trash bin",
                _ALLOW_EVENT_DELETE_KEY,
            )
        if file_trash_allowed():
            logger.info(
                "%s is on: files and folders may be moved into a trash bin",
                _ALLOW_FILE_TRASH_KEY,
            )
        if mail_trash_allowed():
            logger.info(
                "%s is on: a message may be moved into its account's own trash mailbox",
                _ALLOW_MAIL_TRASH_KEY,
            )
        if attendee_event_changes_allowed():
            logger.info(
                "%s is on: events that have attendees may be changed and deleted; "
                "Nextcloud mails the attendees",
                _ALLOW_ATTENDEE_EVENTS_KEY,
            )


def destructive_tools_disabled() -> bool:
    """Whether the switch is on; an unrecognised value counts as on."""
    state = _read_switch()
    if state is None:
        _log_unrecognised(repr(cfg(_KEY, False)))
        return True
    return state


@functools.cache
def _log_unrecognised(value: str) -> None:
    """Log once per value: the switch is read on every request."""
    logger.error(
        "Unrecognised %s=%s; treating it as on (deletes, forced overwrites, "
        "sending, sharing and invitations are refused). Set it to true or false.",
        _KEY,
        value,
    )


def _is_destructive(tool: Any) -> bool:
    annotations = getattr(tool, "annotations", None)
    return bool(annotations is not None and annotations.destructive_hint)


def _trash_delete_exempt(name: str | None) -> bool:
    if name in FILE_TRASH_TOOLS:
        return file_trash_allowed()
    return name in TRASH_DELETE_TOOLS and calendar_event_delete_allowed()


def _is_blocked(tool: Any) -> bool:
    name = getattr(tool, "name", None)
    if _trash_delete_exempt(name):
        return False
    return _is_destructive(tool) or name in SENDING_TOOLS


def hide_destructive_tools(tools: list) -> list:
    """Drop destructive tools from a listing when the switch is on."""
    if not destructive_tools_disabled():
        return tools
    return [tool for tool in tools if not _is_blocked(tool)]


def refuse_destructive_tool(mcp: Any, name: str) -> None:
    """Refuse a destructive tool when the switch is on.

    ``hide_destructive_tools`` already keeps it out of the listing, but a client
    may hold a stale tool list -- an explicit refusal beats running it.
    """
    if not destructive_tools_disabled():
        return
    if name in SENDING_TOOLS:
        raise ToolError(
            f"Tool {name} is disabled on this server: it sends or shares in the "
            f"user's name, and {_KEY} is set. Ask the user to do it in Nextcloud."
        )
    if _trash_delete_exempt(name):
        return
    tool = mcp._tool_manager.get_tool(name)
    if tool is not None and _is_destructive(tool):
        raise ToolError(
            f"Tool {name} is disabled on this server: it permanently deletes data, "
            "and MCP_DISABLE_DESTRUCTIVE_TOOLS is set. Ask the user to do it in "
            "Nextcloud, or use a recoverable alternative such as moving to trash."
        )


def _is_wildcard_etag(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if text[:2].upper() == "W/":
        text = text[2:]
    return text.strip().strip('"').strip() == "*"


# Tools that take reminder_email and/or reminders (VALARM lists).
REMINDER_TOOLS = frozenset(
    {
        "nc_calendar_create_event",
        "nc_calendar_update_event",
        "nc_calendar_create_todo",
        "nc_calendar_update_todo",
    }
)


def _sets_email_reminder(arguments: dict[str, Any]) -> bool:
    """Whether a call adds an EMAIL alarm (reminder_email, or an EMAIL entry)."""
    if _lax_true(arguments.get("reminder_email")):
        return True
    reminders = arguments.get("reminders")
    if isinstance(reminders, str):
        try:
            reminders = json.loads(reminders)
        except ValueError:
            return "email" in reminders.lower()
    if isinstance(reminders, dict):
        reminders = [reminders]
    if not isinstance(reminders, list):
        return False
    for entry in reminders:
        action = entry.get("action") if isinstance(entry, dict) else entry
        if isinstance(action, str) and action.strip().upper() == "EMAIL":
            return True
    return False


def _lax_true(value: Any) -> bool:
    """Whether pydantic's lax bool mode may read ``value`` as True."""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in _LAX_FALSE
    return True


def _names_attendees(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip(" ,\t\r\n") != ""
    return bool(value)


# A copy never replaces anything while the switch is on, with or without the
# destination's etag as condition: replacing deletes the old file.
COPY_REPLACE_REFUSAL = (
    "a copy may not replace anything at the destination. If a file with that "
    "name is already there, choose another name, or ask the user whether the "
    "old one should go to the trash first. Nothing was copied."
)


def blocked_call_reason(name: str, arguments: dict[str, Any]) -> str | None:
    """Why this call is refused while the switch is on, or None."""
    # Multi-action tools whose delete branch carries no destructive_hint. Only
    # the known safe actions pass, so an unexpected spelling is refused too.
    if name == "nc_calendar_bulk_operations" and arguments.get("operation") != "update":
        return (
            "only operation='update' is allowed: 'delete' removes events for good "
            "and 'move' deletes and re-creates them. Ask the user to do it in "
            "Nextcloud."
        )
    if name == "nc_calendar_manage_calendar" and arguments.get("action") not in (
        "list",
        "create",
        "update",
    ):
        return (
            "only the actions 'list', 'create' and 'update' are allowed: 'delete' "
            "removes a whole calendar. Ask the user to do it in Nextcloud."
        )
    if name in TRASH_DELETE_TOOLS and arguments.get("recurrence_id") not in (
        None,
        "",
    ):
        return (
            "deleting one date rewrites the series and leaves nothing in the "
            "trash bin to restore. Ask the user to remove that date in Nextcloud."
        )
    if name in ATTENDEE_TOOLS and _names_attendees(arguments.get("attendees")):
        return (
            "attendees would each get an invitation mail from Nextcloud. "
            "Create the event without attendees, and let the user invite them."
        )
    if name == "nc_webdav_write_file" and _is_wildcard_etag(arguments.get("if_match")):
        return (
            'if_match="*" overwrites the file whatever version it is. Read it '
            "with nc_webdav_read_file and pass the etag it returned instead."
        )
    if name == "nc_mail_set_flags" and _lax_true(arguments.get("junk")):
        return (
            "junk=True can make the Mail app move the message to the junk "
            "mailbox, which the provider may purge. Ask the user to mark it "
            "as junk in Nextcloud."
        )
    if name in REMINDER_TOOLS and _sets_email_reminder(arguments):
        return (
            "an email reminder would be mailed by Nextcloud, to the calendar's "
            "sharees and the event's attendees as well. Use a pop-up reminder "
            "(action DISPLAY) instead."
        )
    if name == "nc_webdav_move_resource" and (
        _lax_true(arguments.get("overwrite"))
        or arguments.get("if_destination_match") not in (None, "")
    ):
        return (
            "a move may not replace anything at the destination. Choose a free "
            "destination. Nothing was moved."
        )
    if name == "nc_webdav_copy_resource" and (
        _lax_true(arguments.get("overwrite"))
        or arguments.get("if_destination_match") not in (None, "")
    ):
        return COPY_REPLACE_REFUSAL
    return None


def refuse_blocked_call(name: str, arguments: dict[str, Any]) -> None:
    """Refuse an unchecked overwrite or an invitation when the switch is on."""
    if not destructive_tools_disabled():
        return
    reason = blocked_call_reason(name, arguments)
    if reason is not None:
        raise ToolError(
            f"{name}: refused on this server because {_KEY} is set. {reason}"
        )


def _bin_roles(mailbox: dict[str, Any], account: dict[str, Any]) -> set[str]:
    """Every bin role (``"trash"``, ``"junk"``) that any sign gives this mailbox.

    The signs are the special-use roles, the account's ``trashMailboxId`` /
    ``junkMailboxId`` and well-known folder names. They can disagree: Mail
    checks each of its folder settings on its own. So all of them count.
    """
    marked = _special_roles(mailbox)
    names = _name_variants(mailbox)
    mailbox_id = mailbox.get("databaseId")
    return {
        role
        for role in _BIN_ROLES
        if role in marked
        or (mailbox_id is not None and mailbox_id == account.get(f"{role}MailboxId"))
        or names & _BIN_NAMES[role]
    }


def _special_roles(mailbox: dict[str, Any]) -> set[str]:
    """The mailbox's special-use roles, lower-cased."""
    roles = {str(r).lower() for r in mailbox.get("specialUse") or []}
    special_role = mailbox.get("specialRole")
    if isinstance(special_role, str):
        roles.add(special_role.lower())
    return roles


def _name_variants(mailbox: dict[str, Any]) -> set[str]:
    """The mailbox's last name segment and display name, case-folded."""
    variants: set[str] = set()
    name = mailbox.get("name")
    if isinstance(name, str) and name:
        delimiter = mailbox.get("delimiter")
        delimiters = (
            [delimiter] if isinstance(delimiter, str) and delimiter else [".", "/"]
        )
        last = name
        for d in delimiters:
            last = last.rsplit(d, 1)[-1]
        variants.add(last.strip().casefold())
    display_name = mailbox.get("displayName")
    if isinstance(display_name, str) and display_name:
        variants.add(display_name.strip().casefold())
    return variants


def _is_inside(child: dict[str, Any], parent: dict[str, Any]) -> bool:
    """Whether ``child`` is ``parent`` or one of its subfolders."""
    if child is parent:
        return True
    child_name = child.get("name")
    parent_name = parent.get("name")
    if not isinstance(child_name, str) or not isinstance(parent_name, str):
        return False
    delimiter = parent.get("delimiter")
    delimiters = [delimiter] if isinstance(delimiter, str) and delimiter else [".", "/"]
    return any(child_name.startswith(parent_name + d) for d in delimiters)


def trash_retention_note(account: dict[str, Any]) -> str:
    """What the Mail app does with this account's trash on its own."""
    provider = " The mail provider may have its own rule for the trash."
    if "trashRetentionDays" not in account:
        return (
            "Whether the Mail app empties this account's trash by itself is "
            "unknown." + provider
        )
    days = account["trashRetentionDays"]
    if isinstance(days, int) and not isinstance(days, bool) and days > 0:
        return (
            f"This account's trash retention is {days} days: the Mail app "
            f"deletes a message for good about {days} days after it arrived in "
            "the trash." + provider
        )
    return (
        "This account's trash retention is off: the Mail app does not empty "
        "the trash by itself." + provider
    )


async def _look_up_destination(
    mail: Any, destination_mailbox_id: int
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]] | str:
    """The destination's account, its mailboxes and the destination, or why not.

    Fails closed: a destination that cannot be looked up, or that belongs to
    no account, gives the reason for refusing instead.
    """
    try:
        for account in await mail.list_accounts():
            account_id = account.get("id", account.get("accountId"))
            if account_id is None:
                continue
            mailboxes = await mail.get_mailboxes(account_id)
            destination = next(
                (m for m in mailboxes if m.get("databaseId") == destination_mailbox_id),
                None,
            )
            if destination is not None:
                return account, mailboxes, destination
    except Exception:
        logger.warning(
            "Could not check mailbox %s before a move; refusing it",
            destination_mailbox_id,
            exc_info=True,
        )
        return (
            f"mailbox {destination_mailbox_id} could not be checked, so the "
            "move is refused. Try again, or ask the user to move it in Nextcloud."
        )
    return (
        f"mailbox {destination_mailbox_id} was not found in any mail account, so "
        "the move is refused. Use a databaseId from nc_mail_list_mailboxes."
    )


def _bin_roles_around(
    mailbox: dict[str, Any],
    account: dict[str, Any],
    mailboxes: list[dict[str, Any]],
) -> tuple[set[str], set[str]]:
    """The bin roles of the mailbox itself, and of the mailboxes it is below."""
    above: set[str] = set()
    for other in mailboxes:
        if other is not mailbox and _is_inside(mailbox, other):
            above |= _bin_roles(other, account)
    return _bin_roles(mailbox, account), above


def _bin_refusal(destination_mailbox_id: int, role: str) -> str:
    return (
        f"mailbox {destination_mailbox_id} is the {role} mailbox or inside it, "
        "and a move there is a delete with a delay. Ask the user to do it in "
        "Nextcloud."
    )


def _worst_role(roles: set[str]) -> str:
    """Junk wins over trash: nothing may go there, whatever else it is."""
    return "junk" if "junk" in roles else "trash"


async def mail_move_refusal(mail: Any, destination_mailbox_id: int) -> str | None:
    """Why moving mail into this mailbox is refused, or None.

    Refuses the trash and the junk mailbox and their subfolders, found by
    special-use role, by the account's ``trashMailboxId`` / ``junkMailboxId``,
    or, for servers that flag neither, by a well-known folder name such as
    "Trash", "Deleted Items", "Papierkorb", "Junk" or "Spam". Fails closed: a
    destination that cannot be looked up, or that belongs to no account, is
    refused as well. :func:`mail_move_check` adds the one exception.
    """
    found = await _look_up_destination(mail, destination_mailbox_id)
    if isinstance(found, str):
        return found
    account, mailboxes, destination = found
    own, above = _bin_roles_around(destination, account, mailboxes)
    if not own | above:
        return None
    return _bin_refusal(destination_mailbox_id, _worst_role(own | above))


@dataclasses.dataclass(frozen=True)
class MailTrashMove:
    """A move into the account's own trash mailbox that may go out, once."""

    account: dict[str, Any]
    trash_mailbox_id: int


def _mail_move_error(reason: str) -> ToolError:
    return ToolError(
        f"nc_mail_move_message: refused on this server because {_KEY} is set. {reason}"
    )


async def mail_move_check(
    mail: Any, message_id: int, destination_mailbox_id: int
) -> MailTrashMove | None:
    """Refuse a mail move into a bin while the switch is on.

    Returns None for an ordinary move (or while the switch is off), and a
    :class:`MailTrashMove` for the one move into a bin that may go out: with
    ``MCP_ALLOW_MAIL_TRASH``, into the trash mailbox of the message's own
    account (the account's ``trashMailboxId``, not a subfolder or a
    look-alike), for a message that is not already in the trash or below it.
    Any sign of junk on that mailbox, or a bin above it, rules the exception
    out, even if the account names the mailbox as its trash.
    Looks at the message first. Raises ``ToolError`` for everything else,
    before anything is sent.
    """
    if not destructive_tools_disabled():
        return None
    found = await _look_up_destination(mail, destination_mailbox_id)
    if isinstance(found, str):
        raise _mail_move_error(found)
    account, mailboxes, destination = found
    own, above = _bin_roles_around(destination, account, mailboxes)
    roles = own | above
    if not roles:
        return None
    if "junk" in roles:
        raise _mail_move_error(_bin_refusal(destination_mailbox_id, "junk"))
    if not mail_trash_allowed():
        raise _mail_move_error(
            _bin_refusal(destination_mailbox_id, "trash")
            + " "
            + trash_retention_note(account)
        )
    trash_id = account.get("trashMailboxId")
    if trash_id is None or destination.get("databaseId") != trash_id:
        where = "none is set" if trash_id is None else f"mailbox {trash_id}"
        raise _mail_move_error(
            f"mailbox {destination_mailbox_id} is inside the trash or looks "
            "like one, but only the account's own trash mailbox itself "
            f"({where}) may take a message. Nothing was moved."
        )
    if above:
        raise _mail_move_error(
            f"mailbox {destination_mailbox_id} is set as the account's trash but "
            "is inside another trash mailbox, so it is unclear which one is the "
            "trash. Ask the user to check the account's default folders in "
            "Nextcloud Mail. Nothing was moved."
        )
    try:
        record = await mail.get_message_record(message_id)
    except Exception:
        logger.warning(
            "Could not look at message %s before a move to the trash; refusing it",
            message_id,
            exc_info=True,
        )
        raise _mail_move_error(
            f"message {message_id} could not be looked at, so it is unclear "
            "where it is. Nothing was moved."
        ) from None
    source_id = record.get("mailboxId")
    source = next(
        (
            m
            for m in mailboxes
            if source_id is not None and m.get("databaseId") == source_id
        ),
        None,
    )
    if source is None:
        raise _mail_move_error(
            f"message {message_id} is not in the account of mailbox "
            f"{destination_mailbox_id}, and a message may only go to its own "
            "account's trash. Nothing was moved."
        )
    if any(
        "trash" in _bin_roles(m, account) and _is_inside(source, m) for m in mailboxes
    ):
        raise _mail_move_error(
            f"message {message_id} is already in the trash (mailbox "
            f"{source_id}), and deleting it from there would be for good. Ask "
            "the user to do it in Nextcloud. Nothing was moved."
        )
    return MailTrashMove(account=account, trash_mailbox_id=trash_id)


# What a drafts mailbox must not be at the same time. ``all`` and ``flagged``
# are views of other mailboxes on some servers.
_NOT_DRAFTS_ROLES = ("trash", "junk", "inbox", "sent", "archive", "all", "flagged")
_NOT_DRAFTS_SETTINGS = ("trash", "junk", "sent", "archive", "snooze")


async def mail_draft_check(mail: Any, account_id: int) -> None:
    """Refuse to save a draft unless it is clear that it lands in Drafts.

    Mail writes a draft to whatever mailbox the account's ``draftsMailboxId``
    names and does not check what that is. A bin there would purge the draft.
    While the switch is on, that mailbox must exist in this very account, be
    neither trash nor junk nor below one, and have no other role. An account
    without the setting is refused too: Mail would create a mailbox by itself.
    Raises ``ToolError`` before anything is staged. The folder settings are
    read right before the save; a change after that is not noticed.
    """
    if not destructive_tools_disabled():
        return
    reason = await _draft_refusal(mail, account_id)
    if reason is not None:
        raise ToolError(
            f"nc_mail_save_draft: refused on this server because {_KEY} is set. "
            f"{reason} Nothing was sent and no draft was saved."
        )


async def _draft_refusal(mail: Any, account_id: int) -> str | None:
    fix = (
        "Ask the user to check the account's default folders in Nextcloud Mail "
        "(account settings)."
    )
    try:
        accounts = [
            a
            for a in await mail.list_accounts()
            if a.get("id", a.get("accountId")) == account_id
        ]
        if len(accounts) != 1:
            return (
                f"mail account {account_id} was not found. Use an id from "
                "nc_mail_list_accounts."
            )
        account = accounts[0]
        drafts_id = account.get("draftsMailboxId")
        if drafts_id is None:
            return f"mail account {account_id} has no Drafts mailbox set. {fix}"
        mailboxes = await mail.get_mailboxes(account_id)
        found = [m for m in mailboxes if m.get("databaseId") == drafts_id]
        if len(found) != 1 or found[0].get("accountId", account_id) != account_id:
            return (
                f"the Drafts mailbox {drafts_id} set for mail account {account_id} "
                f"is not one of its mailboxes. {fix}"
            )
        drafts = found[0]
        own, above = _bin_roles_around(drafts, account, mailboxes)
        if own | above:
            return (
                f"the Drafts mailbox {drafts_id} set for mail account {account_id} "
                f"is the {_worst_role(own | above)} mailbox or inside it, where a "
                f"draft can be deleted by itself. {fix}"
            )
        others = _special_roles(drafts) & set(_NOT_DRAFTS_ROLES) | {
            name
            for name in _NOT_DRAFTS_SETTINGS
            if account.get(f"{name}MailboxId") == drafts_id
        }
        if others:
            return (
                f"the Drafts mailbox {drafts_id} set for mail account {account_id} "
                f"is also its {', '.join(sorted(others))} mailbox. {fix}"
            )
    except Exception:
        logger.warning(
            "Could not check the drafts mailbox of mail account %s; refusing the draft",
            account_id,
            exc_info=True,
        )
        return (
            f"the Drafts mailbox of mail account {account_id} could not be "
            "checked. Try again later."
        )
    return None


def calendar_delete_refusal(reason: str) -> ToolError:
    """The error for a trash-bin delete that would not be safe."""
    return ToolError(
        f"nc_calendar_delete_event: refused on this server because {_KEY} is "
        f"set: {reason}"
    )


ATTENDEE_MAIL_NOTICE = (
    "This event has guests: Nextcloud emails each of them about this change."
)
ATTENDEE_CANCEL_NOTICE = (
    "This event had guests: Nextcloud emails each of them a cancellation, and "
    "restoring the event does not take that back."
)


def move_refusal(reason: str) -> ToolError:
    """The error for a move that could take a file from someone or replace one."""
    return ToolError(
        f"nc_webdav_move_resource: refused on this server because {_KEY} is "
        f"set: {reason} Nothing was moved."
    )


def copy_refusal(reason: str) -> ToolError:
    """The error for a guarded copy that must not go out yet."""
    return ToolError(
        f"nc_webdav_copy_resource: refused on this server because {_KEY} is "
        f"set: {reason} Nothing was copied."
    )


def attendee_update_refusal(reason: str) -> ToolError:
    """The error for updating an event whose attendees Nextcloud would mail."""
    return ToolError(
        f"nc_calendar_update_event: refused on this server because {_KEY} is "
        f"set: {reason}"
    )
