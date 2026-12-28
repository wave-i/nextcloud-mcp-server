"""The guarded DELETE and MOVE are sent exactly once, and log no names.

Below ``_make_request``: a real ``WebDAVClient`` with the real retry wrapper
(``retry_on_429``) over an httpx2 transport that counts what is sent. Without
``send_once`` the wrapper resends a DELETE after a timeout or 504 (DELETE
counts as idempotent) and any method after 503, 423 or 429; a first send may
have landed, and a resend could act on a file that took its place. Whatever
comes back, the outcome is reported as unclear, with no entry id.

The log lines of both operations name no path, no file name and no raw
exception: they end up in the server's container log.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import unquote

import httpx2
import pytest
from nextcloud_client.webdav import (
    FileTrashUnavailableError,
    MoveRefusedError,
    WebDAVClient,
)

pytestmark = pytest.mark.unit

FILES = "/remote.php/dav/files/dot/"
TRASH = "/remote.php/dav/trashbin/dot/trash"
NAME = "Geheimer Plan ä"  # must never show up in a log line
FILE = f"{NAME}/notes.txt"
NS = 'xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns"'

NODES = {
    FILE: ("dot", "", "RGDNVW", ""),
    NAME: ("dot", "", "RGDNVCK", "<d:collection/>"),
    "box": ("dot", "", "RGDNVCK", "<d:collection/>"),
}


def _node(href: str, node: tuple[str, str, str, str]) -> bytes:
    owner, mount_type, perms, kind = node
    return (
        f'<?xml version="1.0"?><d:multistatus {NS}><d:response><d:href>{href}</d:href>'
        f"<d:propstat><d:prop><oc:owner-id>{owner}</oc:owner-id>"
        f"<nc:mount-type>{mount_type}</nc:mount-type>"
        f"<oc:permissions>{perms}</oc:permissions>"
        "<nc:is-mount-root>false</nc:is-mount-root><oc:fileid>9</oc:fileid>"
        "<d:getetag>&quot;e1&quot;</d:getetag>"
        f"<d:resourcetype>{kind}</d:resourcetype></d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        "</d:multistatus>"
    ).encode()


def _listing(entries: dict[str, str]) -> bytes:
    rows = "".join(
        f"<d:response><d:href>{TRASH}/{entry_id}</d:href><d:propstat><d:prop>"
        f"<nc:trashbin-original-location>{location}</nc:trashbin-original-location>"
        "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        for entry_id, location in entries.items()
    )
    return (
        f'<?xml version="1.0"?><d:multistatus {NS}><d:response><d:href>{TRASH}/'
        "</d:href><d:propstat><d:prop><nc:trashbin-original-location/></d:prop>"
        "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat></d:response>"
        f"{rows}</d:multistatus>"
    ).encode()


class Server:
    """Answers looks and listings; the guarded verb gets ``outcomes`` in turn."""

    def __init__(self, verb: str, outcomes: list[Any], after: bytes | Any = None):
        self.verb = verb
        self.outcomes = list(outcomes)
        self.after = after if after is not None else _listing({})
        self.sent = 0
        self.listings = 0

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        path = unquote(request.url.path)
        if request.method == "PROPFIND" and path.rstrip("/") == TRASH:
            if request.headers.get("Depth") == "0":
                return httpx2.Response(207, content=_listing({}))
            self.listings += 1
            if self.listings == 1:
                return httpx2.Response(207, content=_listing({"old.d1": "old"}))
            if isinstance(self.after, Exception):
                raise self.after
            return httpx2.Response(207, content=self.after)
        if request.method == "PROPFIND":
            node = NODES.get(path[len(FILES) :].rstrip("/"))
            if node is None:
                return httpx2.Response(404)
            return httpx2.Response(
                207, content=_node(request.url.raw_path.decode(), node)
            )
        if request.method == self.verb:
            self.sent += 1
            outcome = self.outcomes.pop(0) if self.outcomes else 500
            if isinstance(outcome, type) and issubclass(outcome, Exception):
                raise outcome("lost", request=request)
            return httpx2.Response(outcome)
        raise AssertionError(f"unexpected {request.method} {path}")


@pytest.fixture
def no_waits(mocker):
    # If a resend ever happens, it happens at once instead of after a backoff.
    mocker.patch("nextcloud_client.base.anyio.sleep", mocker.AsyncMock())


def _webdav(mocker, server: Server) -> Any:
    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(server)
    )
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()
    return client


FAILURES = [
    httpx2.ReadTimeout,
    httpx2.RemoteProtocolError,
    504,
    503,
    502,
    500,
    423,
    429,
    404,
]
IDS = ["timeout", "no-answer", "504", "503", "502", "500", "423", "429", "404"]


@pytest.mark.parametrize("first", FAILURES, ids=IDS)
async def test_the_delete_is_sent_once(mocker, no_waits, first):
    # If a resend happened, it would "succeed" and find a trash entry.
    server = Server("DELETE", [first, 204, 204, 204], after=_listing({"n.d2": FILE}))

    result = await _webdav(mocker, server).move_to_trash(FILE)

    assert server.sent == 1
    assert result["recovery"] == "unclear_delete"
    assert result["entry_ids"] == []


@pytest.mark.parametrize("first", FAILURES, ids=IDS)
async def test_the_move_is_sent_once(mocker, no_waits, first):
    server = Server("MOVE", [first, 201, 201, 201])

    result = await _webdav(mocker, server).guarded_move(FILE, "box/notes.txt")

    assert server.sent == 1
    assert result["unclear"] is True


# --- the logs -----------------------------------------------------------------


def _assert_no_names(caplog) -> None:
    for record in caplog.records:
        # httpx2 logs each request URL at INFO; the server sets that logger to
        # WARNING (observability/logging_config.py), so those lines never run.
        if record.name.startswith("httpx") and record.levelno < logging.WARNING:
            continue
        text = record.getMessage()
        assert NAME not in text, text
        assert "notes.txt" not in text, text
        assert FILES not in text, text


@pytest.mark.parametrize(
    ("outcomes", "after"),
    [
        ([204], _listing({"n.d2": FILE})),
        ([204], _listing({})),
        ([204], httpx2.ReadTimeout("slow")),
        ([207], None),
        ([httpx2.ReadTimeout], None),
        ([500], None),
        ([412], None),
    ],
    ids=["confirmed", "none", "unreadable", "207", "no-answer", "500", "412"],
)
async def test_the_trash_logs_no_names(mocker, no_waits, caplog, outcomes, after):
    caplog.set_level(logging.INFO)
    server = Server("DELETE", outcomes, after=after)

    try:
        await _webdav(mocker, server).move_to_trash(FILE)
    except FileTrashUnavailableError:
        pass

    _assert_no_names(caplog)


async def test_an_unsure_delete_is_not_logged_as_deleted(mocker, no_waits, caplog):
    caplog.set_level(logging.INFO)

    await _webdav(mocker, Server("DELETE", [httpx2.ReadTimeout])).move_to_trash(FILE)

    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "unclear whether anything was deleted" in messages
    assert "Deleted" not in messages


@pytest.mark.parametrize(
    "outcomes",
    [[204], [207], [httpx2.ReadTimeout], [500], [412]],
    ids=["204", "207", "no-answer", "500", "412"],
)
async def test_the_move_logs_no_names(mocker, no_waits, caplog, outcomes):
    caplog.set_level(logging.INFO)

    try:
        await _webdav(mocker, Server("MOVE", outcomes)).guarded_move(
            FILE, "box/notes.txt"
        )
    except MoveRefusedError:
        pass

    _assert_no_names(caplog)
