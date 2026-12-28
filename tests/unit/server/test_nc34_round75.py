"""Round 75: same-second trash names, rows that agree with themselves, XML policy.

Nextcloud 34 names a trash entry ``<name>.d<second>`` (``Trashbin::
getTrashFilename``, shortened in the middle past 250 bytes). A second delete
of the same name in the same second reuses that name and replaces the first
one's copy in the trash bin. Measured on 34.0.4: two files of one name from
different folders, deleted in one second, left one copy and two rows.

So the connector's trash deletes run one at a time, from the first look to the
confirmation, and a DELETE goes out only in a later server second (from the
answers' Date header) than the connector's previous trash delete and than any
entry the same name would collide with. Otherwise it waits for the next server
second and checks everything again.

``Nextcloud`` below is a small stateful Nextcloud 34: files, a trash bin that
names entries exactly as Nextcloud does (a collision replaces the copy), and a
fake server clock that only moves when the guard waits or a test moves it.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, unquote

import anyio
import httpx2
import pytest
from nextcloud_client import webdav as webdav_module
from nextcloud_client.webdav import (
    DavDescriptionError,
    FileTrashUnavailableError,
    MoveRefusedError,
    WebDAVClient,
    _nc_trash_filename,
    _strict_multistatus,
    _trash_state,
)

from nextcloud_mcp_server.models.webdav import MoveToTrashResponse
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
from tests.unit._nc34_answers import (  # noqa: F401
    CLOCK,
    GONE_LINE,
    NC_NS,
    OK_LINE,
    TRASH,
    date_header,
    server_clock,
    trash_bin_xml,
    trash_entry_xml,
    trash_xml,
    xml_headers,
)
from tests.unit.server.test_nc34_allowlist import (
    DIR,
    FILE,
    SHARE_ROOT,
    SHARED,
    SHARED_DIR,
    _server,
    switch_on,  # noqa: F401
)

pytestmark = pytest.mark.unit

FILES = "/remote.php/dav/files/dot/"


def _look_xml(href: str, node: dict[str, str]) -> bytes:
    """A look as Nextcloud 34 answers it (measured bytes, values made up)."""
    return (
        f'<?xml version="1.0"?>\n<d:multistatus {NC_NS}><d:response>'
        f"<d:href>{href}</d:href><d:propstat><d:prop>"
        f"<oc:owner-id>{node['owner']}</oc:owner-id>"
        f"<nc:mount-type>{node['type']}</nc:mount-type>"
        f"<oc:permissions>{node['perms']}</oc:permissions>"
        f"<nc:is-mount-root>{node['root']}</nc:is-mount-root>"
        f"<oc:fileid>{node['id']}</oc:fileid>"
        f"<d:getetag>{node['etag']}</d:getetag>"
        f"<d:resourcetype>{node['kind']}</d:resourcetype></d:prop>"
        f"<d:status>{OK_LINE}</d:status></d:propstat></d:response>"
        "</d:multistatus>\n"
    ).encode()


class Nextcloud:
    """Files, a trash bin named as Nextcloud 34 names it, and its clock.

    ``bin`` maps entry id to (file name, original location, deletion second,
    payload). A DELETE files the payload under ``<name>.d<now>``; if that id
    is taken, the old payload is lost (``lost``), as on Nextcloud 34.
    ``on_listing`` may change the bin before each listing is answered.
    ``look_hook`` may change ``files`` before each look (path, look number).
    """

    def __init__(
        self,
        files: dict[str, dict[str, Any]],
        bin: dict[str, tuple[str, str, int, str]] | None = None,
    ) -> None:
        self.files = {path: dict(node) for path, node in files.items()}
        self.bin = dict(bin or {})
        self.lost: list[str] = []
        self.log: list[str] = []
        self.on_listing: Any = None
        self.look_hook: Any = None
        self.raw_listing: Any = None
        self.raw_look: Any = None
        self.delete_status = 204
        self.hold_delete: anyio.Event | None = None
        self.looks: dict[str, int] = {}

    def listing(self) -> bytes:
        rows = [
            trash_entry_xml(
                entry_id,
                location,
                filename=name,
                deleted=str(second),
                folder=payload == "<folder>",
            )
            for entry_id, (name, location, second, payload) in self.bin.items()
        ]
        return trash_xml(*rows)

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        path = unquote(request.url.path)
        if request.method == "PROPFIND" and path.rstrip("/") == TRASH:
            if request.headers.get("Depth") == "0":
                return httpx2.Response(207, content=trash_xml(), headers=xml_headers())
            self.log.append("listing")
            if self.on_listing:
                self.on_listing(self)
            body = self.raw_listing(self) if self.raw_listing else self.listing()
            return httpx2.Response(207, content=body, headers=xml_headers())
        name = path[len(FILES) :].rstrip("/")
        if request.method == "PROPFIND":
            self.looks[name] = self.looks.get(name, 0) + 1
            self.log.append(f"look {name}")
            if self.look_hook:
                self.look_hook(self, name, self.looks[name])
            node = self.files.get(name)
            if node is None:
                return httpx2.Response(404, headers=date_header())
            href = request.url.raw_path.decode()
            body = self.raw_look(href, node) if self.raw_look else _look_xml(href, node)
            return httpx2.Response(207, content=body, headers=xml_headers())
        if request.method == "COPY":
            # Overwrite: T deletes the destination first, into the trash bin
            # under its name and the current second, like a DELETE.
            target = unquote(httpx2.URL(request.headers["Destination"]).path)
            target = target[len(FILES) :].rstrip("/")
            self.log.append(f"copy {name} -> {target}")
            if target in self.files:
                if request.headers.get("Overwrite") != "T":
                    return httpx2.Response(412, headers=date_header())
                self._to_trash(target)
            self.files[target] = {**self.files[name]}
            return httpx2.Response(204, headers=date_header())
        if request.method == "DELETE":
            self.log.append(f"delete {name}")
            if self.hold_delete is not None:
                await self.hold_delete.wait()
            if self.delete_status != 204:
                return httpx2.Response(self.delete_status, headers=date_header())
            self._to_trash(name)
            return httpx2.Response(204, headers=date_header())
        raise AssertionError(f"unexpected {request.method} {path}")

    def _to_trash(self, name: str) -> None:
        node = self.files.pop(name)
        base = name.rsplit("/", 1)[-1]
        entry_id = _nc_trash_filename(base, CLOCK.now)
        if entry_id in self.bin:
            self.lost.append(self.bin[entry_id][3])
        self.bin[entry_id] = (base, name, CLOCK.now, node.get("payload", name))

    @property
    def deletes(self) -> list[str]:
        return [line for line in self.log if line.startswith("delete ")]


def _client(mocker, nc: Nextcloud) -> Any:
    http = httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(nc))
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()
    return client


ROOT = {**DIR, "id": "1", "perms": "GDNVCK"}


def _file(fileid: str, payload: str, **values: str) -> dict[str, Any]:
    return {**FILE, "id": fileid, "etag": f"&quot;{fileid}aa&quot;", **values,
            "payload": payload}  # fmt: skip


def _payloads(nc: Nextcloud) -> set[str]:
    return {payload for (_, _, _, payload) in nc.bin.values()}


# --- 1. a second delete of the same name in the same second -------------------


async def test_a_same_name_entry_of_this_second_defers_the_delete(mocker):
    # Review's case: box/notes.txt went into the trash in the current second,
    # now notes.txt at the root is to go. Without waiting it would be filed
    # under the same name and replace box/notes.txt's copy.
    nc = Nextcloud(
        {"": ROOT, "notes.txt": _file("9", "root notes")},
        {"notes.txt.d2": ("notes.txt", "box/notes.txt", 2, "box notes")},
    )

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert CLOCK.waits == [1]
    assert nc.lost == []
    assert _payloads(nc) == {"box notes", "root notes"}
    assert result["recovery"] == "confirmed"
    assert result["entry_ids"] == ["notes.txt.d3"]
    # The whole preflight ran again after the wait: two looks and one listing
    # per round, then the listing that confirms.
    assert nc.log == [
        "look notes.txt", "listing", "look notes.txt",
        "look notes.txt", "listing", "look notes.txt",
        "delete notes.txt", "listing",
    ]  # fmt: skip


async def test_without_the_wait_nextcloud_would_lose_the_first_copy(mocker):
    # The fake really behaves like Nextcloud 34: the same delete in the same
    # second replaces the copy. (Sent directly, not through the guard.)
    nc = Nextcloud(
        {"": ROOT, "notes.txt": _file("9", "root notes")},
        {"notes.txt.d2": ("notes.txt", "box/notes.txt", 2, "box notes")},
    )
    http = httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(nc))

    await http.request("DELETE", FILES + "notes.txt")

    assert nc.lost == ["box notes"]


@pytest.mark.parametrize(
    ("entry", "row"),
    [
        ("other.txt.d2", ("other.txt", "box/other.txt", 2, "other")),
        ("notes.txt.d1", ("notes.txt", "box/notes.txt", 1, "older")),
    ],
    ids=["other-name-this-second", "same-name-older-second"],
)
async def test_no_wait_without_a_possible_collision(mocker, entry, row):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root notes")}, {entry: row})

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert CLOCK.waits == []
    assert result["entry_ids"] == ["notes.txt.d2"]


def test_the_trash_name_is_nextcloud_s_including_the_shortening():
    # Trashbin::getTrashFilename: past 250 bytes, cut in the middle, the byte
    # count deciding how many characters go (checked against names Nextcloud
    # 34.0.4 produced: 240 ASCII + ".txt" and 120 x "ä" + ".txt").
    assert _nc_trash_filename("a.txt", 7) == "a.txt.d7"
    ascii_name = "L" * 240 + ".txt"
    short = _nc_trash_filename(ascii_name, 1798463180)
    assert len(short.encode()) == 250
    assert (
        short
        == ("L" * 240 + ".txt.d1798463180")[:121]
        + "_"
        + ("L" * 240 + ".txt.d1798463180")[128:]
    )
    umlaut = _nc_trash_filename("ä" * 120 + ".txt", 1798463180)
    assert umlaut.startswith("ä" * 61 + "_") and umlaut.endswith(".txt.d1798463180")
    # A negative length cuts from the end, as PHP's mb_substr does.
    emoji = "\U0001f600" * 70 + ".txt"
    full = emoji + ".d5"
    cut = len(full.encode()) - 249
    assert (
        _nc_trash_filename(emoji, 5)
        == full[: len(full) // 2 - cut] + "_" + full[len(full) // 2 :]
    )


async def test_two_names_shortened_to_one_trash_name_defer_too(mocker):
    first = "a" * 130 + "M" + "b" * 130 + ".txt"
    second = "a" * 130 + "N" + "b" * 130 + ".txt"
    assert first != second
    assert _nc_trash_filename(first, 2) == _nc_trash_filename(second, 2)
    nc = Nextcloud(
        {"": ROOT, second: _file("9", "second")},
        {_nc_trash_filename(first, 2): (first, "box/" + first, 2, "first")},
    )

    result = await _client(mocker, nc).move_to_trash(second)

    assert CLOCK.waits == [1]
    assert nc.lost == []
    assert result["entry_ids"] == [_nc_trash_filename(second, 3)]


TWO = {
    "": ROOT,
    "A": {**DIR, "id": "30"},
    "B": {**DIR, "id": "31"},
    "A/notes.txt": _file("32", "from A"),
    "B/notes.txt": _file("33", "from B"),
}


async def test_sequential_deletes_from_two_folders_keep_both(mocker):
    nc = Nextcloud(TWO)
    client = _client(mocker, nc)

    one = await client.move_to_trash("A/notes.txt")
    two = await client.move_to_trash("B/notes.txt")

    assert nc.lost == []
    assert _payloads(nc) == {"from A", "from B"}
    assert one["entry_ids"] == ["notes.txt.d2"]
    assert two["entry_ids"] == ["notes.txt.d3"]
    assert CLOCK.waits == [1]


async def test_overlapping_deletes_from_two_folders_keep_both(mocker):
    nc = Nextcloud(TWO)
    results: dict[str, Any] = {}

    async def trash(path: str) -> None:
        results[path] = await _client(mocker, nc).move_to_trash(path)

    async with anyio.create_task_group() as tg:
        tg.start_soon(trash, "A/notes.txt")
        tg.start_soon(trash, "B/notes.txt")

    assert nc.lost == []
    assert _payloads(nc) == {"from A", "from B"}
    assert {r["recovery"] for r in results.values()} == {"confirmed"}
    # One at a time through the confirmation: the second call's first look
    # comes after the first call's confirming listing.
    first_delete = nc.log.index(nc.deletes[0])
    confirm = nc.log.index("listing", first_delete)
    second_path = nc.deletes[1].removeprefix("delete ")
    assert nc.log.index(f"look {second_path}") > confirm


async def test_own_deletes_wait_a_second_apart_also_for_other_names(mocker):
    # In someone else's share the copy lands in the owner's bin too, which
    # this account cannot see. The wait between its own deletes keeps them
    # apart in every bin, whatever the name.
    files = {
        "": ROOT,
        "tim": SHARE_ROOT,
        "tim/a.txt": {**SHARED, "payload": "a"},
        "tim/sub": SHARED_DIR,
        "tim/sub/b.txt": {**SHARED, "id": "40", "payload": "b"},
    }
    nc = Nextcloud(files)
    client = _client(mocker, nc)

    await client.move_to_trash("tim/a.txt")
    await client.move_to_trash("tim/sub/b.txt")

    assert CLOCK.waits == [1]
    assert [second for (_, _, second, _) in nc.bin.values()] == [2, 3]


async def test_after_a_lost_answer_the_next_delete_still_waits(mocker):
    nc = Nextcloud(TWO)
    client = _client(mocker, nc)
    real = nc.__call__

    async def lost(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if request.method == "DELETE" and len(nc.deletes) == 1:
            raise httpx2.ReadTimeout("lost", request=request)
        return response

    nc_lost = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(lost)
    )
    client = WebDAVClient(nc_lost, "dot")
    client._ensure_principal_id = mocker.AsyncMock()  # type: ignore[method-assign]

    one = await client.move_to_trash("A/notes.txt")
    two = await client.move_to_trash("B/notes.txt")

    assert one["recovery"] == "unclear_delete"
    assert CLOCK.waits and CLOCK.waits[0] >= 1
    assert nc.lost == []
    assert two["recovery"] == "confirmed"


OTHER_NAMES = {
    "": ROOT,
    "A": {**DIR, "id": "30"},
    "B": {**DIR, "id": "31"},
    "A/x.txt": _file("34", "x"),
    "B/y.txt": _file("35", "y"),
    "new.txt": _file("36", "new"),
}


async def test_an_unconfirmed_delete_still_holds_the_next_one_back(mocker):
    # Nextcloud deleted it for good (no entry): nothing in the bin shows the
    # second it used, so the floor comes from the DELETE's own answer.
    nc = Nextcloud(OTHER_NAMES)
    client = _client(mocker, nc)
    real_to_trash = nc._to_trash
    nc._to_trash = lambda name: nc.files.pop(name)  # type: ignore[method-assign]

    one = await client.move_to_trash("A/x.txt")
    nc._to_trash = real_to_trash  # type: ignore[method-assign]
    two = await client.move_to_trash("B/y.txt")

    assert one["recovery"] == "none"
    assert two["recovery"] == "confirmed"
    assert CLOCK.waits == [1]


async def test_a_lost_answer_holds_the_next_delete_back_by_the_time_it_took(mocker):
    nc = Nextcloud(OTHER_NAMES)
    real = nc.__call__

    async def lost(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if request.method == "DELETE" and len(nc.deletes) == 1:
            raise httpx2.ReadTimeout("lost", request=request)
        return response

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(lost)
    )
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    one = await client.move_to_trash("A/x.txt")
    two = await client.move_to_trash("B/y.txt")

    assert one["recovery"] == "unclear_delete"
    assert "may still be carried out" in one["detail"]
    # It had landed: A/x.txt is gone, so the next delete goes ahead, in a
    # later second than the first read after it.
    assert two["recovery"] == "confirmed"
    assert CLOCK.waits == [1]


async def test_a_trash_delete_waits_after_an_own_copy_over_another_name(mocker):
    nc = Nextcloud(OTHER_NAMES)
    client = _client(mocker, nc)

    await client.copy_resource(
        "new.txt", "B/y.txt", True, if_destination_match='"35aa"'
    )
    result = await client.move_to_trash("A/x.txt")

    assert result["recovery"] == "confirmed"
    assert CLOCK.waits == [1]


async def test_an_entry_dated_ahead_of_the_server_refuses(mocker):
    nc = Nextcloud(
        {"": ROOT, "notes.txt": _file("9", "root")},
        {"notes.txt.d9": ("notes.txt", "box/notes.txt", 9, "future")},
    )

    with pytest.raises(FileTrashUnavailableError, match="dated ahead"):
        await _client(mocker, nc).move_to_trash("notes.txt")

    assert nc.deletes == []
    assert CLOCK.waits == []


async def test_new_same_name_entries_every_second_refuse_after_three_rounds(mocker):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})

    def someone_else_deletes(nc: Nextcloud) -> None:
        nc.bin[f"notes.txt.d{CLOCK.now}"] = (
            "notes.txt",
            "elsewhere/notes.txt",
            CLOCK.now,
            f"other {CLOCK.now}",
        )

    nc.on_listing = someone_else_deletes

    with pytest.raises(FileTrashUnavailableError, match="kept getting entries"):
        await _client(mocker, nc).move_to_trash("notes.txt")

    assert nc.deletes == []
    assert len(CLOCK.waits) == 3


async def test_a_held_lock_refuses_after_the_bounded_wait(mocker):
    mocker.patch.object(webdav_module, "_TRASH_LOCK_WAIT", 0.05)
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    state = _trash_state()
    held, done = anyio.Event(), anyio.Event()

    async def another_call() -> None:
        async with state.lock:
            held.set()
            await done.wait()

    async with anyio.create_task_group() as tg:
        tg.start_soon(another_call)
        await held.wait()
        try:
            # Bounded: without the lock's own limit this would wait forever.
            with anyio.fail_after(5):
                with pytest.raises(
                    FileTrashUnavailableError, match="still being checked"
                ):
                    await _client(mocker, nc).move_to_trash("notes.txt")
        finally:
            done.set()

    assert nc.log == []


async def test_a_cancelled_call_lets_go_of_the_lock_and_its_delete_stays_pending(
    mocker,
):
    nc = Nextcloud(TWO)
    nc.hold_delete = anyio.Event()
    client = _client(mocker, nc)

    with anyio.move_on_after(0.2):
        await client.move_to_trash("A/notes.txt")
    nc.hold_delete = None

    assert not _trash_state().lock.locked()
    # The DELETE went out: Nextcloud may still carry it out.
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("B/notes.txt")
    assert nc.deletes == ["delete A/notes.txt"]

    nc._to_trash("A/notes.txt")  # it arrives late
    result = await client.move_to_trash("B/notes.txt")

    assert result["recovery"] == "confirmed"
    assert nc.lost == []
    assert _payloads(nc) == {"from A", "from B"}


@pytest.mark.parametrize(
    "date",
    [None, "1798463180", "Thursday, 01-Jan-70 00:00:02 GMT", "Thu, 01 Jan 1970 00:00:02 +0000"],
    ids=["none", "number", "rfc850", "numeric-zone"],
)  # fmt: skip
async def test_without_a_clear_server_time_nothing_is_deleted(mocker, date):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    real = nc.__call__

    async def undated(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if request.method == "PROPFIND" and "/files/" in str(request.url):
            headers = {"content-type": response.headers["content-type"]}
            if date is not None:
                headers["date"] = date
            return httpx2.Response(
                response.status_code, content=response.content, headers=headers
            )
        return response

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(undated)
    )
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    with pytest.raises(FileTrashUnavailableError, match="no clear server time"):
        await client.move_to_trash("notes.txt")

    assert nc.deletes == []


async def test_the_machine_clock_is_not_used(mocker):
    # Whatever this machine's clock says, the server's Date decides.
    mocker.patch("time.time", return_value=10**10)
    mocker.patch("time.monotonic", return_value=10**10)
    nc = Nextcloud(
        {"": ROOT, "notes.txt": _file("9", "root")},
        {"notes.txt.d2": ("notes.txt", "box/notes.txt", 2, "box")},
    )

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert CLOCK.waits == [1]
    assert result["entry_ids"] == ["notes.txt.d3"]


# --- the same class elsewhere: a copy or move that replaces its destination ---
#
# Measured on Nextcloud 34.0.4: a COPY with Overwrite: T over a file (also
# with the destination ETag as condition, which the switch allows) puts the
# old destination into the trash bin as <name>.d<second>, just like a DELETE.


async def test_a_copy_over_a_file_waits_after_an_own_trash_delete(mocker):
    files = {**TWO, "new.txt": _file("50", "new content")}
    nc = Nextcloud(files)
    client = _client(mocker, nc)

    await client.move_to_trash("A/notes.txt")
    result = await client.copy_resource(
        "new.txt", "B/notes.txt", True, if_destination_match='"33aa"'
    )

    assert result["status_code"] == 204
    assert CLOCK.waits == [1]
    assert nc.lost == []
    assert _payloads(nc) == {"from A", "from B"}


async def test_a_trash_delete_waits_after_an_own_copy_over_a_file(mocker):
    files = {**TWO, "new.txt": _file("50", "new content")}
    nc = Nextcloud(files)
    client = _client(mocker, nc)

    await client.copy_resource(
        "new.txt", "B/notes.txt", True, if_destination_match='"33aa"'
    )
    result = await client.move_to_trash("A/notes.txt")

    assert result["recovery"] == "confirmed"
    assert CLOCK.waits == [1]
    assert nc.lost == []
    assert _payloads(nc) == {"from A", "from B"}


@pytest.mark.parametrize("verb", ["copy_resource", "move_resource"])
async def test_without_overwrite_nothing_waits_or_looks(mocker, verb):
    nc = Nextcloud({**TWO, "new.txt": _file("50", "new")})
    client = _client(mocker, nc)
    await client.move_to_trash("A/notes.txt")
    nc.log.clear()
    real = nc.__call__
    sent: list[str] = []

    async def spy(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.method)
        if request.method == "MOVE":
            return httpx2.Response(201, headers=date_header())
        return await real(request)

    http = httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(spy))
    other: Any = WebDAVClient(http, "dot")
    other._ensure_principal_id = mocker.AsyncMock()

    await getattr(other, verb)("new.txt", "fresh.txt")

    assert sent == [verb.split("_")[0].upper()]
    assert CLOCK.waits == []


async def test_an_overwrite_without_a_clear_server_time_changes_nothing(mocker):
    nc = Nextcloud({**TWO, "new.txt": _file("50", "new")})
    sent: list[str] = []

    async def undated(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.method)
        response = await nc(request)
        headers = {k: v for k, v in response.headers.items() if k != "date"}
        return httpx2.Response(
            response.status_code, content=response.content, headers=headers
        )

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(undated)
    )
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    with pytest.raises(FileTrashUnavailableError, match="no clear server time"):
        await client.copy_resource(
            "new.txt", "B/notes.txt", True, if_destination_match='"33aa"'
        )

    assert "COPY" not in sent
    assert nc.files["B/notes.txt"]["payload"] == "from B"


async def test_an_overwrite_waits_its_turn_behind_a_trash_delete(mocker):
    nc = Nextcloud({**TWO, "new.txt": _file("50", "new")})
    nc.hold_delete = anyio.Event()
    trash, copy = _client(mocker, nc), _client(mocker, nc)

    async with anyio.create_task_group() as tg:
        tg.start_soon(trash.move_to_trash, "A/notes.txt")
        await anyio.wait_all_tasks_blocked()
        tg.start_soon(
            lambda: copy.copy_resource(
                "new.txt", "B/notes.txt", True, if_destination_match='"33aa"'
            )
        )
        await anyio.wait_all_tasks_blocked()
        assert not any(line.startswith("copy") for line in nc.log)
        nc.hold_delete.set()

    assert nc.log.index("delete A/notes.txt") < nc.log.index(
        "copy new.txt -> B/notes.txt"
    )
    assert nc.lost == []


# --- 2. every trash row agrees with itself ------------------------------------


def _bad_rows() -> dict[str, str]:
    """Rows Nextcloud 34 never sends: each contradicts itself or its form."""
    return {
        "id-names-another-file": trash_entry_xml(
            "other.txt.d1", "notes.txt", filename="other.txt"
        )
        .replace("<nc:trashbin-original-location>notes.txt", "<nc:trashbin-original-location>box/notes.txt"),
        "name-not-the-id": trash_entry_xml("notes.txt.d1", "box/x.txt", filename="x.txt"),
        "time-not-the-id": trash_entry_xml("notes.txt.d1", "box/notes.txt", deleted="7"),
        "location-ends-elsewhere": trash_entry_xml("notes.txt.d1", "box/other.txt"),
        "time-not-a-number": trash_entry_xml("notes.txt.d1", "box/notes.txt", deleted="1.0"),
        "time-zero": trash_entry_xml("notes.txt.d0", "box/notes.txt"),
        "time-leading-zero": trash_entry_xml("notes.txt.d01", "box/notes.txt"),
        "empty-name": trash_entry_xml(".d1", "box/"),
        "slash-in-name": trash_entry_xml("a%2Fb.d1", "box/a/b", filename="a/b", href="a%2Fb.d1"),
        # An empty location means "not known"; the rest must still agree.
        "empty-location-name-not-the-id": trash_entry_xml(
            "notes.txt.d1", "", filename="x.txt"
        ),
        "empty-location-time-not-the-id": trash_entry_xml(
            "notes.txt.d1", "", filename="notes.txt", deleted="7"
        ),
        "empty-location-no-name": trash_entry_xml(".d1", "", filename=""),
        # A nested name reads as None, and f"{None}.d1" is "None.d1".
        "empty-location-name-nested": trash_entry_xml(
            "None.d1", "", filename="<nc:x>None</nc:x>"
        ),
        "location-only-a-space": trash_entry_xml("notes.txt.d1", " "),
        "location-with-a-child": trash_entry_xml("notes.txt.d1", "<nc:x/>"),
        "size-not-a-number": trash_entry_xml("notes.txt.d1", "box/notes.txt").replace(
            "<d:getcontentlength>1<", "<d:getcontentlength>-1<"
        ),
        # Decoded loosely, %FF would become U+FFFD and agree with this name;
        # Nextcloud writes a real U+FFFD as %EF%BF%BD.
        "not-utf8-href-agreeing-loosely": trash_entry_xml(
            "notes\ufffd.txt.d1", "box/notes\ufffd.txt", href="notes%FF.txt.d1"
        ),
        "not-utf8-href": trash_entry_xml("notes.txt.d1", "box/notes.txt", href="notes%FF.txt.d1"),
        "long-name-not-shortened": trash_entry_xml(
            "L" * 250 + ".txt.d1", "box/" + "L" * 250 + ".txt"
        ),
    }  # fmt: skip


BAD_ROWS = _bad_rows()


@pytest.mark.parametrize("row", BAD_ROWS.values(), ids=BAD_ROWS.keys())
async def test_a_contradictory_row_in_the_first_listing_refuses(mocker, row):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    nc.raw_listing = lambda nc: trash_xml(row)

    with pytest.raises(FileTrashUnavailableError, match="could not be read clearly"):
        await _client(mocker, nc).move_to_trash("notes.txt")

    assert nc.deletes == []


@pytest.mark.parametrize("row", BAD_ROWS.values(), ids=BAD_ROWS.keys())
async def test_a_contradictory_row_after_the_delete_confirms_nothing(mocker, row):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    nc.raw_listing = lambda nc: (
        nc.listing() if not nc.deletes else trash_xml(row, _good_rows(nc))
    )

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert result["recovery"] == "unreadable"
    assert result["entry_ids"] == []
    assert len(nc.deletes) == 1


# --- a page Collectives cannot place ------------------------------------------
#
# Measured on Nextcloud 34.0.4 (Collectives 4.7.1): a member's trash bin also
# lists the pages anybody deleted in a shared collective, and for a page whose
# row Collectives cannot find (its name was shortened, or the row is gone) it
# sends an empty original location in the 200 block. The file name and the
# deletion time still make up the id.

# The page name plus ".d<time>" is over 250 bytes, so Nextcloud shortens the
# trash file's name, sends the shortened name as the file name, and the
# Collectives row (kept under the full name) is not found.
LONG_PAGE = "L" * 246 + ".md"
PAGE = _nc_trash_filename(LONG_PAGE, 1).removesuffix(".d1")
UNPLACED = {f"{PAGE}.d1": (PAGE, "", 1, "a page")}
OWN = {
    "": ROOT,
    "own.txt": _file("41", "own"),
    "Box": {**DIR, "id": "42", "payload": "<folder>"},
}


def test_nextcloud_sends_such_a_row_as_measured():
    row = trash_entry_xml(f"{PAGE}.d1", "", filename=PAGE)
    assert "<nc:trashbin-original-location></nc:trashbin-original-location>" in row
    assert PAGE != LONG_PAGE
    assert _nc_trash_filename(PAGE, 1) == f"{PAGE}.d1"


@pytest.mark.parametrize("path", ["own.txt", "Box"])
async def test_an_unplaced_page_in_the_bin_does_not_block_own_deletes(mocker, path):
    nc = Nextcloud(OWN, UNPLACED)

    result = await _client(mocker, nc).move_to_trash(path)

    assert result["recovery"] == "confirmed"
    assert result["entry_ids"] == [f"{path}.d2"]
    assert nc.bin[f"{PAGE}.d1"] == UNPLACED[f"{PAGE}.d1"]


async def test_a_new_entry_whose_location_is_not_known_is_not_confirmed(mocker):
    nc = Nextcloud(OWN)
    nc.raw_listing = lambda nc: trash_xml(
        *(
            trash_entry_xml(entry_id, "", filename=name, deleted=str(second))
            for entry_id, (name, _, second, _) in nc.bin.items()
        )
    )

    result = await _client(mocker, nc).move_to_trash("own.txt")

    assert result["recovery"] == "none"
    assert result["entry_ids"] == []
    assert len(nc.deletes) == 1


async def test_an_own_entry_without_its_row_names_no_folder_and_is_not_confirmed(
    mocker,
):
    # The own-files trash without its files_trash row falls back to the bare
    # name as location (LegacyTrashBackend::mapTrashItem), never to "".
    nc = Nextcloud(TWO)
    nc.raw_listing = lambda nc: trash_xml(
        *(
            trash_entry_xml(entry_id, name, filename=name, deleted=str(second))
            for entry_id, (name, _, second, _) in nc.bin.items()
        )
    )

    result = await _client(mocker, nc).move_to_trash("A/notes.txt")

    assert result["recovery"] == "none"
    assert result["entry_ids"] == []


async def test_an_unplaced_entry_of_the_same_name_still_holds_the_delete_back(mocker):
    nc = Nextcloud(
        TWO, {f"notes.txt.d{CLOCK.now}": ("notes.txt", "", CLOCK.now, "page")}
    )

    result = await _client(mocker, nc).move_to_trash("A/notes.txt")

    assert result["recovery"] == "confirmed"
    assert CLOCK.waits == [1]
    assert nc.lost == []


async def test_an_unplaced_entry_that_changes_during_the_delete_is_seen(mocker):
    nc = Nextcloud(OWN, UNPLACED)

    def placed_meanwhile(nc: Nextcloud) -> None:
        if nc.deletes:
            nc.bin[f"{PAGE}.d1"] = (PAGE, f"Pages/{PAGE}", 1, "a page")

    nc.on_listing = placed_meanwhile

    result = await _client(mocker, nc).move_to_trash("own.txt")

    assert result["recovery"] == "unreadable"
    assert result["entry_ids"] == []


async def test_two_entries_with_one_id_still_refuse_and_say_what_helps(mocker):
    # Two collectives (or a collective and the own files) with a page of one
    # name deleted in one second: Nextcloud lists both under one id and its
    # own restore by id takes whichever backend answers first.
    nc = Nextcloud(OWN)
    twice = trash_entry_xml(f"{PAGE}.d1", "", filename=PAGE)
    nc.raw_listing = lambda nc: trash_xml(
        twice, twice.replace("1</d:getcontentlength>", "2</d:getcontentlength>")
    )

    with pytest.raises(FileTrashUnavailableError) as refused:
        await _client(mocker, nc).move_to_trash("own.txt")

    assert "names an entry twice" in str(refused.value)
    assert "Deleted files" in str(refused.value)
    assert PAGE not in str(refused.value)
    assert nc.deletes == []


def _good_rows(nc: Nextcloud) -> str:
    return "".join(
        trash_entry_xml(entry_id, location, filename=name, deleted=str(second))
        for entry_id, (name, location, second, _) in nc.bin.items()
    )


async def test_the_review_s_other_file_row_confirms_nothing(mocker):
    # href other.txt.d2, file name other.txt, original location notes.txt.
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    nc.raw_listing = lambda nc: (
        trash_xml()
        if not nc.deletes
        else trash_xml(
            trash_entry_xml("other.txt.d2", "notes.txt", filename="other.txt")
        )
    )

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert result["recovery"] == "unreadable"
    assert result["entry_ids"] == []


@pytest.mark.parametrize(
    ("second", "why"),
    [(1, "older than the last look"), (5, "after the listing")],
    ids=["before-the-look", "ahead-of-the-listing"],
)
async def test_a_new_entry_dated_outside_the_delete_confirms_nothing(
    mocker, second, why
):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    nc.raw_listing = lambda nc: (
        trash_xml()
        if not nc.deletes
        else trash_xml(trash_entry_xml(f"notes.txt.d{second}", "notes.txt"))
    )

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert result["recovery"] == "unreadable", why
    assert result["entry_ids"] == []


async def test_an_existing_entry_that_changed_during_the_delete_is_reported(mocker):
    # The same id with another location afterwards: a copy was replaced.
    nc = Nextcloud(
        {"": ROOT, "notes.txt": _file("9", "root")},
        {"x.txt.d1": ("x.txt", "box/x.txt", 1, "x")},
    )
    nc.raw_listing = lambda nc: (
        nc.listing()
        if not nc.deletes
        else trash_xml(
            trash_entry_xml("x.txt.d1", "other/x.txt"),
            trash_entry_xml("notes.txt.d2", "notes.txt"),
        )
    )

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert result["recovery"] == "unreadable"
    assert result["entry_ids"] == []


async def test_a_long_name_shortened_as_nextcloud_does_confirms(mocker):
    name = "L" * 245 + ".txt"
    nc = Nextcloud({"": ROOT, name: _file("9", "long")})

    result = await _client(mocker, nc).move_to_trash(name)

    assert result["recovery"] == "confirmed"
    assert result["entry_ids"] == [_nc_trash_filename(name, 2)]
    assert len(result["entry_ids"][0].encode()) == 250


async def test_an_nfd_name_confirms_its_nfc_entry(mocker):
    nfd = "Gru\u0308ße.txt"
    nc = Nextcloud({"": ROOT, nfd: _file("9", "nfd")})
    real_delete = nc.__call__

    async def nfc_store(request: httpx2.Request) -> httpx2.Response:
        response = await real_delete(request)
        if request.method == "DELETE":  # Nextcloud stores names in NFC
            entry_id, row = nc.bin.popitem()
            nc.bin["Grüße.txt.d2"] = ("Grüße.txt", "Grüße.txt", row[2], row[3])
        return response

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(nfc_store)
    )
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    result = await client.move_to_trash(nfd)

    assert result["entry_ids"] == ["Grüße.txt.d2"]


# --- 3. a 404 property is really empty, every property is the one asked for ---


def _shapes_404() -> dict[str, str]:
    good = trash_entry_xml("x.txt.d1", "box/x.txt")
    folder = trash_entry_xml("y.d1", "box/y", folder=True)
    return {
        "404-location-with-text": trash_entry_xml("x.txt.d1", None).replace(
            "<nc:trashbin-original-location/>",
            "<nc:trashbin-original-location>box/x.txt</nc:trashbin-original-location>",
        ),
        "404-location-with-a-child": trash_entry_xml("x.txt.d1", None).replace(
            "<nc:trashbin-original-location/>",
            "<nc:trashbin-original-location><d:href>box/x.txt</d:href>"
            "</nc:trashbin-original-location>",
        ),
        "404-size-with-text": folder.replace(
            "<d:getcontentlength/>", "<d:getcontentlength>5</d:getcontentlength>"
        ),
        "two-404-blocks": folder.replace(
            "</d:response>",
            f"<d:propstat><d:prop><nc:x/></d:prop><d:status>{GONE_LINE}</d:status>"
            "</d:propstat></d:response>",
        ),
        "two-200-blocks": good.replace(
            "</d:response>",
            f"<d:propstat><d:prop><nc:x>1</nc:x></d:prop><d:status>{OK_LINE}"
            "</d:status></d:propstat></d:response>",
        ),
        "props-split-over-two-200-blocks": good.replace(
            "<nc:trashbin-deletion-time>",
            f"</d:prop><d:status>{OK_LINE}</d:status></d:propstat><d:propstat>"
            "<d:prop><nc:trashbin-deletion-time>",
        ),
        "a-property-not-asked-for": good.replace(
            "<d:getcontentlength>1</d:getcontentlength>",
            "<d:getcontentlength>1</d:getcontentlength><d:getetag>&quot;a&quot;"
            "</d:getetag>",
        ),
        "size-left-out": good.replace("<d:getcontentlength>1</d:getcontentlength>", ""),
        "time-in-the-404": trash_entry_xml("x.txt.d1", "box/x.txt")
        .replace("<nc:trashbin-deletion-time>1</nc:trashbin-deletion-time>", "")
        .replace(
            "</d:response>",
            "<d:propstat><d:prop><nc:trashbin-deletion-time/></d:prop>"
            f"<d:status>{GONE_LINE}</d:status></d:propstat></d:response>",
        ),
    }


SHAPES_404 = _shapes_404()


def _bins() -> dict[str, str]:
    return {
        "bin-with-a-200": trash_bin_xml(OK_LINE),
        "bin-with-text-in-a-404": trash_bin_xml(
            props="<nc:trashbin-filename>x</nc:trashbin-filename>"
            "<nc:trashbin-original-location/><nc:trashbin-deletion-time/>"
            "<d:getcontentlength/>"
        ),
        "bin-missing-a-property": trash_bin_xml(
            props="<nc:trashbin-filename/><nc:trashbin-original-location/>"
            "<nc:trashbin-deletion-time/>"
        ),
        "bin-with-an-extra-property": trash_bin_xml(
            props="<nc:trashbin-filename/><nc:trashbin-original-location/>"
            "<nc:trashbin-deletion-time/><d:getcontentlength/><d:getetag/>"
        ),
        "bin-with-a-500": trash_bin_xml("HTTP/1.1 500 Internal Server Error"),
    }


BINS = _bins()


@pytest.mark.parametrize("row", SHAPES_404.values(), ids=SHAPES_404.keys())
async def test_a_misshaped_entry_refuses_the_first_listing(mocker, row):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    nc.raw_listing = lambda nc: trash_xml(row)

    with pytest.raises(FileTrashUnavailableError, match="could not be read clearly"):
        await _client(mocker, nc).move_to_trash("notes.txt")

    assert nc.deletes == []


@pytest.mark.parametrize("row", SHAPES_404.values(), ids=SHAPES_404.keys())
async def test_a_misshaped_entry_after_the_delete_confirms_nothing(mocker, row):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    nc.raw_listing = lambda nc: (
        trash_xml() if not nc.deletes else trash_xml(row, _good_rows(nc))
    )

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert result["recovery"] == "unreadable"
    assert result["entry_ids"] == []


@pytest.mark.parametrize("me", BINS.values(), ids=BINS.keys())
async def test_a_misshaped_bin_refuses_the_first_listing(mocker, me):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    nc.raw_listing = lambda nc: trash_xml(bin_row=me)

    with pytest.raises(FileTrashUnavailableError, match="could not be read clearly"):
        await _client(mocker, nc).move_to_trash("notes.txt")

    assert nc.deletes == []


@pytest.mark.parametrize("me", BINS.values(), ids=BINS.keys())
async def test_a_misshaped_bin_after_the_delete_confirms_nothing(mocker, me):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    nc.raw_listing = lambda nc: (
        trash_xml() if not nc.deletes else trash_xml(_good_rows(nc), bin_row=me)
    )

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert result["recovery"] == "unreadable"
    assert result["entry_ids"] == []


async def test_a_folder_s_empty_404_size_is_the_normal_case(mocker):
    nc = Nextcloud(
        {"": ROOT, "notes.txt": _file("9", "root")},
        {"y.d1": ("y", "box/y", 1, "<folder>")},
    )

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert result["recovery"] == "confirmed"
    assert b"<d:getcontentlength/>" in nc.listing()


async def test_a_nonempty_404_on_a_look_refuses_both(mocker):
    def with_404(href: str, node: dict[str, str]) -> bytes:
        return _look_xml(href, node).replace(
            b"</d:propstat></d:response>",
            b"</d:propstat><d:propstat><d:prop><nc:x>1</nc:x></d:prop><d:status>"
            + GONE_LINE.encode()
            + b"</d:status></d:propstat></d:response>",
        )

    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root"), "box": DIR})
    nc.raw_look = with_404
    client = _client(mocker, nc)

    with pytest.raises(FileTrashUnavailableError):
        await client.move_to_trash("notes.txt")
    with pytest.raises(MoveRefusedError):
        await client.guarded_move("notes.txt", "box/notes.txt")

    assert nc.deletes == []


# --- 5. XML as Sabre writes it, checked while parsing -------------------------


GOOD_LOOK = _look_xml(FILES + "notes.txt", _file("9", "x"))


def _xml_variants() -> dict[str, tuple[bytes, str | None]]:
    """(body, content type or None for Nextcloud's) Nextcloud 34 never sends."""
    g = GOOD_LOOK
    status = f"<d:status>{OK_LINE}</d:status>".encode()
    return {
        "utf16": (g.decode().encode("utf-16"), None),
        "utf16-no-bom": (g.decode().encode("utf-16-le"), None),
        "utf16-declared": (
            g.decode()
            .replace('<?xml version="1.0"?>', '<?xml version="1.0" encoding="UTF-16"?>')
            .encode("utf-16"),
            None,
        ),
        "latin1-declared": (
            g.replace(b'<?xml version="1.0"?>', b'<?xml version="1.0" encoding="ISO-8859-1"?>'),
            None,
        ),
        "utf8-bom": (b"\xef\xbb\xbf" + g, None),
        "standalone": (
            g.replace(b'<?xml version="1.0"?>', b'<?xml version="1.0" standalone="yes"?>'),
            None,
        ),
        "xml-1.1": (g.replace(b'version="1.0"', b'version="1.1"'), None),
        "doctype": (g.replace(b"?>\n", b"?>\n<!DOCTYPE d:multistatus>"), None),
        "entity": (
            g.replace(b"?>\n", b'?>\n<!DOCTYPE m [<!ENTITY o "dot">]>').replace(
                b"<oc:owner-id>dot<", b"<oc:owner-id>&o;<"
            ),
            None,
        ),
        "comment": (g.replace(b"<d:prop>", b"<d:prop><!-- x -->"), None),
        "cdata": (g.replace(b"<oc:owner-id>dot<", b"<oc:owner-id><![CDATA[dot]]><"), None),
        "pi-in-status": (g.replace(status, status.replace(b"OK<", b"OK<?x y?><")), None),
        "pi-top-level": (g.replace(b"?>\n", b"?>\n<?x y?>"), None),
        "attribute-on-a-value": (g.replace(b"<oc:fileid>", b'<oc:fileid x="1">'), None),
        "attribute-on-status": (g.replace(b"<d:status>", b'<d:status x="1">'), None),
        "namespace-on-an-inner-element": (
            g.replace(b"<d:response>", b'<d:response xmlns:x="urn:x">'), None
        ),
        "default-namespace": (
            g.replace(b"<d:multistatus ", b'<d:multistatus xmlns="DAV:" '), None
        ),
        "unknown-namespace": (
            g.replace(b"<d:multistatus ", b'<d:multistatus xmlns:x="urn:x" '), None
        ),
        "text-after-status": (g.replace(status, status + b"junk"), None),
        "text-before-prop": (g.replace(b"<d:propstat>", b"<d:propstat>junk"), None),
        "whitespace-between-elements": (g.replace(b"<d:propstat>", b"<d:propstat> "), None),
        "content-type-text-xml": (g, "text/xml; charset=utf-8"),
        "content-type-without-charset": (g, "application/xml"),
        "content-type-latin1": (g, "application/xml; charset=iso-8859-1"),
        "content-type-missing": (g, ""),
    }  # fmt: skip


XML_VARIANTS = _xml_variants()


def _answer(body: bytes, content_type: str | None) -> httpx2.Response:
    headers = xml_headers()
    if content_type is not None:
        headers["content-type"] = content_type
        if not content_type:
            del headers["content-type"]
    return httpx2.Response(
        207,
        content=body,
        headers=headers,
        request=httpx2.Request("PROPFIND", "http://nc" + FILES + "notes.txt"),
    )


def test_the_measured_answer_reads():
    found = WebDAVClient._parse_mount_props(_answer(GOOD_LOOK, None))

    assert found["owner"] == "dot"
    assert GOOD_LOOK.startswith(b'<?xml version="1.0"?>\n<d:multistatus xmlns:d=')


@pytest.mark.parametrize(
    ("body", "content_type"), XML_VARIANTS.values(), ids=XML_VARIANTS.keys()
)
def test_xml_nextcloud_does_not_write_is_refused(body, content_type):
    with pytest.raises(DavDescriptionError):
        _strict_multistatus(_answer(body, content_type))


@pytest.mark.parametrize(
    ("body", "content_type"), XML_VARIANTS.values(), ids=XML_VARIANTS.keys()
)
async def test_such_xml_refuses_move_and_trash(mocker, body, content_type):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "x"), "box": DIR})
    real = nc.__call__

    async def odd(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if request.method == "PROPFIND" and request.url.path.endswith("/notes.txt"):
            return _answer(body, content_type)
        return response

    http = httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(odd))
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    with pytest.raises(FileTrashUnavailableError):
        await client.move_to_trash("notes.txt")
    with pytest.raises(MoveRefusedError):
        await client.guarded_move("notes.txt", "box/notes.txt")

    assert nc.deletes == []
    assert not any(line.startswith("move") for line in nc.log)


@pytest.mark.parametrize(
    ("body", "content_type"), XML_VARIANTS.values(), ids=XML_VARIANTS.keys()
)
async def test_such_xml_in_the_trash_listing_refuses(mocker, body, content_type):
    # The same defect, carried over into a trash listing.
    listing = trash_xml(trash_entry_xml("x.txt.d1", "box/x.txt"))
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "x")})
    real = nc.__call__

    async def odd(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if request.method == "PROPFIND" and request.headers.get("Depth") == "1":
            return httpx2.Response(
                207,
                content=_listing_variant(listing, body),
                headers=_answer(b"", content_type).headers,
            )
        return response

    http = httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(odd))
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    with pytest.raises(FileTrashUnavailableError, match="could not be read clearly"):
        await client.move_to_trash("notes.txt")

    assert nc.deletes == []


def _listing_variant(listing: bytes, look_variant: bytes) -> bytes:
    """Carry the defect of a look variant over into a trash listing."""
    for name, (body, _) in XML_VARIANTS.items():
        if body == look_variant:
            break
    else:  # pragma: no cover
        raise AssertionError("unknown variant")
    if name.startswith("content-type"):
        return listing
    if name in ("utf16", "utf16-declared"):
        text = listing.decode()
        if name == "utf16-declared":
            text = text.replace(
                '<?xml version="1.0"?>', '<?xml version="1.0" encoding="UTF-16"?>'
            )
        return text.encode("utf-16")
    if name == "utf16-no-bom":
        return listing.decode().encode("utf-16-le")
    if name == "utf8-bom":
        return b"\xef\xbb\xbf" + listing
    # Every other defect is a byte-level replacement in the look; apply the
    # same replacement where the listing has the same spot, else add it in.
    swaps = {
        "latin1-declared": (b'<?xml version="1.0"?>', b'<?xml version="1.0" encoding="ISO-8859-1"?>'),
        "standalone": (b'<?xml version="1.0"?>', b'<?xml version="1.0" standalone="yes"?>'),
        "xml-1.1": (b'version="1.0"', b'version="1.1"'),
        "doctype": (b"?>\n", b"?>\n<!DOCTYPE d:multistatus>"),
        "entity": (b"?>\n", b'?>\n<!DOCTYPE m [<!ENTITY o "x.txt">]>'),
        "comment": (b"<d:prop>", b"<d:prop><!-- x -->"),
        "cdata": (b"<nc:trashbin-filename>x.txt<", b"<nc:trashbin-filename><![CDATA[x.txt]]><"),
        "pi-in-status": (b"200 OK<", b"200 OK<?x y?><"),
        "pi-top-level": (b"?>\n", b"?>\n<?x y?>"),
        "attribute-on-a-value": (b"<nc:trashbin-deletion-time>", b'<nc:trashbin-deletion-time x="1">'),
        "attribute-on-status": (b"<d:status>", b'<d:status x="1">'),
        "namespace-on-an-inner-element": (b"<d:response>", b'<d:response xmlns:x="urn:x">'),
        "default-namespace": (b"<d:multistatus ", b'<d:multistatus xmlns="DAV:" '),
        "unknown-namespace": (b"<d:multistatus ", b'<d:multistatus xmlns:x="urn:x" '),
        "text-after-status": (b"200 OK</d:status>", b"200 OK</d:status>junk"),
        "text-before-prop": (b"<d:propstat>", b"<d:propstat>junk"),
        "whitespace-between-elements": (b"<d:propstat>", b"<d:propstat> "),
    }  # fmt: skip
    old, new = swaps[name]
    assert old in listing, name
    changed = listing.replace(old, new, 1)
    if name == "entity":
        changed = changed.replace(
            b"<nc:trashbin-filename>x.txt<", b"<nc:trashbin-filename>&o;<"
        )
    return changed


@pytest.mark.parametrize(
    "name", ["Tom & Jerry.txt", "a <!b>.txt", "q \"x\" 'y'.txt"], ids=["amp", "lt", "quotes"]
)  # fmt: skip
async def test_escaped_characters_in_real_names_keep_working(mocker, name):
    nc = Nextcloud({"": ROOT, name: _file("9", "x")})

    def escaped(nc: Nextcloud) -> bytes:
        from xml.sax.saxutils import escape

        return trash_xml(
            *(
                trash_entry_xml(
                    entry_id,
                    escape(location),
                    filename=escape(filename),
                    deleted=str(second),
                    href=quote(entry_id),
                )
                for entry_id, (filename, location, second, _) in nc.bin.items()
            )
        )

    nc.raw_listing = escaped

    result = await _client(mocker, nc).move_to_trash(name)

    assert result["recovery"] == "confirmed"
    assert result["entry_ids"] == [f"{name}.d2"]


@pytest.mark.parametrize(
    ("owner", "readable"),
    [("o" * 64, True), ("o" * 65, False)],
    ids=["64-bytes", "65-bytes"],
)
async def test_owner_ids_are_at_most_64_bytes(mocker, owner, readable):
    shared = {**SHARED, "owner": owner, "payload": "s"}
    nc = Nextcloud(
        {"": ROOT, "tim": {**SHARE_ROOT, "owner": owner}, "tim/a.txt": shared,
         "tim/sub": {**SHARED_DIR, "owner": owner}}
    )  # fmt: skip
    client = _client(mocker, nc)

    if readable:
        assert (await client.move_to_trash("tim/a.txt"))["recovery"] == "confirmed"
        return
    with pytest.raises(FileTrashUnavailableError, match="no user id"):
        await client.move_to_trash("tim/a.txt")
    with pytest.raises(MoveRefusedError):
        await client.guarded_move("tim/a.txt", "tim/sub/a.txt")
    assert nc.deletes == []


# --- 6. the public trash listing keeps names exactly --------------------------


async def test_list_trash_keeps_spaces_in_names_and_locations(mocker):
    rows = {
        "notes.txt.d1": ("notes.txt", "box/notes.txt", 1, "plain"),
        " notes.txt.d2": (" notes.txt", "box/ notes.txt", 2, "lead"),
        "notes.txt .d3": ("notes.txt ", "box/notes.txt ", 3, "trail"),
    }
    nc = Nextcloud({"": ROOT}, rows)

    items = await _client(mocker, nc).list_trash()

    assert {
        (i["id"], i["trashbin_filename"], i["original_location"]) for i in items
    } == {
        ("notes.txt.d1", "notes.txt", "box/notes.txt"),
        (" notes.txt.d2", " notes.txt", "box/ notes.txt"),
        ("notes.txt .d3", "notes.txt ", "box/notes.txt "),
    }


async def test_list_trash_skips_an_id_that_is_not_utf8(mocker):
    nc = Nextcloud({"": ROOT})
    nc.raw_listing = lambda nc: trash_xml(
        trash_entry_xml("ok.txt.d1", "ok.txt"),
        trash_entry_xml("x.d1", "x", href="x%FF.d1"),
    )

    items = await _client(mocker, nc).list_trash()

    assert [i["id"] for i in items] == ["ok.txt.d1"]


# --- 7. what the tool and the model say ---------------------------------------


async def test_the_tool_text_tells_a_no_op_from_a_deletion_and_412s_apart(mocker):
    mcp = _server(mocker, mocker.MagicMock())
    configure_webdav_tools(mcp)
    tool = next(
        t for t in await mcp.list_tools() if t.name == "nc_webdav_move_to_trash"
    )
    text = " ".join((tool.description or "").split())

    assert "recovery absent: success is True, but nothing was deleted" in text
    assert "A 412 to a file (sent with its version as condition) is a refusal" in text
    assert "or a 412 to a folder" in text
    assert "one at a time" in text


def test_the_model_says_absent_is_a_no_op():
    description = MoveToTrashResponse.model_fields["recovery"].description or ""

    assert "absent: a successful no-op" in description
    assert "nothing was deleted" in description
    assert "a 412 to a folder" in description


async def test_the_unreadable_message_says_why(mocker, switch_on):  # noqa: F811
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "root")})
    nc.raw_listing = lambda nc: (
        trash_xml()
        if not nc.deletes
        else trash_xml(trash_entry_xml("notes.txt.d1", "notes.txt"))
    )
    mcp = _server(mocker, _client(mocker, nc))

    result = await mcp.call_tool("nc_webdav_move_to_trash", {"path": "notes.txt"})
    data = result[1] if isinstance(result, tuple) else result.structured_content

    assert data["success"] is False
    assert data["recovery"] == "unreadable"
    assert "does not agree with the delete" in data["message"]
    assert "Tell the user" in data["message"]
