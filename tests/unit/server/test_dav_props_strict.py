"""The move and trash guards act only on a clear description of a path.

``WebDAVClient._mount_props`` reads owner, mount type, permissions and the
mount-root flag. A property the server leaves out, or lists in its 404 block,
must not count as an empty value: an empty mount type means "this account's
own files", and two empty owners would compare equal. So the answer must be
exactly one response, about exactly the requested path, with all four
properties in one 200 block. Anything else refuses before a MOVE or a DELETE is
sent. A side described as the account's own files must name the account as
owner, and the trash tool never states the owner's copy of a shared file as
certain.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

import httpx2
import pytest
from nextcloud_client.webdav import (
    DavDescriptionError,
    FileTrashUnavailableError,
    MoveRefusedError,
    WebDAVClient,
    _strict_dav_answer,
)

from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
from tests.unit._nc34_answers import (  # noqa: F401
    date_header,
    server_clock,
    trash_listing,
    xml_headers,
)

pytestmark = pytest.mark.unit

OC = "http://owncloud.org/ns"
NC = "http://nextcloud.org/ns"
PROPS = (
    ("owner-id", "oc"),
    ("mount-type", "nc"),
    ("permissions", "oc"),
    ("is-mount-root", "nc"),
    ("fileid", "oc"),
    ("getetag", "d"),
    ("resourcetype", "d"),
)
NAMES = [name for name, _ in PROPS]
BASE = "/remote.php/dav/files/dot/"

# Nextcloud 34's answer for a file in the account's own files, as sent (only
# the user name changed to dot): mount-type is present and empty.
REAL_HOME_FILE = (
    b'<?xml version="1.0"?>\n<d:multistatus xmlns:d="DAV:" xmlns:s="http://sabredav.org/ns" '
    b'xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns">'
    b"<d:response><d:href>/remote.php/dav/files/dot/own%20file.txt</d:href>"
    b"<d:propstat><d:prop><oc:owner-id>dot</oc:owner-id><nc:mount-type></nc:mount-type>"
    b"<oc:permissions>RGDNVW</oc:permissions><nc:is-mount-root>false</nc:is-mount-root>"
    b"<oc:fileid>3106</oc:fileid><d:getetag>&quot;2e86db2551c612b00099221868e6560e"
    b"&quot;</d:getetag><d:resourcetype/></d:prop><d:status>HTTP/1.1 200 OK</d:status>"
    b"</d:propstat></d:response></d:multistatus>"
)
# The same for a folder shared with the account (user names changed).
REAL_SHARE_ROOT = (
    b'<?xml version="1.0"?>\n<d:multistatus xmlns:d="DAV:" xmlns:s="http://sabredav.org/ns" '
    b'xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns">'
    b"<d:response><d:href>/remote.php/dav/files/dot/S/</d:href><d:propstat><d:prop>"
    b"<oc:owner-id>tim</oc:owner-id><nc:mount-type>shared</nc:mount-type>"
    b"<oc:permissions>SRGDNVCK</oc:permissions><nc:is-mount-root>true</nc:is-mount-root>"
    b"<oc:fileid>3050</oc:fileid><d:getetag>&quot;6b32378bbbe81&quot;</d:getetag>"
    b"<d:resourcetype><d:collection/></d:resourcetype></d:prop>"
    b"<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>"
)


def _xml(
    href: str,
    values: dict[str, str],
    *,
    absent: str | None = None,
    in_404: str | None = None,
    responses: int = 1,
    ok_blocks: int = 1,
    twice: str | None = None,
    second_href: bool = False,
    second_status: str | None = None,
    second_prop: str | None = None,
    also_in: str | None = None,
    status_line: str = "HTTP/1.1 200 OK",
    response_part: str | None = None,
    block_part: str | None = None,
    root_part: str | None = None,
    root_tag: str = "multistatus",
    structured: str | None = None,
) -> bytes:
    """A multistatus answer, with one defect switched on by keyword."""

    def element(name: str, prefix: str, text: str = "") -> str:
        return f"<{prefix}:{name}>{text}</{prefix}:{name}>"

    ok = "".join(
        element(
            name,
            prefix,
            f"<{prefix}:x>{values[name]}</{prefix}:x>"
            if name == structured
            else values[name],
        )
        for name, prefix in PROPS
        if name not in (absent, in_404)
    )
    if twice:
        prefix = dict(PROPS)[twice]
        ok += element(twice, prefix, values[twice])
    extra_prop = f"<d:prop>{second_prop}</d:prop>" if second_prop else ""
    extra_status = f"<d:status>{second_status}</d:status>" if second_status else ""
    blocks = (
        f"<d:propstat><d:prop>{ok}</d:prop>{extra_prop}"
        f"<d:status>{status_line}</d:status>{extra_status}{block_part or ''}"
        "</d:propstat>"
    ) * ok_blocks
    if in_404:
        prefix = dict(PROPS)[in_404]
        blocks += (
            f"<d:propstat><d:prop><{prefix}:{in_404}/></d:prop>"
            "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>"
        )
    if also_in:
        prefix = dict(PROPS)[also_in]
        blocks += (
            f"<d:propstat><d:prop><{prefix}:{also_in}/></d:prop>"
            "<d:status>HTTP/1.1 403 Forbidden</d:status></d:propstat>"
        )
    hrefs = f"<d:href>{href}</d:href>"
    if second_href:
        hrefs += f"<d:href>{BASE}elsewhere.txt</d:href>"
    one = f"<d:response>{hrefs}{blocks}{response_part or ''}</d:response>"
    return (
        f'<?xml version="1.0"?><d:{root_tag} xmlns:d="DAV:" xmlns:oc="{OC}" '
        f'xmlns:nc="{NC}">{one * responses}{root_part or ""}</d:{root_tag}>'
    ).encode()


def _response(url: str, content: bytes, status: int = 207) -> httpx2.Response:
    return httpx2.Response(
        status,
        content=content,
        request=httpx2.Request("PROPFIND", "http://nc" + url),
        headers=xml_headers(),
    )


def _values(
    owner: str,
    mount_type: str,
    permissions: str,
    root: bool,
    *,
    folder: bool = False,
    fileid: str = "7",
) -> dict:
    return {
        "owner-id": owner,
        "mount-type": mount_type,
        "permissions": permissions,
        "is-mount-root": "true" if root else "false",
        "fileid": fileid,
        "getetag": "&quot;e1&quot;",
        "resourcetype": "<d:collection/>" if folder else "",
    }


OWN = _values("dot", "", "RGDNVW", False, fileid="10")
OWN_DIR = _values("dot", "", "RGDNVCK", False, folder=True, fileid="11")
TIM = _values("tim", "shared", "SRGDNVW", False, fileid="20")
TIM_ROOT = _values("tim", "shared", "SRGDNVCK", True, folder=True, fileid="21")
TIM2_ROOT = _values("tim", "shared", "SRGDNVCK", True, folder=True, fileid="22")

# What the made-up server holds, by decoded path under the user's DAV root.
TREE: dict[str, dict[str, str]] = {
    "": _values("dot", "", "GDNVCK", False, folder=True, fileid="1"),
    "own.txt": OWN,
    "own": OWN_DIR,
    "tim": TIM_ROOT,
    "tim/a.txt": TIM,
    "tim2": TIM2_ROOT,
}

DEFECTS: list[tuple[str, dict[str, Any]]] = [
    *[(f"{name}-absent", {"absent": name}) for name in NAMES],
    *[(f"{name}-in-404", {"in_404": name}) for name in NAMES],
    ("two-responses", {"responses": 2}),
    ("two-200-blocks", {"ok_blocks": 2}),
    ("owner-twice", {"twice": "owner-id"}),
    ("other-href", {"href": BASE + "elsewhere.txt"}),
    # Round 71: the first href, status or prop must not win over a second one.
    ("second-href", {"second_href": True}),
    ("200-then-403-in-one-block", {"second_status": "HTTP/1.1 403 Forbidden"}),
    (
        "second-prop-other-owner",
        {"second_prop": "<oc:owner-id>mallory</oc:owner-id>"},
    ),
    ("owner-also-in-a-403-block", {"also_in": "owner-id"}),
    ("unreadable-status", {"status_line": "HTTP/1.1 2000 OK"}),
    ("status-without-code", {"status_line": "OK"}),
    (
        "response-level-status",
        {"response_part": "<d:status>HTTP/1.1 200 OK</d:status>"},
    ),
    ("unexpected-response-part", {"response_part": "<d:location/>"}),
    ("unexpected-multistatus-part", {"root_part": "<d:propstat/>"}),
    ("not-a-multistatus", {"root_tag": "prop"}),
    ("unexpected-block-part", {"block_part": f"<d:href>{BASE}elsewhere.txt</d:href>"}),
    ("structured-owner", {"structured": "owner-id"}),
    ("structured-mount-type", {"structured": "mount-type"}),
    ("not-207", {"http_status": 200}),
    # Round 73: scalar href and status, this server only, a block required.
    ("element-inside-href", {"href": BASE + "x.txt<d:x/>"}),
    ("element-inside-status", {"status_line": "HTTP/1.1 200 OK<d:x/>"}),
    ("href-on-another-server", {"href": "http://other.example" + BASE + "x.txt"}),
    ("href-other-port", {"href": "http://nc:8443" + BASE + "x.txt"}),
    ("href-other-scheme", {"href": "https://nc" + BASE + "x.txt"}),
    ("href-not-absolute", {"href": BASE.lstrip("/") + "x.txt"}),
    ("href-with-query", {"href": BASE + "x.txt?a=1"}),
    ("no-block-at-all", {"ok_blocks": 0}),
    ("status-with-a-leading-space", {"status_line": " HTTP/1.1 200 OK"}),
    ("unclear-resource-type", {"structured": "resourcetype"}),
]


def _http_error(status: int, method: str, url: str = BASE) -> httpx2.HTTPStatusError:
    request = httpx2.Request(method, "http://nc" + url)
    return httpx2.HTTPStatusError(
        str(status), request=request, response=httpx2.Response(status, request=request)
    )


def _not_found(url: str) -> httpx2.HTTPStatusError:
    return _http_error(404, "PROPFIND", url)


def _client(mocker, *, broken: str | None = None, defect: dict | None = None):
    """A real WebDAVClient whose PROPFINDs are answered from TREE."""
    client: Any = WebDAVClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "dot")
    client._ensure_principal_id = mocker.AsyncMock()
    before = {"old.d1": "old"}
    client._trash_snapshot = mocker.AsyncMock(
        side_effect=[
            trash_listing(before),
            trash_listing({**before, "a.txt.d2": "tim/a.txt"}),
        ]
    )

    async def request(method, url, **kwargs):
        if method == "PROPFIND" and "/trashbin/" in url:
            return httpx2.Response(
                207, request=httpx2.Request(method, "http://nc" + url)
            )
        if method == "PROPFIND":
            path = unquote(url[len(BASE) :]).rstrip("/")
            if path not in TREE:
                raise _not_found(url)
            options = dict(defect or {}) if path == broken else {}
            href = options.pop("href", url)
            status = options.pop("http_status", 207)
            return _response(url, _xml(href, TREE[path], **options), status)
        status = 201 if method == "MOVE" else 204
        return httpx2.Response(
            status,
            request=httpx2.Request(method, "http://nc" + url),
            headers=date_header(),
        )

    client._make_request = mocker.AsyncMock(side_effect=request)
    return client


def _sent(client, method: str) -> list:
    return [c for c in client._make_request.await_args_list if c.args[0] == method]


# --- the reader ---------------------------------------------------------------


def test_real_home_file_answer_reads_as_own_files():
    url = BASE + "own%20file.txt"

    found = WebDAVClient._parse_mount_props(_response(url, REAL_HOME_FILE))

    assert found == {
        "owner": "dot",
        "mount_type": "",
        "permissions": "RGDNVW",
        "mount_root": False,
        "fileid": "3106",
        "etag": '"2e86db2551c612b00099221868e6560e"',
        "folder": False,
    }


def test_real_share_root_answer_reads_as_a_shared_folder():
    found = WebDAVClient._parse_mount_props(_response(BASE + "S", REAL_SHARE_ROOT))

    assert found["owner"] == "tim"
    assert found["mount_type"] == "shared"
    assert found["mount_root"] is True
    assert found["folder"] is True


@pytest.mark.parametrize(
    ("url", "href"),
    [
        (BASE + "from%20a", "/remote.php/dav/files/dot/from%20a/"),
        (
            "/nextcloud" + BASE + "x.txt",
            "/nextcloud/remote.php/dav/files/dot/x.txt",
        ),
    ],
    ids=["folder-trailing-slash", "installed-in-a-subpath"],
)
def test_href_spellings_of_the_same_path_are_accepted(url, href):
    found = WebDAVClient._parse_mount_props(_response(url, _xml(href, TIM)))

    assert found["owner"] == "tim"


@pytest.mark.parametrize(("label", "defect"), DEFECTS, ids=[d[0] for d in DEFECTS])
def test_unclear_answers_are_refused(label, defect):
    url = BASE + "x.txt"
    options = dict(defect)
    href = options.pop("href", url)
    status = options.pop("http_status", 207)
    response = _response(url, _xml(href, TIM, **options), status)

    with pytest.raises(DavDescriptionError):
        WebDAVClient._parse_mount_props(response)


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({**TIM, "owner-id": ""}, "no user id"),
        ({**TIM, "permissions": ""}, "does not write"),
        ({**TIM, "is-mount-root": "yes"}, "mount-root flag"),
        ({**TIM, "is-mount-root": "True"}, "mount-root flag"),
        ({**TIM, "fileid": ""}, "no number"),
        ({**TIM, "getetag": ""}, "plain quoted value"),
        ({**TIM, "resourcetype": "<d:collection/><d:x/>"}, "resource type"),
        ({**TIM, "resourcetype": "<oc:x/>"}, "resource type"),
        ({**TIM, "resourcetype": "file"}, "resource type"),
    ],
    ids=[
        "empty-owner",
        "empty-permissions",
        "unclear-root-flag",
        "capitalised-root-flag",
        "empty-file-id",
        "empty-etag",
        "collection-and-more",
        "foreign-resource-type",
        "text-resource-type",
    ],
)
def test_empty_or_unclear_values_are_refused(values, reason):
    url = BASE + "x.txt"

    with pytest.raises(DavDescriptionError, match=reason):
        WebDAVClient._parse_mount_props(_response(url, _xml(url, values)))


@pytest.mark.parametrize(
    ("href", "reason"),
    [
        ("remote.php/dav/files/dot/x.txt", "not absolute"),
        ("x.txt", "not absolute"),
        ("http://other.example/remote.php/dav/files/dot/x.txt", "full URL"),
        ("//other.example/remote.php/dav/files/dot/x.txt", "full URL"),
        # Sabre writes a path, never a URL, also for this server.
        ("http://nc/remote.php/dav/files/dot/x.txt", "full URL"),
    ],
    ids=[
        "relative",
        "bare-name",
        "other-host",
        "scheme-relative-other-host",
        "own-host-as-url",
    ],
)
def test_the_reader_itself_refuses_paths_not_on_this_server(href, reason):
    xml = _xml(href, TIM)
    import xml.etree.ElementTree as ET

    answer = ET.fromstring(xml).find("{DAV:}response")
    assert answer is not None

    with pytest.raises(DavDescriptionError, match=reason):
        _strict_dav_answer(answer)


@pytest.mark.parametrize("count", [0, 2])
def test_anything_but_one_response_is_refused(count):
    url = BASE + "x.txt"

    with pytest.raises(DavDescriptionError, match=f"{count} answers"):
        WebDAVClient._parse_mount_props(_response(url, _xml(url, TIM, responses=count)))


def test_an_answer_without_its_request_is_refused():
    response = httpx2.Response(207, content=_xml(BASE + "x.txt", TIM))

    with pytest.raises(DavDescriptionError, match="request"):
        WebDAVClient._parse_mount_props(response)


def test_unclear_description_is_a_value_error():
    assert issubclass(DavDescriptionError, ValueError)


# --- the move -----------------------------------------------------------------


async def test_the_clear_tree_allows_the_move(mocker):
    client = _client(mocker)

    await client.guarded_move("tim/a.txt", "tim2/a.txt")

    (move,) = _sent(client, "MOVE")
    assert move.kwargs["headers"]["If-Match"] == '"e1"'
    assert move.kwargs["send_once"] is True


@pytest.mark.parametrize("side", ["tim/a.txt", "tim2"], ids=["source", "dest-folder"])
@pytest.mark.parametrize(("label", "defect"), DEFECTS, ids=[d[0] for d in DEFECTS])
async def test_unclear_side_refuses_the_move(mocker, side, label, defect):
    client = _client(mocker, broken=side, defect=defect)

    with pytest.raises(MoveRefusedError, match="did not clearly describe"):
        await client.guarded_move("tim/a.txt", "tim2/a.txt")

    assert _sent(client, "MOVE") == []


@pytest.mark.parametrize(("label", "defect"), DEFECTS, ids=[d[0] for d in DEFECTS])
async def test_unclear_answer_about_the_destination_itself_refuses(
    mocker, label, defect
):
    # The destination should be free (404); an unclear answer must not pass.
    TREE["tim2/a.txt"] = TIM
    try:
        client = _client(mocker, broken="tim2/a.txt", defect=defect)
        with pytest.raises(MoveRefusedError, match="did not clearly describe"):
            await client.guarded_move("tim/a.txt", "tim2/a.txt")
    finally:
        del TREE["tim2/a.txt"]

    assert _sent(client, "MOVE") == []


def _described(mocker, tree: dict[str, dict[str, Any] | None], move: Any = 201) -> Any:
    """A client whose descriptions come straight from ``tree``.

    The MOVE is answered at ``_make_request`` with ``move``: a status, or an
    exception to raise.
    """
    client: Any = WebDAVClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    async def props(path: str):
        return tree.get(path)

    async def request(method, url, **kwargs):
        if isinstance(move, Exception):
            raise move
        response = httpx2.Response(move, request=httpx2.Request(method, "http://nc"))
        if move >= 400:
            raise httpx2.HTTPStatusError(
                str(move), request=response.request, response=response
            )
        return response

    client._mount_props = mocker.AsyncMock(side_effect=props)
    client._make_request = mocker.AsyncMock(side_effect=request)
    return client


def _p(
    owner: str, mount_type: str, root: bool = False, folder: bool = False
) -> dict[str, Any]:
    perms = "SRGDNVCK" if mount_type == "shared" else "RGDNVCK"
    return {
        "owner": owner,
        "mount_type": mount_type,
        "permissions": perms,
        "mount_root": root,
        "fileid": f"{owner}-{mount_type}-{root}-{folder}",
        "etag": '"e1"',
        "folder": folder or root,
    }


@pytest.mark.parametrize(
    ("tree", "source", "destination", "reason"),
    [
        (
            {"s/a.txt": _p("", "shared"), "t": _p("", "shared", True)},
            "s/a.txt",
            "t/a.txt",
            "source 's/a.txt' is described as shared but its owner is not named",
        ),
        (
            {"s/a.txt": _p("tim", "shared"), "t": _p("", "shared", True)},
            "s/a.txt",
            "t/a.txt",
            "folder 't' is described as shared but its owner is not named",
        ),
        (
            {"a.txt": _p("tim", ""), "own": _p("dot", "", folder=True)},
            "a.txt",
            "own/a.txt",
            "described as this account's own files but belongs to tim",
        ),
        (
            {"a.txt": _p("dot", ""), "own": _p("tim", "", folder=True)},
            "a.txt",
            "own/a.txt",
            "destination folder 'own' is described as this account's own files",
        ),
        (
            {"s/a.txt": _p("dot", "shared"), "t": _p("dot", "shared", True)},
            "s/a.txt",
            "t/a.txt",
            "source 's/a.txt' is described as shared but its owner is this account",
        ),
        (
            {"a.txt": _p("dot", ""), "t": _p("dot", "shared", True)},
            "a.txt",
            "t/a.txt",
            "folder 't' is described as shared but its owner is this account",
        ),
    ],
    ids=[
        "both-owners-empty",
        "destination-owner-empty",
        "home-source-foreign-owner",
        "home-destination-foreign-owner",
        "shared-both-sides-owned-by-this-account",
        "shared-destination-owned-by-this-account",
    ],
)
async def test_owner_checks_refuse_the_move(mocker, tree, source, destination, reason):
    client = _described(mocker, tree)

    with pytest.raises(MoveRefusedError, match=reason):
        await client.guarded_move(source, destination)

    assert _sent(client, "MOVE") == []


FOLDER = _p("dot", "", folder=True)
TIM_FOLDER = _p("tim", "shared", folder=True)


@pytest.mark.parametrize(
    ("tree", "source", "destination"),
    [
        ({"own": FOLDER, "box": FOLDER}, "own", "box/own"),
        ({"a/own": FOLDER, "": FOLDER}, "a/own/", "own"),
        ({"tim/f": TIM_FOLDER, "tim/sub": TIM_FOLDER}, "tim/f", "tim/sub/f"),
        ({"own": FOLDER, "tim": {**TIM_FOLDER, "mount_root": True}}, "own", "tim/own"),
    ],
    ids=["own-folder", "to-home-root", "within-a-share", "own-folder-into-a-share"],
)
async def test_folder_moves_are_allowed_without_a_condition(
    mocker, tree, source, destination
):
    client = _described(mocker, tree)

    result = await client.guarded_move(source, destination)

    (move,) = _sent(client, "MOVE")
    # Nextcloud 34 answers 412 to any If-Match on a folder.
    assert "If-Match" not in move.kwargs["headers"]
    assert move.kwargs["headers"]["Overwrite"] == "F"
    assert "unclear" not in result


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (204, 204),
        (207, 207),
        (200, 200),
        (_http_error(500, "MOVE"), 500),
        (_http_error(404, "MOVE"), 404),
        (_http_error(409, "MOVE"), 409),
        (_http_error(423, "MOVE"), 423),
        (httpx2.ReadTimeout("slow"), None),
    ],
    ids=[
        "204-despite-overwrite-f",
        "207-multi-status",
        "200",
        "500",
        "404-after-sending",
        "409-after-sending",
        "423-after-sending",
        "no-answer",
    ],
)
async def test_an_unclear_move_answer_is_not_a_success(mocker, answer, status):
    tree = {"own.txt": _p("dot", ""), "box": FOLDER}
    client = _described(mocker, tree, move=answer)

    result = await client.guarded_move("own.txt", "box/own.txt")

    assert result["unclear"] is True
    assert result["status_code"] == status
    assert "unclear what was moved" in result["message"]
    assert len(_sent(client, "MOVE")) == 1


CHANGES = [
    ("fileid", "other"),
    ("etag", '"e2"'),
    ("owner", "anna"),
    ("mount_type", "external"),
    ("permissions", "RGNVW"),
]


@pytest.mark.parametrize(
    ("side", "key", "value"),
    [("own.txt", k, v) for k, v in CHANGES]
    # A folder's ETag follows its contents: not part of its identity.
    + [("box", k, v) for k, v in CHANGES if k != "etag"],
)
async def test_a_change_between_the_two_looks_refuses_the_move(
    mocker, key, value, side
):
    first = {"own.txt": _p("dot", ""), "box": FOLDER}
    looks: dict[str, int] = {}

    async def props(path: str):
        looks[path] = looks.get(path, 0) + 1
        found = first.get(path)
        if path == side and looks[path] > 1 and found is not None:
            return {**found, key: value}
        return found

    client = _described(mocker, first)
    client._mount_props = mocker.AsyncMock(side_effect=props)

    with pytest.raises(MoveRefusedError):
        await client.guarded_move("own.txt", "box/own.txt")

    assert _sent(client, "MOVE") == []


def _folder_etag_changes(mocker, which: str):
    """'own' and 'box' are folders; ``which`` gets a new ETag at its second look."""
    first = {"own": FOLDER, "box": FOLDER}
    looks: dict[str, int] = {}

    async def props(path: str):
        looks[path] = looks.get(path, 0) + 1
        found = first.get(path)
        if found is not None and path == which and looks[path] > 1:
            return {**found, "etag": '"e2"'}
        return found

    client = _described(mocker, first)
    client._mount_props = mocker.AsyncMock(side_effect=props)
    return client


async def test_a_source_folder_whose_contents_changed_is_refused(mocker):
    # A folder's ETag follows its contents: a file added while it is being
    # checked must not go along unseen.
    client = _folder_etag_changes(mocker, "own")

    with pytest.raises(MoveRefusedError, match="the source 'own' changed"):
        await client.guarded_move("own", "box/own")

    assert _sent(client, "MOVE") == []


async def test_a_destination_folder_whose_contents_changed_still_moves(mocker):
    # Other files may come and go in the folder it moves into.
    client = _folder_etag_changes(mocker, "box")

    await client.guarded_move("own", "box/own")

    assert len(_sent(client, "MOVE")) == 1


async def test_a_destination_taken_between_the_looks_refuses(mocker):
    tree = {"own.txt": _p("dot", ""), "box": FOLDER}
    looks: dict[str, int] = {}

    async def props(path: str):
        looks[path] = looks.get(path, 0) + 1
        if path == "box/own.txt":
            return None if looks[path] == 1 else _p("dot", "")
        return tree.get(path)

    client = _described(mocker, tree)
    client._mount_props = mocker.AsyncMock(side_effect=props)

    with pytest.raises(MoveRefusedError, match="already exists"):
        await client.guarded_move("own.txt", "box/own.txt")

    assert _sent(client, "MOVE") == []


# --- the trash ----------------------------------------------------------------


@pytest.mark.parametrize(("label", "defect"), DEFECTS, ids=[d[0] for d in DEFECTS])
async def test_unclear_description_refuses_the_delete(mocker, label, defect):
    client = _client(mocker, broken="tim/a.txt", defect=defect)

    with pytest.raises(FileTrashUnavailableError, match="did not clearly describe"):
        await client.move_to_trash("tim/a.txt")

    assert _sent(client, "DELETE") == []


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        (_values("tim", "", "RGDNVW", False), "own file but belongs to tim"),
        (_values("dot", "shared", "SRGDNVW", False), "owner is this account"),
    ],
    ids=["home-file-foreign-owner", "shared-file-own-owner"],
)
async def test_owner_checks_refuse_the_delete(mocker, values, reason):
    TREE["odd.txt"] = values
    try:
        client = _client(mocker)
        with pytest.raises(FileTrashUnavailableError, match=reason):
            await client.move_to_trash("odd.txt")
    finally:
        del TREE["odd.txt"]

    assert _sent(client, "DELETE") == []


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


async def _trash_via_tool(mocker, client, path: str) -> dict[str, Any]:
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
    structured = result[1] if isinstance(result, tuple) else result.structured_content
    return structured


async def test_shared_delete_with_a_new_entry_does_not_claim_the_owners_copy(
    mocker, switch_on
):
    client = _client(mocker)

    answer = await _trash_via_tool(mocker, client, "tim/a.txt")

    assert answer["success"] is True
    assert answer["where"] == "owner"
    assert "tim, should find it" in answer["message"]
    assert "cannot be checked from here" in answer["message"]
    assert "Only tim" not in answer["message"]


async def test_shared_delete_without_a_new_entry_is_not_a_success(mocker, switch_on):
    client = _client(mocker)
    before = {"old.d1": "old"}
    client._trash_snapshot = mocker.AsyncMock(
        side_effect=[trash_listing(before), trash_listing(before)]
    )

    answer = await _trash_via_tool(mocker, client, "tim/a.txt")

    assert answer["success"] is False
    assert answer["entry_ids"] == []
    assert "Tell the user" in answer["message"]
    assert "the folder tim shared" in answer["message"]
    assert "should find it" not in answer["message"]


async def test_collective_delete_without_a_new_entry_is_not_a_success(mocker):
    # Switch off: pages are allowed. No new entry -> not confirmed.
    TREE["c"] = _values("dot", "collective", "RMGDNVCK", True, folder=True)
    TREE["c/p.md"] = _values("dot", "collective", "RMGDNVW", False)
    try:
        client = _client(mocker)
        before = {"old.d1": "old"}
        client._trash_snapshot = mocker.AsyncMock(
            side_effect=[trash_listing(before), trash_listing(before)]
        )
        answer = await _trash_via_tool(mocker, client, "c/p.md")
    finally:
        del TREE["c/p.md"], TREE["c"]

    assert answer["success"] is False
    assert "gone from the collective" in answer["message"]
    assert "Tell the user" in answer["message"]
