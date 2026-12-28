"""With MCP_DISABLE_DESTRUCTIVE_TOOLS on, a move must not take a file from anyone.

nc_webdav_move_resource then goes through ``WebDAVClient.guarded_move``: it
refuses, before anything changes, a move out of or into a collective, of a
share or collective root, onto an existing destination, from someone's share
into the account's own files or another person's share, and anything on
external, federated or group-folder storage. Overwrite is refused before
Nextcloud is asked. Email reminders are refused the same way.
"""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.webdav import MoveRefusedError, WebDAVClient

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.destructive_tools import blocked_call_reason
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
from tests.unit._nc34_answers import server_clock  # noqa: F401

pytestmark = pytest.mark.unit

_SWITCH = "MCP_DISABLE_DESTRUCTIVE_TOOLS"

OWN = {"owner": "dot", "mount_type": "", "permissions": "RGDNVCK", "mount_root": False}
HOME = dict(OWN)
TIM = {
    "owner": "tim",
    "mount_type": "shared",
    "permissions": "SRGDNVCK",
    "mount_root": False,
}
TIM_ROOT = {**TIM, "mount_root": True}
ANNA = {**TIM, "owner": "anna"}
COLL = {
    "owner": "dot",
    "mount_type": "collective",
    "permissions": "RMGDNVCK",
    "mount_root": False,
}
COLL_ROOT = {**COLL, "mount_root": True}
EXT = {
    "owner": "dot",
    "mount_type": "external",
    "permissions": "RMGDNVCK",
    "mount_root": False,
}
GROUP = {
    "owner": "dot",
    "mount_type": "group",
    "permissions": "RMGDNVCK",
    "mount_root": False,
}
FEDERATED = {**TIM, "permissions": "SRMGDNVCK"}

TREE: dict[str, dict[str, Any]] = {
    "": HOME,
    "own.txt": OWN,
    "own": OWN,
    "own/sub": OWN,
    "taken.txt": OWN,
    "tim": TIM_ROOT,
    "tim/a.txt": TIM,
    "tim/sub": TIM,
    "tim2": TIM_ROOT,
    "anna": {**ANNA, "mount_root": True},
    ".Collectives/c": COLL_ROOT,
    ".Collectives/c/page.md": COLL,
    "ext": {**EXT, "mount_root": True},
    "ext/f.txt": EXT,
    "team": {**GROUP, "mount_root": True},
    "team/f.txt": GROUP,
    "fed": {**FEDERATED, "mount_root": True},
    "fed/f.txt": FEDERATED,
}


def _described(path: str) -> dict[str, Any] | None:
    """TREE's entry with the identity a look also reads (file id, ETag, kind)."""
    found = TREE.get(path)
    if found is None:
        return None
    folder = "." not in path.rpartition("/")[2]
    return {**found, "fileid": f"id-{path}", "etag": '"e1"', "folder": folder}


def _client(mocker, *, move_status: int = 201) -> Any:
    """Looks come from TREE; the guarded MOVE is recorded at _make_request."""
    client: Any = WebDAVClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    async def props(path: str):
        return _described(path)

    async def request(method, url, **kwargs):
        response = httpx2.Response(
            move_status, request=httpx2.Request(method, "http://nc" + url)
        )
        if move_status >= 400:
            raise httpx2.HTTPStatusError(
                str(move_status), request=response.request, response=response
            )
        return response

    client._mount_props = mocker.AsyncMock(side_effect=props)
    client._make_request = mocker.AsyncMock(side_effect=request)
    # The unguarded path (switch off) still goes through _transfer_resource.
    client._transfer_resource = mocker.AsyncMock(
        return_value={"status_code": move_status}
    )
    return client


def _moves(client) -> list:
    return [c for c in client._make_request.await_args_list if c.args[0] == "MOVE"]


@pytest.mark.parametrize(
    ("source", "destination"),
    [
        ("own.txt", "renamed.txt"),
        ("own.txt", "own/sub/moved.txt"),
        ("own.txt", "tim/given.txt"),
        ("tim/a.txt", "tim/renamed.txt"),
        ("tim/a.txt", "tim/sub/a.txt"),
        ("tim/a.txt", "tim2/a.txt"),
    ],
    ids=[
        "rename",
        "own-to-own",
        "own-into-share",
        "rename-in-share",
        "within-share",
        "between-tims-shares",
    ],
)
async def test_allowed_moves(mocker, source, destination):
    client = _client(mocker)

    result = await client.guarded_move(source, destination)

    (move,) = _moves(client)
    assert move.args[1] == client._webdav_path(source)
    headers = move.kwargs["headers"]
    assert headers["Overwrite"] == "F"
    assert headers["Destination"].endswith(client._webdav_path(destination))
    assert headers["If-Match"] == '"e1"'
    assert move.kwargs["send_once"] is True
    assert result["status_code"] == 201


@pytest.mark.parametrize(
    ("source", "destination", "reason"),
    [
        ("tim/a.txt", "mine.txt", "belongs to tim .* own files"),
        ("tim/a.txt", "own/mine.txt", "belongs to tim .* own files"),
        (
            "tim/a.txt",
            "anna/a.txt",
            "belongs to tim and the destination folder to anna",
        ),
        (".Collectives/c/page.md", "page.md", "is in a collective"),
        ("own.txt", ".Collectives/c/own.txt", "would be in a collective"),
        ("tim", "tim-renamed", "root of a share or a collective"),
        (".Collectives/c", "c", "root of a share or a collective"),
        ("ext/f.txt", "f.txt", "external, federated or group-folder"),
        ("team/f.txt", "f.txt", "external, federated or group-folder"),
        ("fed/f.txt", "f.txt", "external, federated or group-folder"),
        ("own.txt", "team/own.txt", "external, federated or group-folder"),
        ("own.txt", "taken.txt", "already exists"),
        ("missing.txt", "x.txt", "source 'missing.txt' does not exist"),
        ("own.txt", "nowhere/x.txt", "destination folder 'nowhere' does not exist"),
        ("", "x.txt", "empty path"),
        ("own.txt", "/", "empty path"),
    ],
)
async def test_refused_before_anything_moves(mocker, source, destination, reason):
    client = _client(mocker)

    with pytest.raises(MoveRefusedError, match=reason):
        await client.guarded_move(source, destination)

    assert _moves(client) == []


@pytest.mark.parametrize(
    ("source", "destination"),
    [
        ("//tim//a.txt", "mine.txt"),
        ("./tim/./a.txt/", "mine.txt"),
        ("tim/a.txt", "/./mine.txt/"),
    ],
)
async def test_spelling_does_not_get_around_it(mocker, source, destination):
    client = _client(mocker)

    with pytest.raises(MoveRefusedError, match="own files"):
        await client.guarded_move(source, destination)

    assert _moves(client) == []


@pytest.mark.parametrize(
    ("source", "destination"),
    [
        ("tim/../own.txt", "x.txt"),
        ("own.txt", "tim/../../other/x.txt"),
        ("own.txt", "tim\\..\\x"),
    ],
)
async def test_dot_dot_is_refused(mocker, source, destination):
    client = _client(mocker)

    with pytest.raises(ValueError, match="'..'"):
        await client.guarded_move(source, destination)

    assert _moves(client) == []


async def test_412_with_the_destination_now_taken_says_so(mocker):
    client = _client(mocker, move_status=412)
    seen: list[str] = []

    async def props(path: str):
        # Free at both looks before the MOVE, taken by the time of the 412.
        seen.append(path)
        if path == "new.txt":
            return _described("own.txt") if seen.count(path) > 2 else None
        return _described(path)

    client._mount_props = mocker.AsyncMock(side_effect=props)

    with pytest.raises(MoveRefusedError, match="already exists"):
        await client.guarded_move("own.txt", "new.txt")

    assert len(_moves(client)) == 1


async def test_412_with_the_destination_free_says_the_source_changed(mocker):
    client = _client(mocker, move_status=412)

    with pytest.raises(MoveRefusedError, match="source 'own.txt' changed after"):
        await client.guarded_move("own.txt", "new.txt")

    assert len(_moves(client)) == 1


async def test_unreadable_source_is_refused(mocker):
    client = _client(mocker)
    request = httpx2.Request("PROPFIND", "http://nc/dav")
    client._mount_props = mocker.AsyncMock(
        side_effect=httpx2.HTTPStatusError(
            "500", request=request, response=httpx2.Response(500, request=request)
        )
    )

    with pytest.raises(MoveRefusedError, match="cannot be read"):
        await client.guarded_move("own.txt", "x.txt")


# --- the tool ----------------------------------------------------------------


@pytest.fixture
def switch():
    def _apply(value) -> None:
        set_override(_SWITCH, value)
        _reload_config()

    yield _apply
    set_override(_SWITCH, _DEFAULTS[_SWITCH.lower()])
    _reload_config()


@pytest.fixture
def tool_client(mocker):
    def _apply(client) -> None:
        mocker.patch(
            "nextcloud_mcp_server.server.webdav.get_client",
            mocker.AsyncMock(return_value=mocker.MagicMock(webdav=client)),
        )
        mocker.patch(
            "nextcloud_mcp_server.server.webdav.get_excluded_file_paths",
            mocker.AsyncMock(return_value=set()),
        )
        mocker.patch(
            "nextcloud_mcp_server.auth.scope_authorization.get_settings",
            return_value=mocker.MagicMock(enable_login_flow=False),
        )

    return _apply


def _server() -> NextcloudMCPServer:
    mcp = NextcloudMCPServer("test")
    configure_webdav_tools(mcp)
    return mcp


async def test_tool_uses_the_guard_with_the_switch_on(switch, tool_client, mocker):
    switch(True)
    client = _client(mocker)
    tool_client(client)

    with pytest.raises(
        ToolError,
        match=r"nc_webdav_move_resource: refused on this server because "
        r"MCP_DISABLE_DESTRUCTIVE_TOOLS is set: .*own files.* Nothing was moved\.$",
    ):
        await _server().call_tool(
            "nc_webdav_move_resource",
            {"source_path": "tim/a.txt", "destination_path": "mine.txt"},
        )

    assert _moves(client) == []


async def test_tool_moves_freely_with_the_switch_off(switch, tool_client, mocker):
    switch(False)
    client = _client(mocker)
    tool_client(client)

    await _server().call_tool(
        "nc_webdav_move_resource",
        {"source_path": "tim/a.txt", "destination_path": "mine.txt"},
    )

    client._mount_props.assert_not_awaited()


@pytest.mark.parametrize(
    "arguments",
    [
        {"overwrite": True},
        {"overwrite": "yes"},
        {"overwrite": True, "if_destination_match": '"e1"'},
        {"if_destination_match": '"e1"'},
    ],
)
def test_overwriting_move_is_refused_before_lookup(arguments):
    reason = blocked_call_reason(
        "nc_webdav_move_resource",
        {"source_path": "a", "destination_path": "b", **arguments},
    )

    assert reason is not None
    assert reason.startswith("a move may not replace anything")


@pytest.mark.parametrize(
    "arguments",
    [
        {"overwrite": True},
        {"overwrite": "yes"},
        {"overwrite": True, "if_destination_match": '"e1"'},
        {"if_destination_match": '"e1"'},
    ],
)
def test_a_copy_that_could_replace_is_refused(arguments):
    # Tim, 28 Dec: dot can move and copy files but not replace.
    reason = blocked_call_reason(
        "nc_webdav_copy_resource",
        {"source_path": "a", "destination_path": "b", **arguments},
    )

    assert reason is not None
    assert reason.startswith("a copy may not replace anything at the destination.")
    assert "ask the user whether the old one should go to the trash first" in reason


@pytest.mark.parametrize("arguments", [{}, {"overwrite": False}])
def test_a_copy_to_a_free_name_is_allowed(arguments):
    call = {"source_path": "a", "destination_path": "b", **arguments}
    assert blocked_call_reason("nc_webdav_copy_resource", call) is None


# --- email reminders ---------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "nc_calendar_create_event",
        "nc_calendar_update_event",
        "nc_calendar_create_todo",
        "nc_calendar_update_todo",
    ],
)
@pytest.mark.parametrize(
    "arguments",
    [
        {"reminder_email": True},
        {"reminder_email": "true"},
        {"reminder_email": 1},
        {"reminders": [{"action": "EMAIL", "minutes_before": 10}]},
        {
            "reminders": [
                {"action": "DISPLAY", "minutes_before": 5},
                {"action": "email", "minutes_before": 10},
            ]
        },
        {"reminders": [{"action": " Email ", "minutes_before": 10}]},
        {"reminders": '[{"action": "EMAIL", "minutes_before": 10}]'},
    ],
)
def test_email_reminder_is_refused(name, arguments):
    reason = blocked_call_reason(name, arguments)

    assert reason is not None
    assert reason.startswith("an email reminder would be mailed by Nextcloud")


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"reminder_email": False},
        {"reminder_email": "false"},
        {"reminders": []},
        {"reminders": [{"action": "DISPLAY", "minutes_before": 5}]},
        {"reminders": [{"action": "AUDIO", "minutes_before": 5}]},
        {"reminder_minutes": 15},
    ],
)
def test_popup_reminders_and_removal_stay_allowed(arguments):
    assert blocked_call_reason("nc_calendar_update_event", arguments) is None


@pytest.mark.parametrize(
    ("answer", "success"),
    [
        ({"status_code": 201}, True),
        ({"status_code": 207, "unclear": True, "message": "unclear"}, False),
        ({"status_code": None, "unclear": True, "message": "unclear"}, False),
    ],
    ids=["clear", "207", "no-answer"],
)
async def test_tool_reports_an_unclear_move_as_no_success(
    switch, tool_client, mocker, answer, success
):
    switch(True)
    client = mocker.MagicMock()
    client.guarded_move = mocker.AsyncMock(return_value=answer)
    tool_client(client)

    result = await _server().call_tool(
        "nc_webdav_move_resource",
        {"source_path": "own", "destination_path": "box/own"},
    )

    structured = result[1] if isinstance(result, tuple) else result.structured_content
    assert structured["success"] is success
