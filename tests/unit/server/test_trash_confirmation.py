"""A delete counts as recoverable only by its own trash entry.

After the DELETE, ``WebDAVClient.move_to_trash`` reads the trash bin again.
Recovery is confirmed only when exactly one new entry has the deleted path as
its original location, as Nextcloud records it (measured on Nextcloud 34:
the path in the deleting account's files without a leading slash, NFC
normalized, also inside a received share mounted under a renamed or nested
folder; relative to the collective for a Collectives page). An entry for
another file, one without a location, two candidates, an unreadable listing
or an unclear answer to the DELETE all report "recovery not confirmed" with no
entry ids, never "nothing was deleted". A trash listing that cannot be read
strictly before the DELETE refuses it.

The listings below are real multistatus answers, parsed by the client's own
``_trash_snapshot``.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, unquote
from xml.sax.saxutils import escape

import httpx2
import pytest
from nextcloud_client.webdav import (
    DavDescriptionError,
    FileTrashUnavailableError,
    WebDAVClient,
)

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.errors import NextcloudMCPServer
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
OK = "<d:status>HTTP/1.1 200 OK</d:status>"
MISSING = "<d:status>HTTP/1.1 404 Not Found</d:status>"

HOME = {"owner": "dot", "type": "", "perms": "RGDNVW", "root": "false"}
SHARED = {"owner": "tim", "type": "shared", "perms": "SRGDNVW", "root": "false"}
COLL = {"owner": "dot", "type": "collective", "perms": "RMGDNVW", "root": "false"}
# Folders carry CK where files carry W (DavUtil::getDavPermissions).
COLL_ROOT = {**COLL, "perms": "RMGDNVCK", "root": "true", "kind": "<d:collection/>"}
DIR = {**HOME, "perms": "RGDNVCK", "kind": "<d:collection/>"}

TREE: dict[str, dict[str, str]] = {
    "A/notes.txt": HOME,
    "B/notes.txt": HOME,
    "share/A/notes.txt": SHARED,
    "Nest/Renamed share/x y.txt": SHARED,
    "sub dir/deep/file ä %.txt": HOME,
    "folder x": DIR,
    "Grüße 100%.txt": HOME,
    ".Collectives/c": COLL_ROOT,
    ".Collectives/c/Sub": {**COLL, "perms": "RMGDNVCK", "kind": "<d:collection/>"},
    ".Collectives/c/Sub/p.md": COLL,
}


def _mount_xml(url: str, node: dict[str, str]) -> bytes:
    return (
        f'<?xml version="1.0"?><d:multistatus {NS}><d:response>'
        f"<d:href>{url}</d:href><d:propstat><d:prop>"
        f"<oc:owner-id>{node['owner']}</oc:owner-id>"
        f"<nc:mount-type>{node['type']}</nc:mount-type>"
        f"<oc:permissions>{node['perms']}</oc:permissions>"
        f"<nc:is-mount-root>{node['root']}</nc:is-mount-root>"
        f"<oc:fileid>{node.get('id', '42')}</oc:fileid>"
        f"<d:getetag>{node.get('etag', '&quot;e1&quot;')}</d:getetag>"
        f"<d:resourcetype>{node.get('kind', '')}</d:resourcetype>"
        f"</d:prop>{OK}</d:propstat></d:response></d:multistatus>"
    ).encode()


def _row(entry_id: str, location: str | None) -> str:
    """One trash entry's response; without a location, it sits in a 404 block.

    An entry of a folder of TREE (its id starts with "folder ") is listed as
    Nextcloud lists a folder: its size alone in an empty 404 block.
    """
    return trash_entry_xml(
        entry_id,
        None if location is None else escape(location),
        folder=entry_id.startswith("folder "),
    )


def listing(
    entries: dict[str, str | None], *, selves: int = 1, extra: str = ""
) -> bytes:
    """A trash listing as Nextcloud 34 sends it: the bin itself, then entries."""
    rows = "".join(_row(entry_id, loc) for entry_id, loc in entries.items())
    return trash_xml(rows + extra, bin_row=trash_bin_xml() * selves)


BEFORE = {"old.txt.d1": "old.txt"}


def _client(
    mocker,
    listings: list[Any],
    delete: Any = 204,
    later: dict[str, dict[str, str] | None] | None = None,
) -> Any:
    """A real WebDAVClient; PROPFINDs answered from TREE, trash from ``listings``.

    Each listing is bytes (a 207 body), an int (that status, empty body) or an
    exception to raise. ``delete`` is the DELETE status or an exception.
    ``later`` replaces a path's node from its second look on (None: gone).
    """
    client: Any = WebDAVClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "dot")
    client._ensure_principal_id = mocker.AsyncMock()
    queue = list(listings)
    looks: dict[str, int] = {}

    async def request(method, url, **kwargs):
        req = httpx2.Request(method, "http://nc" + url)
        depth = (kwargs.get("headers") or {}).get("Depth")
        if method == "PROPFIND" and url == TRASH and depth == "0":
            return httpx2.Response(207, request=req, headers=xml_headers())
        if method == "PROPFIND" and url == TRASH:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            if isinstance(item, int):
                return httpx2.Response(item, request=req)
            return httpx2.Response(
                207, content=item, request=req, headers=xml_headers()
            )
        if method == "PROPFIND":
            path = unquote(url[len(FILES) :]).rstrip("/")
            looks[path] = looks.get(path, 0) + 1
            node = TREE.get(path)
            if later and path in later and looks[path] > 1:
                node = later[path]
            if node is None:
                raise httpx2.HTTPStatusError(
                    "404",
                    request=req,
                    response=httpx2.Response(404, request=req, headers=date_header()),
                )
            return httpx2.Response(
                207, content=_mount_xml(url, node), request=req, headers=xml_headers()
            )
        if method == "DELETE":
            if isinstance(delete, Exception):
                raise delete
            return httpx2.Response(delete, request=req, headers=date_header())
        raise AssertionError(f"unexpected {method} {url}")

    client._make_request = mocker.AsyncMock(side_effect=request)
    return client


def _deletes(client) -> list:
    return [c for c in client._make_request.await_args_list if c.args[0] == "DELETE"]


def _status_error(status: int, method: str = "PROPFIND") -> httpx2.HTTPStatusError:
    req = httpx2.Request(method, "http://nc" + TRASH)
    return httpx2.HTTPStatusError(
        str(status), request=req, response=httpx2.Response(status, request=req)
    )


# --- which entry confirms it --------------------------------------------------

PLACES = pytest.mark.parametrize(
    "path", ["A/notes.txt", "share/A/notes.txt"], ids=["home", "shared"]
)


@PLACES
async def test_its_own_entry_confirms(mocker, path):
    after = {**BEFORE, "notes.txt.d2": path}
    client = _client(mocker, [listing(BEFORE), listing(after)])

    result = await client.move_to_trash(path)

    assert result["recovery"] == "confirmed"
    assert result["entry_ids"] == ["notes.txt.d2"]


@PLACES
@pytest.mark.parametrize(
    ("new", "recovery"),
    [
        ({"notes.txt.d2": "B/notes.txt"}, "none"),
        ({"notes.txt.d2": "elsewhere/notes.txt"}, "none"),
        ({"notes.txt.d2": None}, "unreadable"),
        ({"notes.txt.d2": "@P", "notes.txt.d3": "@P"}, "ambiguous"),
    ],
    ids=[
        "only-a-foreign-entry",
        "same-name-in-another-folder",
        "location-missing",
        "two-matches",
    ],
)
async def test_other_entries_do_not_confirm(mocker, path, new, recovery):
    new = {k: (path if v == "@P" else v) for k, v in new.items()}
    client = _client(mocker, [listing(BEFORE), listing({**BEFORE, **new})])

    result = await client.move_to_trash(path)

    assert result["recovery"] == recovery
    assert result["entry_ids"] == []
    assert len(_deletes(client)) == 1


@PLACES
async def test_own_plus_foreign_entry_returns_only_its_own(mocker, path):
    after = {**BEFORE, "notes.txt.d2": "B/notes.txt", "notes.txt.d3": path}
    client = _client(mocker, [listing(BEFORE), listing(after)])

    result = await client.move_to_trash(path)

    assert result["entry_ids"] == ["notes.txt.d3"]


async def test_an_old_entry_for_the_same_path_does_not_confirm(mocker):
    before = {**BEFORE, "notes.txt.d1": "A/notes.txt"}
    client = _client(mocker, [listing(before), listing(before)])

    result = await client.move_to_trash("A/notes.txt")

    assert result["recovery"] == "none"
    assert result["entry_ids"] == []


@pytest.mark.parametrize(
    ("path", "location"),
    [
        ("sub dir/deep/file ä %.txt", "sub dir/deep/file ä %.txt"),
        ("folder x/", "folder x"),
        ("/A/notes.txt", "A/notes.txt"),
        ("Gru\u0308ße 100%.txt", "Grüße 100%.txt"),
        ("Nest/Renamed share/x y.txt", "Nest/Renamed share/x y.txt"),
        (".Collectives/c/Sub/p.md", "Sub/p.md"),
    ],
    ids=[
        "spaces-umlaut-percent",
        "folder-trailing-slash",
        "leading-slash",
        "nfd-spelling",
        "renamed-nested-share",
        "collective-page",
    ],
)
async def test_measured_locations_confirm(mocker, path, location):
    # Every location is what Nextcloud 34 recorded for such a delete.
    if path.startswith("Gru"):
        TREE[path] = HOME
    try:
        entry = location.rsplit("/", 1)[-1] + ".d2"
        after = {**BEFORE, entry: location}
        client = _client(mocker, [listing(BEFORE), listing(after)])
        result = await client.move_to_trash(path)
    finally:
        TREE.pop("Gru\u0308ße 100%.txt", None)

    assert result["recovery"] == "confirmed", result
    assert result["entry_ids"] == [entry]


async def test_a_page_is_not_confirmed_by_its_full_files_path(mocker):
    path = ".Collectives/c/Sub/p.md"
    after = {**BEFORE, "p.md.d2": path}
    client = _client(mocker, [listing(BEFORE), listing(after)])

    result = await client.move_to_trash(path)

    assert result["recovery"] == "none"


async def test_a_page_whose_collective_cannot_be_found_is_refused(mocker):
    TREE["loose/p.md"] = COLL
    try:
        client = _client(mocker, [listing(BEFORE), listing(BEFORE)])
        with pytest.raises(FileTrashUnavailableError, match="collective around"):
            await client.move_to_trash("loose/p.md")
    finally:
        del TREE["loose/p.md"]

    assert _deletes(client) == []


# --- the listings -------------------------------------------------------------

UNCLEAR_LISTINGS = [
    ("bin-itself-missing", listing(BEFORE, selves=0)),
    ("bin-itself-twice", listing(BEFORE, selves=2)),
    ("entry-twice", listing(BEFORE, extra=_row("old.txt.d1", "old.txt"))),
    (
        "entry-outside-the-bin",
        listing(
            BEFORE,
            extra=(
                f"<d:response><d:href>{TRASH}/a/b.d1</d:href><d:propstat>"
                f"<d:prop><nc:trashbin-filename>b</nc:trashbin-filename></d:prop>"
                f"{OK}</d:propstat></d:response>"
            ),
        ),
    ),
    (
        "location-in-two-blocks",
        listing(BEFORE).replace(
            b"</d:propstat></d:response></d:multistatus>",
            b"</d:propstat><d:propstat><d:prop><nc:trashbin-original-location/>"
            b"</d:prop><d:status>HTTP/1.1 403 Forbidden</d:status></d:propstat>"
            b"</d:response></d:multistatus>",
        ),
    ),
    (
        "bin-itself-without-a-block",
        listing(
            BEFORE,
            selves=0,
            extra=f"<d:response><d:href>{TRASH}/</d:href></d:response>",
        ),
    ),
    (
        "entry-on-another-server",
        listing(BEFORE).replace(
            f"<d:href>{TRASH}/old.txt.d1".encode(),
            f"<d:href>http://other.example{TRASH}/old.txt.d1".encode(),
        ),
    ),
    (
        "element-inside-an-entry-href",
        listing(BEFORE).replace(b"old.txt.d1</d:href>", b"old.txt.d1<d:x/></d:href>"),
    ),
    ("not-xml", b"<d:multistatus"),
    ("empty-body", b""),
]


def test_the_entry_twice_fixture_really_repeats_an_entry():
    body = dict(UNCLEAR_LISTINGS)["entry-twice"]
    assert body.count(quote("old.txt.d1").encode()) == 2


@pytest.mark.parametrize(
    ("label", "body"), UNCLEAR_LISTINGS, ids=[u[0] for u in UNCLEAR_LISTINGS]
)
async def test_an_unclear_listing_before_refuses_the_delete(mocker, label, body):
    client = _client(mocker, [body])

    with pytest.raises(FileTrashUnavailableError, match="before the delete"):
        await client.move_to_trash("A/notes.txt")

    assert _deletes(client) == []


@pytest.mark.parametrize(
    "first", [200, _status_error(500)], ids=["listing-not-207", "listing-error"]
)
async def test_an_unreadable_bin_before_refuses_the_delete(mocker, first):
    client = _client(mocker, [first])

    with pytest.raises(FileTrashUnavailableError):
        await client.move_to_trash("A/notes.txt")

    assert _deletes(client) == []


AFTER_FAILURES = [
    *UNCLEAR_LISTINGS,
    ("listing-not-207", 200),
    ("listing-500", _status_error(500)),
    ("listing-no-answer", httpx2.RemoteProtocolError("closed")),
    ("listing-timeout", httpx2.ReadTimeout("slow")),
]


@pytest.mark.parametrize(
    ("label", "second"), AFTER_FAILURES, ids=[a[0] for a in AFTER_FAILURES]
)
async def test_a_failed_check_after_the_delete_says_deleted(mocker, label, second):
    client = _client(mocker, [listing(BEFORE), second])

    result = await client.move_to_trash("A/notes.txt")

    assert len(_deletes(client)) == 1
    assert result["recovery"] == "unreadable"
    assert result["status_code"] == 204
    assert result["entry_ids"] == []


# --- the delete's own answer --------------------------------------------------


@pytest.mark.parametrize(
    ("delete", "status"),
    [
        (207, 207),
        (202, 202),
        (_status_error(500, "DELETE"), 500),
        (_status_error(423, "DELETE"), 423),
        (httpx2.ReadTimeout("slow"), None),
    ],
    ids=["207-multi-status", "202-accepted", "500", "423-locked", "no-answer"],
)
async def test_an_unclear_delete_answer_is_not_confirmed(mocker, delete, status):
    after = {**BEFORE, "notes.txt.d2": "A/notes.txt"}
    client = _client(mocker, [listing(BEFORE), listing(after)], delete=delete)

    result = await client.move_to_trash("A/notes.txt")

    assert result["recovery"] == "unclear_delete"
    assert result["status_code"] == status
    assert result["entry_ids"] == []


async def test_a_404_to_the_delete_itself_is_unclear(mocker):
    # Only a look may say "nothing there"; after sending, a 404 is unclear.
    client = _client(mocker, [listing(BEFORE)], delete=_status_error(404, "DELETE"))

    result = await client.move_to_trash("A/notes.txt")

    assert result["recovery"] == "unclear_delete"
    assert result["status_code"] == 404
    assert result["entry_ids"] == []


async def test_gone_at_the_second_look_means_nothing_was_there(mocker):
    client = _client(mocker, [listing(BEFORE)], later={"A/notes.txt": None})

    result = await client.move_to_trash("A/notes.txt")

    assert result == {"status_code": None, "recovery": "absent", "entry_ids": []}
    assert _deletes(client) == []


# --- the file deleted is the file looked at ---------------------------------


@PLACES
async def test_a_file_is_deleted_once_on_the_etag_of_the_look(mocker, path):
    after = {**BEFORE, "notes.txt.d2": path}
    client = _client(mocker, [listing(BEFORE), listing(after)])

    await client.move_to_trash(path)

    (delete,) = _deletes(client)
    assert delete.kwargs["headers"] == {"If-Match": '"e1"'}
    assert delete.kwargs["send_once"] is True


async def test_a_folder_is_deleted_without_a_condition(mocker):
    after = {**BEFORE, "folder x.d2": "folder x"}
    client = _client(mocker, [listing(BEFORE), listing(after)])

    await client.move_to_trash("folder x")

    (delete,) = _deletes(client)
    # Nextcloud 34 answers 412 to any If-Match on a folder.
    assert delete.kwargs["headers"] == {}


@PLACES
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("id", "43"),
        ("etag", "&quot;e2&quot;"),
        ("owner", "anna"),
        ("type", "external"),
        ("perms", "RGNVW"),
        ("root", "true"),
    ],
)
async def test_a_change_between_the_looks_refuses_the_delete(mocker, path, key, value):
    later = {path: {**TREE[path], key: value}}
    client = _client(mocker, [listing(BEFORE)], later=later)

    with pytest.raises(FileTrashUnavailableError, match="changed while"):
        await client.move_to_trash(path)

    assert _deletes(client) == []


async def test_a_folder_whose_contents_changed_is_refused(mocker):
    """A file added to the folder during the checks must not go with it."""
    later = {"folder x": {**DIR, "etag": "&quot;e2&quot;"}}
    client = _client(mocker, [listing(BEFORE)], later=later)

    with pytest.raises(FileTrashUnavailableError, match="changed while it was"):
        await client.move_to_trash("folder x")

    assert _deletes(client) == []


async def test_an_unchanged_folder_is_deleted(mocker):
    after = {**BEFORE, "folder x.d2": "folder x"}
    client = _client(mocker, [listing(BEFORE), listing(after)])

    result = await client.move_to_trash("folder x")

    assert result["recovery"] == "confirmed"


@PLACES
async def test_a_412_means_it_was_replaced_and_nothing_was_deleted(mocker, path):
    client = _client(mocker, [listing(BEFORE)], delete=_status_error(412, "DELETE"))

    with pytest.raises(FileTrashUnavailableError, match="changed after it was"):
        await client.move_to_trash(path)

    assert len(_deletes(client)) == 1


@PLACES
@pytest.mark.parametrize(
    "failure",
    [_status_error(500), httpx2.ReadTimeout("slow"), DavDescriptionError("unclear")],
    ids=["500", "timeout", "unclear-description"],
)
async def test_a_failed_second_look_refuses_the_delete(mocker, path, failure):
    client = _client(mocker, [listing(BEFORE)])
    first = client._mount_look
    looks: list[str] = []

    async def look(target: str):
        looks.append(target)
        if looks.count(path) == 2:  # the look right before the DELETE
            raise failure
        return await first(target)

    client._mount_look = mocker.AsyncMock(side_effect=look)

    with pytest.raises(FileTrashUnavailableError, match="could not be read clearly"):
        await client.move_to_trash(path)

    assert _deletes(client) == []


# --- whitespace is part of a name ---------------------------------------------

SPACES = [" A/notes.txt", "A/notes.txt ", "\u00a0A/notes.txt", "A/ notes.txt"]


@pytest.mark.parametrize("location", SPACES, ids=["lead", "trail", "nbsp", "inner"])
async def test_a_location_with_other_spaces_does_not_confirm(mocker, location):
    # Nextcloud names the entry after the last part of its location.
    after = {**BEFORE, location.rsplit("/", 1)[-1] + ".d2": location}
    client = _client(mocker, [listing(BEFORE), listing(after)])

    result = await client.move_to_trash("A/notes.txt")

    assert result["recovery"] == "none"
    assert result["entry_ids"] == []


@pytest.mark.parametrize("path", SPACES, ids=["lead", "trail", "nbsp", "inner"])
async def test_a_spaced_path_is_not_confirmed_by_the_plain_one(mocker, path):
    TREE[path] = HOME
    try:
        after = {**BEFORE, "notes.txt.d2": "A/notes.txt"}
        client = _client(mocker, [listing(BEFORE), listing(after)])
        result = await client.move_to_trash(path)
    finally:
        del TREE[path]

    assert result["recovery"] == "none"


@pytest.mark.parametrize("path", SPACES, ids=["lead", "trail", "nbsp", "inner"])
async def test_both_spellings_together_each_confirm_only_their_own(mocker, path):
    TREE[path] = HOME
    try:
        # The second delete waits for the next server second (3), so it
        # checks everything again and its entry is dated 3.
        spaced_id = path.strip("/").rsplit("/", 1)[-1] + ".d3"
        after = {**BEFORE, "notes.txt.d2": "A/notes.txt", spaced_id: path.strip("/")}
        plain = _client(mocker, [listing(BEFORE), listing(after)])
        spaced = _client(mocker, [listing(BEFORE), listing(BEFORE), listing(after)])
        for_plain = await plain.move_to_trash("A/notes.txt")
        for_spaced = await spaced.move_to_trash(path)
    finally:
        del TREE[path]

    assert for_plain["entry_ids"] == ["notes.txt.d2"]
    assert for_spaced["entry_ids"] == [spaced_id]


async def test_an_empty_path_is_refused(mocker):
    client = _client(mocker, [])

    with pytest.raises(FileTrashUnavailableError, match="whole home folder"):
        await client.move_to_trash("/./")

    assert _deletes(client) == []


# --- what the tool says -------------------------------------------------------


@pytest.fixture
def switch_on():
    for key in ("MCP_DISABLE_DESTRUCTIVE_TOOLS", "MCP_ALLOW_FILE_TRASH"):
        set_override(key, True)
    _reload_config()
    yield
    for key in ("MCP_DISABLE_DESTRUCTIVE_TOOLS", "MCP_ALLOW_FILE_TRASH"):
        set_override(key, _DEFAULTS[key.lower()])
    _reload_config()


async def _tool(mocker, client, path: str) -> dict[str, Any]:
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
    result = await mcp.call_tool("nc_webdav_move_to_trash", {"path": path})
    return result[1] if isinstance(result, tuple) else result.structured_content


@PLACES
async def test_tool_success_only_with_its_own_entry(mocker, switch_on, path):
    after = {**BEFORE, "notes.txt.d2": "B/notes.txt", "notes.txt.d3": path}
    answer = await _tool(
        mocker, _client(mocker, [listing(BEFORE), listing(after)]), path
    )

    assert answer["success"] is True
    assert answer["recovery"] == "confirmed"
    assert answer["entry_ids"] == ["notes.txt.d3"]


@PLACES
async def test_tool_foreign_entry_only_is_not_a_success(mocker, switch_on, path):
    after = {**BEFORE, "notes.txt.d2": "B/notes.txt"}
    answer = await _tool(
        mocker, _client(mocker, [listing(BEFORE), listing(after)]), path
    )

    assert answer["success"] is False
    assert answer["entry_ids"] == []
    assert "no new entry shows in your trash bin" in answer["message"]
    assert "Tell the user" in answer["message"]


@PLACES
async def test_tool_two_matches_is_not_a_success(mocker, switch_on, path):
    after = {**BEFORE, "notes.txt.d2": path, "notes.txt.d3": path}
    answer = await _tool(
        mocker, _client(mocker, [listing(BEFORE), listing(after)]), path
    )

    assert answer["success"] is False
    assert answer["recovery"] == "ambiguous"
    assert answer["entry_ids"] == []
    assert "more than one new entry" in answer["message"]


async def test_tool_failed_check_after_the_delete_says_it_was_deleted(
    mocker, switch_on
):
    client = _client(mocker, [listing(BEFORE), _status_error(500)])

    answer = await _tool(mocker, client, "A/notes.txt")

    assert answer["success"] is False
    assert answer["entry_ids"] == []
    assert answer["message"].startswith("It was deleted from your files")
    assert "nothing was deleted" not in answer["message"].lower()
    assert "Tell the user" in answer["message"]


async def test_tool_unclear_delete_answer(mocker, switch_on):
    client = _client(
        mocker,
        [listing(BEFORE), listing({**BEFORE, "notes.txt.d2": "A/notes.txt"})],
        delete=207,
    )

    answer = await _tool(mocker, client, "A/notes.txt")

    assert answer["success"] is False
    assert answer["entry_ids"] == []
    assert answer["message"].startswith("Nextcloud answered 207 to the delete")
    assert "Tell the user" in answer["message"]


async def test_tool_passes_on_entry_ids_only_when_confirmed(mocker, switch_on):
    client = mocker.MagicMock()
    client.move_to_trash = mocker.AsyncMock(
        return_value={
            "status_code": 204,
            "where": "own",
            "owner": "dot",
            "recovery": "none",
            "detail": "",
            "entry_ids": ["unrelated.d2"],
        }
    )

    answer = await _tool(mocker, client, "A/notes.txt")

    assert answer["success"] is False
    assert answer["entry_ids"] == []
