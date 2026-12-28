"""The guards accept only what Nextcloud 34 really sends.

Round 74 of the review found values and answers the guards accepted although
Nextcloud 34 never sends them: a wildcard or a list as ETag (sent on verbatim
as ``If-Match``), blank owners and file ids, ``DENIED`` as permissions, a
resource type with more in it than one empty collection, a file as the
destination folder, nested or failed blocks in the trash listing, ``..`` as a
trash entry, and a 404 to the DELETE that the tool reported as "nothing was
deleted". Each case here is refused before anything is sent (or, after the
DELETE, reported as unclear with no entry id).

The allowlist comes from Nextcloud 34.0.4 itself, measured on a local
instance and read in its source: status lines ``HTTP/1.1 200 OK`` and
``HTTP/1.1 404 Not Found``, hrefs as absolute paths, owner ids as
``User\\Manager::validateUserId`` allows them, decimal file ids, ETags as
lower-case hex in double quotes, permissions as ``DavUtil::getDavPermissions``
writes them (``S R M G D N V`` then ``W`` for a file or ``CK`` for a folder),
resource types ``<d:resourcetype/>`` or ``<d:resourcetype><d:collection/>
</d:resourcetype>``, trash entries ``<name>.d<time>``, MOVE 201, DELETE 204.

Everything runs below ``_make_request``: a real ``WebDAVClient`` over an httpx2
transport that counts what is sent.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, unquote

import httpx2
import pytest
from nextcloud_client.webdav import (
    FileTrashUnavailableError,
    MoveRefusedError,
    WebDAVClient,
)

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.models.webdav import MoveToTrashResponse
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
from tests.unit._nc34_answers import (  # noqa: F401
    date_header,
    server_clock,
    trash_bin_xml,
    trash_entry_xml,
    trash_xml,
    xml_headers,
)

pytestmark = pytest.mark.unit

FILES = "/remote.php/dav/files/dot/"
TRASH = "/remote.php/dav/trashbin/dot/trash"
NS = 'xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns"'
OK = "HTTP/1.1 200 OK"
GONE = "HTTP/1.1 404 Not Found"

# Values as raw XML text, exactly as they go into the answer.
FILE = {
    "owner": "dot",
    "type": "",
    "perms": "RGDNVW",
    "root": "false",
    "id": "9",
    "etag": "&quot;3f2a9c&quot;",
    "kind": "",
}
DIR = {**FILE, "perms": "RGDNVCK", "id": "8", "kind": "<d:collection/>"}
SHARED = {**FILE, "owner": "tim", "type": "shared", "perms": "SRGDNVW", "id": "20"}
SHARED_DIR = {**SHARED, "perms": "SRGDNVCK", "id": "21", "kind": "<d:collection/>"}
SHARE_ROOT = {**SHARED_DIR, "root": "true", "id": "22"}

# Paths: own files, a folder tim shared ("tim") with a nested share inside it
# ("tim/in", also tim's), and a file named with spaces at both ends.
TREE: dict[str, Any] = {
    "": {**DIR, "id": "1", "perms": "GDNVCK"},
    "notes.txt": FILE,
    "box": DIR,
    "folder": DIR,
    "plain.txt": {**FILE, "id": "12"},
    " spaced name .txt ": {**FILE, "id": "13"},
    "tim": SHARE_ROOT,
    "tim/a.txt": SHARED,
    "tim/sub": SHARED_DIR,
    "tim/in": {**SHARE_ROOT, "id": "23"},
    "tim/in/deep": {**SHARED_DIR, "id": "24"},
}


def _node_xml(href: str, node: dict[str, str]) -> bytes:
    if "raw" in node:
        return node["raw"].replace("@HREF@", href).encode()
    return (
        f'<?xml version="1.0"?><d:multistatus {NS}><d:response><d:href>{href}</d:href>'
        f"<d:propstat><d:prop><oc:owner-id>{node['owner']}</oc:owner-id>"
        f"<nc:mount-type>{node['type']}</nc:mount-type>"
        f"<oc:permissions>{node['perms']}</oc:permissions>"
        f"<nc:is-mount-root>{node['root']}</nc:is-mount-root>"
        f"<oc:fileid>{node['id']}</oc:fileid>"
        f"<d:getetag>{node['etag']}</d:getetag>"
        f"<d:resourcetype>{node['kind']}</d:resourcetype></d:prop>"
        f"<d:status>{node.get('status', OK)}</d:status></d:propstat></d:response>"
        "</d:multistatus>"
    ).encode()


def _row(entry_id: str, location: str | None, status: str = OK, **parts: Any) -> str:
    """One trash entry; ``location`` is raw XML text, None puts it in a 404."""
    return trash_entry_xml(entry_id, location, status=status, href=entry_id, **parts)


def listing(*rows: str, bin_status: str = GONE) -> bytes:
    return trash_xml(*rows, bin_row=trash_bin_xml(bin_status))


BEFORE = listing(_row("old.txt.d1", "old.txt"))


class Dav:
    """Answers looks and listings; counts the MOVE and DELETE requests.

    ``later`` gives a path other values from its second look on (None: gone).
    """

    def __init__(
        self,
        *,
        later: dict[str, Any] | None = None,
        first: dict[str, Any] | None = None,
        listings: list[bytes] | None = None,
        move: int = 201,
        delete: int = 204,
    ):
        self.tree = {**TREE, **(first or {})}
        self.later = later or {}
        self.listings = list(listings or [BEFORE, BEFORE])
        self.move = move
        self.delete = delete
        self.looks: dict[str, int] = {}
        self.sent: dict[str, list[str]] = {"MOVE": [], "DELETE": []}

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        path = unquote(request.url.path)
        if request.method == "PROPFIND" and path.rstrip("/") == TRASH:
            if request.headers.get("Depth") == "0":
                return httpx2.Response(207, content=listing(), headers=xml_headers())
            return httpx2.Response(
                207, content=self.listings.pop(0), headers=xml_headers()
            )
        if request.method == "PROPFIND":
            name = path[len(FILES) :].rstrip("/")
            self.looks[name] = self.looks.get(name, 0) + 1
            node = self.tree.get(name)
            if self.looks[name] > 1 and name in self.later:
                node = self.later[name]
            if node is None:
                return httpx2.Response(404, headers=date_header())
            return httpx2.Response(
                207,
                content=_node_xml(request.url.raw_path.decode(), node),
                headers=xml_headers(),
            )
        if request.method in self.sent:
            self.sent[request.method].append(path)
            status = self.move if request.method == "MOVE" else self.delete
            return httpx2.Response(status, headers=date_header())
        raise AssertionError(f"unexpected {request.method} {path}")


def _client(mocker, dav: Dav) -> Any:
    http = httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(dav))
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()
    return client


SWITCHES = ("MCP_DISABLE_DESTRUCTIVE_TOOLS", "MCP_ALLOW_FILE_TRASH")


@pytest.fixture
def switch_on():
    for key in SWITCHES:
        set_override(key, True)
    _reload_config()
    yield
    for key in SWITCHES:
        set_override(key, _DEFAULTS[key.lower()])
    _reload_config()


def _server(mocker, client: Any) -> NextcloudMCPServer:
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
    mcp = NextcloudMCPServer("test")
    configure_webdav_tools(mcp)
    return mcp


async def _trash_tool(mocker, dav: Dav, path: str) -> MoveToTrashResponse:
    mcp = _server(mocker, _client(mocker, dav))
    result = await mcp.call_tool("nc_webdav_move_to_trash", {"path": path})
    structured = result[1] if isinstance(result, tuple) else result.structured_content
    # Through the response model, as a client reads it.
    return MoveToTrashResponse.model_validate(structured)


PLACES = pytest.mark.parametrize(
    "path", ["notes.txt", "tim/a.txt"], ids=["own", "shared"]
)


# --- 1. "nothing there" only from a look, never from the DELETE --------------


@PLACES
@pytest.mark.parametrize("look", [1, 2], ids=["first-look", "second-look"])
async def test_gone_at_a_look_is_absent_and_sends_nothing(
    mocker, switch_on, path, look
):
    dav = Dav(first={path: None} if look == 1 else None, later={path: None})

    answer = await _trash_tool(mocker, dav, path)

    assert answer.recovery == "absent"
    assert answer.status_code is None
    assert answer.entry_ids == []
    assert "nothing was deleted" in answer.message
    assert dav.sent["DELETE"] == []


@PLACES
async def test_a_404_to_the_delete_itself_is_unclear_through_the_tool(
    mocker, switch_on, path
):
    dav = Dav(delete=404)

    answer = await _trash_tool(mocker, dav, path)

    assert len(dav.sent["DELETE"]) == 1
    assert answer.success is False
    assert answer.recovery == "unclear_delete"
    assert answer.status_code == 404
    assert answer.entry_ids == []
    assert "nothing was deleted" not in answer.message
    assert "Tell the user" in answer.message


def test_the_model_knows_absent():
    answer = MoveToTrashResponse(
        success=True, path="x", recovery="absent", message="No such file."
    )
    assert answer.status_code is None


# --- 2. one concrete strong ETag, on both looks ----------------------------

BAD_ETAGS = {
    "wildcard": "*",
    "quoted-wildcard": "&quot;*&quot;",
    "list": "&quot;v1&quot;, &quot;v2&quot;",
    "blank": "",
    "spaces": "   ",
    "weak": "W/&quot;3f2a9c&quot;",
    "unquoted": "3f2a9c",
    "half-quoted": "&quot;3f2a9c",
    "empty-quotes": "&quot;&quot;",
    "space-inside": "&quot;3f2a 9c&quot;",
    "space-around": " &quot;3f2a9c&quot;",
    "upper-case": "&quot;3F2A9C&quot;",
    "nested-element": "<d:x/>",
}


def _changed(path: str, look: int, **values: str) -> dict[str, Any]:
    """``path`` with ``values`` from the first look (look 1) or the second."""
    node = {**TREE[path], **values}
    return {"first": {path: node}} if look == 1 else {"later": {path: node}}


@pytest.mark.parametrize("etag", BAD_ETAGS.values(), ids=BAD_ETAGS.keys())
@pytest.mark.parametrize("look", [1, 2], ids=["first-look", "second-look"])
async def test_an_etag_nextcloud_does_not_write_refuses_the_move(mocker, etag, look):
    dav = Dav(**_changed("notes.txt", look, etag=etag))

    with pytest.raises(MoveRefusedError, match="did not clearly describe"):
        await _client(mocker, dav).guarded_move("notes.txt", "box/notes.txt")

    assert dav.sent["MOVE"] == []


@pytest.mark.parametrize("etag", BAD_ETAGS.values(), ids=BAD_ETAGS.keys())
@pytest.mark.parametrize("look", [1, 2], ids=["first-look", "second-look"])
async def test_an_etag_nextcloud_does_not_write_refuses_the_delete(mocker, etag, look):
    dav = Dav(**_changed("notes.txt", look, etag=etag))

    with pytest.raises(FileTrashUnavailableError, match="clearly"):
        await _client(mocker, dav).move_to_trash("notes.txt")

    assert dav.sent["DELETE"] == []


async def test_the_condition_sent_is_the_etag_of_the_look(mocker):
    dav = Dav()
    seen: list[str] = []
    original = dav.__call__

    def spy(request: httpx2.Request) -> httpx2.Response:
        if request.method in ("MOVE", "DELETE"):
            seen.append(request.headers.get("If-Match", ""))
        return original(request)

    http = httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(spy))
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    await client.guarded_move("notes.txt", "box/notes.txt")
    dav.later["notes.txt"] = None  # moved away; look again for the delete
    dav.tree["plain.txt"] = TREE["plain.txt"]
    dav.listings = [BEFORE, listing(_row("plain.txt.d2", "plain.txt"))]
    await client.move_to_trash("plain.txt")

    assert seen == ['"3f2a9c"', '"3f2a9c"']


# --- 3. owners, file ids, permissions and kinds as Nextcloud writes them -----

BAD_VALUES = {
    "owner-blank": {"owner": ""},
    "owner-spaces": {"owner": "   "},
    "owner-space-before": {"owner": " dot"},
    "owner-space-after": {"owner": "dot "},
    "owner-dots": {"owner": ".."},
    "owner-slash": {"owner": "d/ot"},
    "owner-nested": {"owner": "<d:x/>"},
    "fileid-blank": {"id": ""},
    "fileid-spaces": {"id": "  "},
    "fileid-space-after": {"id": "9 "},
    "fileid-letters": {"id": "abc"},
    "fileid-negative": {"id": "-9"},
    "fileid-zero": {"id": "0"},
    "perms-denied": {"perms": "DENIED"},
    "perms-blank": {"perms": ""},
    "perms-space": {"perms": "RGDNVW "},
    "perms-twice": {"perms": "RGDDNVW"},
    "perms-out-of-order": {"perms": "GRDNVW"},
    "perms-unknown-letter": {"perms": "RGDNVWX"},
    "perms-folder-letters-on-a-file": {"perms": "RGDNVCK"},
    "kind-text": {"kind": "collection"},
    "kind-text-and-collection": {"kind": "<d:collection/>x"},
    "kind-nested-in-collection": {"kind": "<d:collection><d:x/></d:collection>"},
    "kind-text-in-collection": {"kind": "<d:collection>x</d:collection>"},
    "kind-two-collections": {"kind": "<d:collection/><d:collection/>"},
    "kind-collection-attribute": {"kind": '<d:collection d:x="1"/>'},
    "kind-foreign": {"kind": "<oc:x/>"},
    "kind-spaces": {"kind": " "},
    "root-flag": {"root": "1"},
    "status-http-1.0": {"status": "HTTP/1.0 200 OK"},
    "status-http-2": {"status": "HTTP/2 200 OK"},
    "status-other-reason": {"status": "HTTP/1.1 200 Fine"},
    "status-space": {"status": "HTTP/1.1 200 OK "},
}


@pytest.mark.parametrize("values", BAD_VALUES.values(), ids=BAD_VALUES.keys())
@pytest.mark.parametrize("look", [1, 2], ids=["first-look", "second-look"])
async def test_a_value_nextcloud_does_not_write_refuses_the_move(mocker, values, look):
    dav = Dav(**_changed("notes.txt", look, **values))

    with pytest.raises(MoveRefusedError):
        await _client(mocker, dav).guarded_move("notes.txt", "box/notes.txt")

    assert dav.sent["MOVE"] == []


@pytest.mark.parametrize("values", BAD_VALUES.values(), ids=BAD_VALUES.keys())
@pytest.mark.parametrize("look", [1, 2], ids=["first-look", "second-look"])
async def test_a_value_nextcloud_does_not_write_refuses_the_delete(
    mocker, values, look
):
    dav = Dav(**_changed("notes.txt", look, **values))

    with pytest.raises(FileTrashUnavailableError):
        await _client(mocker, dav).move_to_trash("notes.txt")

    assert dav.sent["DELETE"] == []


@pytest.mark.parametrize(
    "values",
    [
        {"perms": "RGDNVW"},
        {"kind": "<d:collection><d:x/></d:collection>"},
        {"kind": "<d:collection>x</d:collection>"},
        {"kind": "<d:collection/>x"},
        {"kind": '<d:collection d:x="1"/>'},
        {"kind": "<d:collection/><d:collection/>"},
        {"kind": "x<d:collection/>"},
    ],
    ids=[
        "file-letters-on-a-folder",
        "nested-in-collection",
        "text-in-collection",
        "text-after-collection",
        "attribute-on-collection",
        "two-collections",
        "text-before-collection",
    ],
)
async def test_a_folder_described_unclearly_is_neither_moved_nor_deleted(
    mocker, values
):
    dav = Dav(first={"folder": {**DIR, **values}})
    client = _client(mocker, dav)

    with pytest.raises(MoveRefusedError):
        await client.guarded_move("folder", "box/folder")
    with pytest.raises(FileTrashUnavailableError):
        await client.move_to_trash("folder")

    assert dav.sent == {"MOVE": [], "DELETE": []}


async def test_blank_owners_on_both_shares_do_not_count_as_the_same_owner(mocker):
    blank = {"owner": "   "}
    dav = Dav(
        first={"tim/a.txt": {**SHARED, **blank}, "tim/sub": {**SHARED_DIR, **blank}}
    )

    with pytest.raises(MoveRefusedError):
        await _client(mocker, dav).guarded_move("tim/a.txt", "tim/sub/a.txt")

    assert dav.sent["MOVE"] == []


@pytest.mark.parametrize("parent", ["plain.txt", "tim/a.txt"], ids=["own", "shared"])
async def test_a_file_as_destination_folder_refuses_the_move(mocker, parent):
    dav = Dav()

    with pytest.raises(MoveRefusedError, match="is a file"):
        await _client(mocker, dav).guarded_move("notes.txt", f"{parent}/notes.txt")

    assert dav.sent["MOVE"] == []


async def test_real_names_are_not_trimmed(mocker):
    # A name with spaces at both ends is a real name; an owner with a space
    # inside is a real user id. Both are accepted as they are.
    dav = Dav(first={" spaced name .txt ": {**FILE, "id": "13", "owner": "dot"}})
    tree_owner = {**SHARED, "owner": "tim martin"}
    dav.tree["tim/a.txt"] = tree_owner
    dav.tree["tim/sub"] = {**SHARED_DIR, "owner": "tim martin"}
    client = _client(mocker, dav)

    await client.guarded_move(" spaced name .txt ", "box/ spaced name .txt ")
    await client.guarded_move("tim/a.txt", "tim/sub/a.txt")

    assert dav.sent["MOVE"] == [
        FILES + " spaced name .txt ",
        FILES + "tim/a.txt",
    ]


# --- 4. the trash listing ----------------------------------------------------

BAD_LISTINGS = {
    "nested-location": listing(
        _row("old.txt.d1", "old.txt"), _row("x.d5", "<d:x>notes.txt</d:x>")
    ),
    "text-and-element-location": listing(
        _row("old.txt.d1", "old.txt"), _row("x.d5", "notes.txt<d:x/>")
    ),
    "500-on-the-bin": listing(
        _row("old.txt.d1", "old.txt"), bin_status="HTTP/1.1 500 Internal Server Error"
    ),
    "500-on-an-entry": listing(
        _row("old.txt.d1", "old.txt"),
        _row("x.d5", "x", status="HTTP/1.1 500 Internal Server Error"),
    ),
    "location-left-out": listing(_row("old.txt.d1", "old.txt"), _row("x.d5", None)),
    "entry-dot-dot": listing(_row("old.txt.d1", "old.txt"), _row("..", "x")),
    "entry-encoded-dot-dot": listing(
        _row("old.txt.d1", "old.txt"), _row("%2E%2E", "x")
    ),
    "entry-dot": listing(_row("old.txt.d1", "old.txt"), _row(".", "x")),
    "entry-without-time": listing(_row("old.txt.d1", "old.txt"), _row("x.txt", "x")),
    "entry-letters-as-time": listing(
        _row("old.txt.d1", "old.txt"), _row("x.txt.dabc", "x")
    ),
    "status-http-1.0": listing(_row("old.txt.d1", "old.txt", status="HTTP/1.0 200 OK")),
}


@pytest.mark.parametrize("bad", BAD_LISTINGS.values(), ids=BAD_LISTINGS.keys())
async def test_a_bad_first_listing_deletes_nothing(mocker, bad):
    dav = Dav(listings=[bad])

    with pytest.raises(FileTrashUnavailableError, match="trash bin could not be read"):
        await _client(mocker, dav).move_to_trash("notes.txt")

    assert dav.sent["DELETE"] == []


@pytest.mark.parametrize("bad", BAD_LISTINGS.values(), ids=BAD_LISTINGS.keys())
async def test_a_bad_second_listing_confirms_nothing(mocker, bad):
    dav = Dav(listings=[BEFORE, bad])

    result = await _client(mocker, dav).move_to_trash("notes.txt")

    assert len(dav.sent["DELETE"]) == 1
    assert result["recovery"] == "unreadable"
    assert result["entry_ids"] == []


async def test_a_good_match_beside_a_nested_one_confirms_nothing(mocker):
    after = listing(
        _row("old.txt.d1", "old.txt"),
        _row("notes.txt.d5", "notes.txt"),
        _row("notes.txt.d6", "<d:x>notes.txt</d:x>"),
    )
    dav = Dav(listings=[BEFORE, after])

    result = await _client(mocker, dav).move_to_trash("notes.txt")

    assert result["recovery"] == "unreadable"
    assert result["entry_ids"] == []


async def test_an_entry_without_a_location_refuses_the_first_listing(mocker):
    # Nextcloud 34 lists every entry's location in the 200 block.
    first = listing(_row("old.txt.d1", "old.txt"), _row("x.d1", None))
    dav = Dav(listings=[first])

    with pytest.raises(FileTrashUnavailableError, match="leaves out"):
        await _client(mocker, dav).move_to_trash("notes.txt")

    assert dav.sent["DELETE"] == []


async def test_an_entry_without_a_location_after_the_delete_confirms_nothing(mocker):
    after = listing(
        _row("old.txt.d1", "old.txt"),
        _row("x.d2", None),
        _row("notes.txt.d2", "notes.txt"),
    )
    dav = Dav(listings=[BEFORE, after])

    result = await _client(mocker, dav).move_to_trash("notes.txt")

    assert result["recovery"] == "unreadable"
    assert result["entry_ids"] == []
    assert len(dav.sent["DELETE"]) == 1


# --- 5. a folder that changed between the looks ------------------------------

FOLDERS = pytest.mark.parametrize(
    "folder",
    ["folder", "tim/sub", "tim/in/deep"],
    ids=["own", "shared", "nested-share"],
)


@FOLDERS
async def test_a_source_folder_whose_etag_changed_is_not_moved(mocker, folder):
    dav = Dav(later={folder: {**TREE[folder], "etag": "&quot;77aa&quot;"}})
    destination = folder.rpartition("/")[0] + "/moved" if "/" in folder else "box/moved"

    with pytest.raises(MoveRefusedError, match="changed while it was being checked"):
        await _client(mocker, dav).guarded_move(folder, destination)

    assert dav.sent["MOVE"] == []


@FOLDERS
async def test_a_folder_whose_etag_changed_is_not_deleted(mocker, folder):
    dav = Dav(later={folder: {**TREE[folder], "etag": "&quot;77aa&quot;"}})

    with pytest.raises(FileTrashUnavailableError, match="changed while it was"):
        await _client(mocker, dav).move_to_trash(folder)

    assert dav.sent["DELETE"] == []


@pytest.mark.parametrize(
    ("source", "parent"),
    [("notes.txt", "box"), ("tim/a.txt", "tim/sub"), ("tim/a.txt", "tim/in/deep")],
    ids=["own", "shared", "nested-share"],
)
async def test_the_destination_folder_may_change(mocker, source, parent):
    dav = Dav(later={parent: {**TREE[parent], "etag": "&quot;77aa&quot;"}})

    await _client(mocker, dav).guarded_move(source, f"{parent}/moved")

    assert len(dav.sent["MOVE"]) == 1


# --- answers to the guarded verbs --------------------------------------------


async def test_a_200_to_the_delete_is_unclear(mocker):
    # Nextcloud 34 answers 204; anything else after sending is unclear.
    dav = Dav(delete=200, listings=[BEFORE, listing(_row("notes.txt.d5", "notes.txt"))])

    result = await _client(mocker, dav).move_to_trash("notes.txt")

    assert result["recovery"] == "unclear_delete"
    assert result["entry_ids"] == []


async def test_a_412_to_a_folder_delete_is_unclear_not_refused(mocker):
    # The folder is deleted without a condition, so a 412 says nothing clear.
    dav = Dav(delete=412)

    result = await _client(mocker, dav).move_to_trash("folder")

    assert len(dav.sent["DELETE"]) == 1
    assert result["recovery"] == "unclear_delete"
    assert result["status_code"] == 412


async def test_a_412_to_a_file_delete_is_refused(mocker):
    dav = Dav(delete=412)

    with pytest.raises(FileTrashUnavailableError, match="changed after it was"):
        await _client(mocker, dav).move_to_trash("notes.txt")


@pytest.mark.parametrize("status", [200, 204, 207], ids=["200", "204", "207"])
async def test_only_a_201_is_a_move_through_the_tool(mocker, switch_on, status):
    mcp = _server(mocker, _client(mocker, Dav(move=status)))

    result = await mcp.call_tool(
        "nc_webdav_move_resource",
        {"source_path": "notes.txt", "destination_path": "box/notes.txt"},
    )
    structured = result[1] if isinstance(result, tuple) else result.structured_content

    assert structured["success"] is False


# --- 6. not advertised as a safe repeat --------------------------------------


async def test_move_to_trash_is_not_advertised_as_idempotent(mocker):
    mcp = _server(mocker, _client(mocker, Dav()))

    (tool,) = [t for t in await mcp.list_tools() if t.name == "nc_webdav_move_to_trash"]

    assert tool.annotations is not None
    assert tool.annotations.idempotent_hint is False
    assert "Look at the path" in (tool.description or "")


# --- the shape of the answer: only the parts Nextcloud 34 writes -------------

GOOD = _node_xml("@HREF@", FILE).decode()
END_OF_BLOCK = "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
SHAPES = {
    "description-in-multistatus": GOOD.replace(
        "</d:multistatus>",
        "<d:responsedescription>x</d:responsedescription></d:multistatus>",
    ),
    "sync-token-in-multistatus": GOOD.replace(
        "</d:multistatus>", "<d:sync-token>x</d:sync-token></d:multistatus>"
    ),
    "description-in-response": GOOD.replace(
        "</d:response>",
        "<d:responsedescription>x</d:responsedescription></d:response>",
    ),
    "description-in-block": GOOD.replace(
        "</d:propstat>",
        "<d:responsedescription>x</d:responsedescription></d:propstat>",
    ),
    "error-in-block": GOOD.replace("</d:propstat>", "<d:error/></d:propstat>"),
    "extra-property": GOOD.replace("</d:prop>", "<oc:size>1</oc:size></d:prop>"),
    "second-block-404": GOOD.replace(
        END_OF_BLOCK,
        END_OF_BLOCK
        + "<d:propstat><d:prop><oc:size/></d:prop>"
        + "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>",
    ),
    "attribute-on-resource-type": GOOD.replace(
        "<d:resourcetype>", '<d:resourcetype d:x="1">'
    ),
    "entity-for-the-owner": GOOD.replace(
        '<?xml version="1.0"?>',
        '<?xml version="1.0"?><!DOCTYPE d:multistatus [<!ENTITY o "dot">]>',
    ).replace("<oc:owner-id>dot<", "<oc:owner-id>&o;<"),
    "comment-in-a-value": GOOD.replace(
        "<oc:owner-id>dot<", "<oc:owner-id>d<!-- -->ot<"
    ),
    "cdata-value": GOOD.replace("<oc:owner-id>dot<", "<oc:owner-id><![CDATA[dot]]><"),
}


async def test_a_name_with_an_escaped_bang_is_still_read(mocker):
    # "<!" inside a name arrives escaped as "&lt;!" in the listing's text;
    # only raw markup is refused.
    name = "a <!b.txt"
    after = listing(
        _row("old.txt.d1", "old.txt"),
        _row(quote("a <!b.txt.d2"), "a &lt;!b.txt", filename="a &lt;!b.txt"),
    )
    dav = Dav(first={name: {**FILE, "id": "14"}}, listings=[BEFORE, after])

    result = await _client(mocker, dav).move_to_trash(name)

    assert b"&lt;!" in after
    assert result["recovery"] == "confirmed"
    assert result["entry_ids"] == ["a <!b.txt.d2"]


@pytest.mark.parametrize("raw", SHAPES.values(), ids=SHAPES.keys())
async def test_an_answer_shaped_unlike_nextcloud_refuses_both(mocker, raw):
    assert raw != GOOD
    dav = Dav(first={"notes.txt": {"raw": raw}})
    client = _client(mocker, dav)

    with pytest.raises(MoveRefusedError, match="did not clearly describe"):
        await client.guarded_move("notes.txt", "box/notes.txt")
    with pytest.raises(FileTrashUnavailableError, match="did not clearly describe"):
        await client.move_to_trash("notes.txt")

    assert dav.sent == {"MOVE": [], "DELETE": []}


async def test_the_good_shape_itself_is_accepted(mocker):
    dav = Dav(first={"notes.txt": {"raw": GOOD}})

    await _client(mocker, dav).guarded_move("notes.txt", "box/notes.txt")

    assert len(dav.sent["MOVE"]) == 1


@pytest.mark.parametrize("status", [200, 204, 207, None], ids=str)
async def test_the_move_tool_itself_takes_only_a_201(mocker, switch_on, status):
    # Defence in depth: even if the client handed back another answer without
    # marking it unclear, the tool would not call it a success.
    client = _client(mocker, Dav())
    client.guarded_move = mocker.AsyncMock(return_value={"status_code": status})
    mcp = _server(mocker, client)

    result = await mcp.call_tool(
        "nc_webdav_move_resource",
        {"source_path": "notes.txt", "destination_path": "box/notes.txt"},
    )
    structured = result[1] if isinstance(result, tuple) else result.structured_content

    assert structured["success"] is False


async def test_a_file_that_became_a_folder_between_the_looks_is_refused(mocker):
    # Read-only items carry neither W nor CK, so the permissions alone do not
    # tell a file from a folder: the kind itself must be compared.
    first = {**FILE, "perms": "RGDNV"}
    later = {**first, "kind": "<d:collection/>"}
    dav = Dav(first={"notes.txt": first}, later={"notes.txt": later})
    client = _client(mocker, dav)

    with pytest.raises(MoveRefusedError, match="changed while it was"):
        await client.guarded_move("notes.txt", "box/notes.txt")
    dav.looks.clear()
    with pytest.raises(FileTrashUnavailableError, match="changed while it was"):
        await client.move_to_trash("notes.txt")

    assert dav.sent == {"MOVE": [], "DELETE": []}
