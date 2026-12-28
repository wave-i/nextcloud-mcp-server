"""nc_webdav_move_to_trash: delete a file or folder only into a trash bin.

With MCP_DISABLE_DESTRUCTIVE_TOOLS on, the tool is listed only with
MCP_ALLOW_FILE_TRASH. Before anything is deleted it refuses where Nextcloud
would not keep the file (no trash bin, a share or collective root, external,
federated or group-folder storage, no delete permission). Afterwards it checks
the trash bin and says honestly where the file went and who can restore it.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

import httpx2
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.webdav import FileTrashUnavailableError, WebDAVClient

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.destructive_tools import check_destructive_switch
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
from tests.unit._nc34_answers import server_clock, trash_listing, xml_headers  # noqa: F401

pytestmark = pytest.mark.unit

_SWITCH = "MCP_DISABLE_DESTRUCTIVE_TOOLS"
_ALLOW = "MCP_ALLOW_FILE_TRASH"
TOOL = "nc_webdav_move_to_trash"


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


def _props(
    *,
    owner: str = "agent",
    mount_type: str = "",
    permissions: str = "RGDNVW",
    mount_root: str = "false",
    folder: bool = False,
) -> bytes:
    kind = "<d:collection/>" if folder else ""
    return (
        '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
        'xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns">'
        "<d:response><d:href>@HREF@</d:href><d:propstat>"
        f"<d:prop><oc:owner-id>{owner}</oc:owner-id>"
        f"<nc:mount-type>{mount_type}</nc:mount-type>"
        f"<oc:permissions>{permissions}</oc:permissions>"
        f"<nc:is-mount-root>{mount_root}</nc:is-mount-root>"
        "<oc:fileid>42</oc:fileid><d:getetag>&quot;e1&quot;</d:getetag>"
        f"<d:resourcetype>{kind}</d:resourcetype></d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        "</d:multistatus>"
    ).encode()


def _error(status: int, method: str = "PROPFIND") -> httpx2.HTTPStatusError:
    request = httpx2.Request(method, "http://nc/dav")
    return httpx2.HTTPStatusError(
        str(status), request=request, response=httpx2.Response(status, request=request)
    )


def _client(
    mocker,
    props: bytes | int,
    *,
    trash_available: bool = True,
    after: dict[str, str | None] | None = None,
) -> Any:
    """A real WebDAVClient whose requests are recorded, not sent.

    The trash bin gains one entry for the deleted path (relative to the
    collective ``.Collectives/c`` for a page), unless ``after`` says otherwise.
    """
    client: Any = WebDAVClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "agent")
    client._ensure_principal_id = mocker.AsyncMock()
    before = {"old.d1": "old"}

    async def snapshot():
        deleted = [c.args[1] for c in _deletes(client)]
        if not deleted:
            return trash_listing(before)
        if after is not None:
            return trash_listing({**before, **after})
        path = unquote(deleted[0].split("/files/agent/", 1)[1])
        path = path.removeprefix(".Collectives/c/")
        return trash_listing({**before, path.rsplit("/", 1)[-1] + ".d2": path})

    client._trash_snapshot = mocker.AsyncMock(side_effect=snapshot)

    async def request(method, url, **kwargs):
        if method == "PROPFIND" and "/trashbin/" in url:
            if not trash_available:
                raise _error(404)
            return mocker.Mock(status_code=207, content=b"")
        if method == "PROPFIND":
            if isinstance(props, int):
                raise _error(props)
            body = props
            if url.endswith("/.Collectives/c"):
                body = _props(
                    mount_type="collective",
                    permissions="RMGDNVCK",
                    mount_root="true",
                    folder=True,
                )
            # Like Nextcloud: one response whose href is the requested path.
            return httpx2.Response(
                207,
                content=body.replace(b"@HREF@", url.encode()),
                request=httpx2.Request(method, "http://nc" + url),
                headers=xml_headers(),
            )
        return mocker.Mock(status_code=204, content=b"")

    client._make_request = mocker.AsyncMock(side_effect=request)
    return client


def _deletes(client) -> list:
    return [c for c in client._make_request.await_args_list if c.args[0] == "DELETE"]


# --- the client --------------------------------------------------------------


async def test_own_file_lands_in_own_trash(mocker):
    client = _client(mocker, _props())

    result = await client.move_to_trash("x.txt")

    (delete,) = _deletes(client)
    assert "X-NC-Skip-Trashbin" not in str(delete)
    assert result["where"] == "own"
    assert result["entry_ids"] == ["x.txt.d2"]
    assert result["recovery"] == "confirmed"


async def test_file_in_shared_folder_lands_in_owners_trash(mocker):
    client = _client(
        mocker, _props(owner="tim", mount_type="shared", permissions="SRGDNVW")
    )

    result = await client.move_to_trash("sdir/x.txt")

    assert result["where"] == "owner"
    assert result["owner"] == "tim"


async def test_collective_page_lands_in_the_collective_trash(mocker):
    client = _client(mocker, _props(mount_type="collective", permissions="RMGDNVW"))

    result = await client.move_to_trash(".Collectives/c/x.txt")

    assert result["where"] == "collective"


@pytest.mark.parametrize(
    ("props", "trash_available", "reason"),
    [
        (_props(), False, "no files trash bin"),
        (
            _props(owner="tim", mount_type="shared", mount_root="true"),
            True,
            "root of a share",
        ),
        (_props(mount_type="collective", mount_root="true"), True, "root of a share"),
        (
            _props(mount_type="external", permissions="RMGDNVW"),
            True,
            "cannot be checked",
        ),
        (_props(mount_type="group", permissions="RMGDNVW"), True, "cannot be checked"),
        (
            _props(mount_type="shared", permissions="SRMGDNVW"),
            True,
            "cannot be checked",
        ),
        (
            _props(owner="tim", mount_type="shared", permissions="SRGNVW"),
            True,
            "may not delete",
        ),
    ],
    ids=[
        "no-trash",
        "share-root",
        "collective-root",
        "external",
        "group-folder",
        "federated",
        "no-delete-right",
    ],
)
async def test_refused_before_anything_is_deleted(
    mocker, props, trash_available, reason
):
    client = _client(mocker, props, trash_available=trash_available)

    with pytest.raises(FileTrashUnavailableError, match=reason):
        await client.move_to_trash("x.txt")

    assert _deletes(client) == []


async def test_missing_path_is_absent_and_deletes_nothing(mocker):
    client = _client(mocker, 404)

    result = await client.move_to_trash("gone.txt")

    assert result == {"status_code": None, "recovery": "absent", "entry_ids": []}
    assert _deletes(client) == []


def test_refusal_is_a_value_error():
    assert issubclass(FileTrashUnavailableError, ValueError)


# --- the tool ----------------------------------------------------------------


def _server() -> NextcloudMCPServer:
    mcp = NextcloudMCPServer("test")
    configure_webdav_tools(mcp)
    return mcp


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

    assert (TOOL in names) is listed
    if switch:
        assert "nc_webdav_delete_resource" not in names


async def test_allow_keeps_permanent_delete_refused(flags):
    flags(True, True)

    with pytest.raises(ToolError, match="permanently deletes"):
        await _server().call_tool("nc_webdav_delete_resource", {"path": "x.txt"})


async def test_switch_on_without_allow_refuses(flags, tool_client, mocker):
    flags(True, False)
    client = _client(mocker, _props())
    tool_client(client)

    with pytest.raises(ToolError):
        await _server().call_tool(TOOL, {"path": "x.txt"})

    assert _deletes(client) == []


async def test_tool_says_who_can_restore_a_shared_file(flags, tool_client, mocker):
    flags(True, True)
    tool_client(
        _client(mocker, _props(owner="tim", mount_type="shared", permissions="SRGDNVW"))
    )

    result = await _server().call_tool(TOOL, {"path": "sdir/x.txt"})

    assert "tim, should find it" in str(result)
    assert "cannot be checked from here" in str(result)
    assert "Only tim" not in str(result)


async def test_tool_refusal_says_nothing_was_deleted(flags, tool_client, mocker):
    flags(True, True)
    client = _client(mocker, _props(mount_type="group", permissions="RMGDNVW"))
    tool_client(client)

    with pytest.raises(ToolError, match="Nothing was deleted"):
        await _server().call_tool(TOOL, {"path": "team/x.txt"})

    assert _deletes(client) == []


async def test_own_file_missing_from_trash_afterwards_is_reported(
    flags, tool_client, mocker
):
    flags(True, True)
    tool_client(_client(mocker, _props(), after={}))

    result = await _server().call_tool(TOOL, {"path": "x.txt"})

    assert "may have deleted it permanently" in str(result)


def test_default_is_off():
    assert _DEFAULTS["mcp_allow_file_trash"] is False


@pytest.mark.parametrize("value", ["", "maybe"])
def test_unrecognised_value_stops_start_up(flags, value):
    flags(True, value)

    with pytest.raises(RuntimeError, match=_ALLOW):
        check_destructive_switch()


async def test_collective_page_is_refused_with_the_switch_on(
    flags, tool_client, mocker
):
    flags(True, True)
    client = _client(mocker, _props(mount_type="collective", permissions="RMGDNVW"))
    tool_client(client)

    with pytest.raises(ToolError, match="page in a collective.*Nothing was deleted"):
        await _server().call_tool(TOOL, {"path": ".Collectives/c/x.md"})

    assert _deletes(client) == []


async def test_collective_page_goes_to_its_trash_with_the_switch_off(
    flags, tool_client, mocker
):
    flags(False, False)
    tool_client(
        _client(
            mocker,
            _props(mount_type="collective", permissions="RMGDNVW"),
            after={"x.md.d2": "x.md"},
        )
    )

    result = await _server().call_tool(TOOL, {"path": ".Collectives/c/x.md"})

    assert "collective's page trash" in str(result)
