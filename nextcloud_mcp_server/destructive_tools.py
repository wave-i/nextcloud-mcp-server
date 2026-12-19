"""Operator switch that keeps destructive tools away from MCP clients.

With ``MCP_DISABLE_DESTRUCTIVE_TOOLS=true`` every tool annotated
``destructive_hint=True`` (permanent deletes, per ADR-017) is hidden from
``tools/list`` and refused in ``tools/call``. Recoverable operations -- moving
to trash, restoring, removing a tag -- are not marked destructive and stay
available, so an agent can still tidy up while nothing it does is permanent.

The same switch refuses the forced overwrites that replace a file without
checking which version it replaces: ``nc_webdav_write_file`` with
``if_match="*"``, and ``nc_webdav_move_resource`` / ``nc_webdav_copy_resource``
with ``overwrite=True`` but no ``if_destination_match``. The etag-guarded forms
stay available, so an agent can still change a file it has read.

It also hides and refuses the tools that act towards other people in the
user's name (``SENDING_TOOLS``): sending mail, creating or widening shares,
sending in Talk, and importing a recipe from a URL (Nextcloud fetches any
address it is given). They are not destructive, but they reach outside the
user's own account. Calendar events stay available, but a call that names
attendees is refused, because Nextcloud mails them an invitation.

Useful for deployments that hand an agent broad write access but want deletes
to stay a human action. Off by default. The switch fails closed: a value that
is neither a recognised true nor a recognised false spelling (empty counts as
neither) stops start-up
(``check_destructive_switch``), and if one appears later it counts as on, so a
typo cannot silently re-enable deletes.
"""

from __future__ import annotations

import functools
import logging
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.config import cfg
from nextcloud_mcp_server.utils.parsing import _FALSE, _TRUE

logger = logging.getLogger(__name__)

_KEY = "MCP_DISABLE_DESTRUCTIVE_TOOLS"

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

# Values pydantic's lax bool mode reads as False. Anything else passed as
# ``overwrite`` may become True, so only these count as "no overwrite".
_OVERWRITE_OFF = frozenset({"0", "off", "f", "false", "n", "no"})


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


def check_destructive_switch() -> None:
    """Stop start-up on a value that is neither true nor false."""
    if _read_switch() is None:
        raise RuntimeError(
            f"{_KEY} has an unrecognised value; set it to true or false. "
            "The server does not start, so a typo cannot re-enable deletes."
        )
    if _read_switch():
        logger.info(
            "%s is on: permanent deletes, forced overwrites, sending, sharing, "
            "invitations and recipe imports from a URL are refused",
            _KEY,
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


def _is_blocked(tool: Any) -> bool:
    return _is_destructive(tool) or getattr(tool, "name", None) in SENDING_TOOLS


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


def _overwrite_requested(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in _OVERWRITE_OFF
    return True


def _names_attendees(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip(" ,\t\r\n") != ""
    return bool(value)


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
    if name in ("nc_webdav_move_resource", "nc_webdav_copy_resource"):
        if _overwrite_requested(arguments.get("overwrite")) and arguments.get(
            "if_destination_match"
        ) in (None, ""):
            return (
                "overwrite=True without if_destination_match replaces the "
                "destination whatever version it is. Pass the destination's "
                "etag as if_destination_match, or choose a free destination."
            )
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
