"""Round 76 of the trash guard (review of PR 460).

1. The floor for the next delete comes from a read that starts after the
   delete ended: Apache's Date is the start of the request, Nextcloud takes
   the trash entry's second later.
2. A send without an answer blocks every later delete of that user that could
   get the same trash name, until a look shows it cannot land any more.
   With the switch on, a copy never replaces anything (28 Dec decision).
3. What the first look showed holds for the whole call, waits included.
4. Confirmation keeps each row's kind and size and needs every old row.
6. Hrefs with control characters or broken escapes, and empty property
   blocks, are not Nextcloud's.
7. A restore by an id that names two entries is refused.
8. A long own file name, as Nextcloud lists it without its row.
"""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from nextcloud_client.webdav import (
    FileTrashUnavailableError,
    WebDAVClient,
    _nc_trash_filename,
    _trash_state,
)

from tests.unit._nc34_answers import (  # noqa: F401
    CLOCK,
    GONE_LINE,
    OK_LINE,
    server_clock,
    trash_entry_xml,
    trash_xml,
)
from tests.unit.server.test_nc34_allowlist import (
    DIR,
    _server,
    switch_on,  # noqa: F401
)
from tests.unit.server.test_nc34_round75 import (
    OTHER_NAMES,
    ROOT,
    TWO,
    Nextcloud,
    _client,
    _file,
    _payloads,
)

pytestmark = pytest.mark.unit


class Apache(Nextcloud):
    """Nextcloud behind Apache: a DELETE's or COPY's Date is its start.

    The operations numbered in ``slow`` (counted together, from 1) take long
    enough that Nextcloud files the trash entry one second after the Date.
    ``lose`` numbers operations whose answer never arrives; they are carried
    out only when the test calls :meth:`land`.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.slow: set[int] = set()
        self.lose: set[int] = set()
        self.ops = 0
        self.unanswered: list[str] = []

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.method not in ("DELETE", "COPY"):
            return await super().__call__(request)
        self.ops += 1
        started = CLOCK.date()
        if self.ops in self.lose:
            self.log.append(f"{request.method.lower()} (no answer)")
            self.unanswered.append(request.url.path)
            raise httpx2.ReadTimeout("no answer", request=request)
        if self.ops in self.slow:
            CLOCK.now += 1
        response = await super().__call__(request)
        return httpx2.Response(response.status_code, headers={"date": started})

    def land(self, name: str) -> None:
        """An unanswered DELETE of ``name`` is carried out now."""
        self._to_trash(name)


def _hidden(nc: Nextcloud) -> bytes:
    # The entries go to a bin this account cannot list (an owner's, behind a
    # share): only the floor of this process stands between two deletes.
    return trash_xml()


# --- 1. the floor comes from a read after the operation -----------------------


async def test_a_slow_delete_holds_the_next_one_back_past_its_entry(mocker):
    nc = Apache(TWO)
    nc.slow = {1}
    nc.raw_listing = _hidden
    client = _client(mocker, nc)

    one = await client.move_to_trash("A/notes.txt")
    two = await client.move_to_trash("B/notes.txt")

    # The first DELETE's Date said 2, its entry is of second 3. The listing
    # after it started at 3, so the second delete waited for 4.
    assert one["recovery"] == "none"
    assert two["recovery"] == "none"
    assert CLOCK.waits == [1]
    assert nc.lost == []
    assert _payloads(nc) == {"from A", "from B"}
    assert _trash_state().floor == 4


async def test_without_the_read_after_the_second_delete_would_collide(mocker):
    # The model is honest: with the DELETE's Date as the floor (2), the
    # second delete goes out at 3 and replaces the first entry.
    nc = Apache(TWO)
    nc.slow = {1}
    http = httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(nc))

    first = await http.request("DELETE", "/remote.php/dav/files/dot/A/notes.txt")
    assert first.headers["date"].endswith("00:00:02 GMT")
    await http.request("DELETE", "/remote.php/dav/files/dot/B/notes.txt")

    assert nc.lost == ["from A"]


# --- 2. a send without an answer ----------------------------------------------


async def test_a_lost_delete_blocks_until_it_lands_late(mocker):
    nc = Apache(TWO)
    nc.lose = {1}
    client = _client(mocker, nc)

    one = await client.move_to_trash("A/notes.txt")
    assert one["recovery"] == "unclear_delete"
    assert "may still be carried out" in one["detail"]

    for path in ("B/notes.txt", "A/notes.txt"):
        with pytest.raises(FileTrashUnavailableError) as held:
            await client.move_to_trash(path)
        assert "got no answer" in str(held.value)
        assert "Deleted files" in str(held.value)
        assert "restart" in str(held.value)
    assert nc.ops == 1

    nc.land("A/notes.txt")  # Nextcloud carries it out after all
    two = await client.move_to_trash("B/notes.txt")

    assert two["recovery"] == "confirmed"
    assert CLOCK.waits == [1]
    assert nc.lost == []
    assert _payloads(nc) == {"from A", "from B"}


async def test_a_lost_delete_of_a_file_clears_once_the_file_is_another_version(
    mocker,
):
    nc = Apache(TWO)
    nc.lose = {1}
    client = _client(mocker, nc)
    await client.move_to_trash("A/notes.txt")

    # A person edited it: a late arrival fails on its If-Match.
    nc.files["A/notes.txt"]["etag"] = "&quot;ed17ed&quot;"
    result = await client.move_to_trash("B/notes.txt")

    assert result["recovery"] == "confirmed"


async def test_a_lost_delete_of_a_folder_clears_only_once_it_is_gone(mocker):
    nc = Apache(
        {"": ROOT, "box": {**DIR, "id": "40", "payload": "<folder>"},
         "A": {**DIR, "id": "30"}, "A/box": {**DIR, "id": "41", "payload": "<folder>"}}
    )  # fmt: skip
    nc.lose = {1}
    client = _client(mocker, nc)
    await client.move_to_trash("box")

    # Edited, it is still a folder there: a late DELETE (no condition) would
    # take it, so nothing of that name goes out.
    nc.files["box"]["etag"] = "&quot;ed17ed&quot;"
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("A/box")

    nc.land("box")
    result = await client.move_to_trash("A/box")

    assert result["recovery"] == "confirmed"


async def test_a_pending_delete_of_one_user_does_not_hold_another_user(mocker):
    nc = Apache(TWO)
    nc.lose = {1}
    await _client(mocker, nc).move_to_trash("A/notes.txt")

    other: Any = WebDAVClient(
        httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(nc)),
        "someone",
    )
    other._ensure_principal_id = mocker.AsyncMock()

    assert set(_trash_state().pending) == {"dot"}
    # Its look would be in someone's own files: it neither clears dot's
    # marker nor is held by it.
    await other._settle_pending(_trash_state(), "notes.txt")
    assert set(_trash_state().pending) == {"dot"}


async def test_a_request_that_never_left_is_a_refusal_and_holds_nothing(mocker):
    nc = Nextcloud(TWO)
    real = nc.__call__

    async def unreachable(request: httpx2.Request) -> httpx2.Response:
        if request.method == "DELETE" and not nc.deletes:
            nc.log.append("delete (not sent)")
            raise httpx2.ConnectError("refused", request=request)
        return await real(request)

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(unreachable)
    )
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    with pytest.raises(FileTrashUnavailableError, match="nothing was sent"):
        await client.move_to_trash("A/notes.txt")
    assert _trash_state().pending == {}
    assert (await client.move_to_trash("A/notes.txt"))["recovery"] == "confirmed"


@pytest.mark.parametrize(
    "date", ["Mon, 31 Feb 2026 10:00:00 GMT", "Thu, 01 Jan 99999 00:00:02 GMT"]
)
async def test_an_impossible_date_on_a_look_is_no_clear_time(mocker, date):
    nc = Nextcloud(TWO)
    real = nc.__call__

    async def impossible(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if request.method == "PROPFIND" and "/files/" in str(request.url):
            headers = {**response.headers, "date": date}
            return httpx2.Response(
                response.status_code, content=response.content, headers=headers
            )
        return response

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(impossible)
    )
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    with pytest.raises(FileTrashUnavailableError, match="no clear server time"):
        await client.move_to_trash("A/notes.txt")
    assert nc.deletes == []


async def test_an_impossible_date_after_the_delete_leaves_the_time_unclear(mocker):
    nc = Nextcloud(OTHER_NAMES)
    real = nc.__call__

    bad: list[int] = []

    async def impossible(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if nc.log[-1] == "listing" and len(nc.deletes) == 1 and not bad:
            bad.append(1)
            headers = {**response.headers, "date": "Mon, 31 Feb 2026 10:00:00 GMT"}
            return httpx2.Response(207, content=response.content, headers=headers)
        return response

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(impossible)
    )
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    one = await client.move_to_trash("A/x.txt")
    assert one["recovery"] == "unreadable"
    assert _trash_state().time_unclear

    nc_impossible_done = len(nc.deletes)
    two = await client.move_to_trash("B/y.txt")

    # The next delete took the second of its first listing as the floor.
    assert nc_impossible_done == 1
    assert two["recovery"] == "confirmed"
    assert CLOCK.waits == [1]


# --- 3. what the first look showed holds for the whole call -------------------


SAME_SECOND = {"notes.txt.d2": ("notes.txt", "box/notes.txt", 2, "box")}


@pytest.mark.parametrize(
    "later",
    [_file("777", "another file"), {**DIR, "id": "778", "payload": "<folder>"}],
    ids=["another-file", "a-folder"],
)
async def test_a_target_replaced_during_the_wait_is_not_deleted(mocker, later):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "mine")}, SAME_SECOND)

    def replaced(nc: Nextcloud, name: str, number: int) -> None:
        if number == 3:
            nc.files[name] = dict(later)

    nc.look_hook = replaced

    with pytest.raises(FileTrashUnavailableError, match="changed while it was"):
        await _client(mocker, nc).move_to_trash("notes.txt")

    assert CLOCK.waits == [1]
    assert nc.deletes == []


async def test_a_folder_edited_during_the_wait_is_not_deleted(mocker):
    nc = Nextcloud(
        {"": ROOT, "box": {**DIR, "id": "40"}},
        {"box.d2": ("box", "old/box", 2, "<folder>")},
    )

    def edited(nc: Nextcloud, name: str, number: int) -> None:
        if number == 3:
            nc.files[name]["etag"] = "&quot;ed17ed&quot;"

    nc.look_hook = edited

    with pytest.raises(FileTrashUnavailableError, match="changed while it was"):
        await _client(mocker, nc).move_to_trash("box")

    assert nc.deletes == []


# --- 4. confirmation ------------------------------------------------------------


async def test_a_file_delete_matched_by_a_folder_entry_is_not_confirmed(mocker):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "mine")})

    def as_folder(nc: Nextcloud) -> None:
        if nc.deletes:
            name, location, second, _ = nc.bin["notes.txt.d2"]
            nc.bin["notes.txt.d2"] = (name, location, second, "<folder>")

    nc.on_listing = as_folder

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert result["recovery"] == "unreadable"
    assert "kind" in result["detail"]


OLD = {"old.txt.d1": ("old.txt", "old.txt", 1, "old")}


async def test_an_old_entry_gone_meanwhile_leaves_it_unconfirmed(mocker, switch_on):  # noqa: F811
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "mine")}, OLD)

    def expired(nc: Nextcloud) -> None:
        if nc.deletes:
            nc.bin.pop("old.txt.d1", None)

    nc.on_listing = expired
    mcp = _server(mocker, _client(mocker, nc))

    result = await mcp.call_tool("nc_webdav_move_to_trash", {"path": "notes.txt"})
    data = result[1] if isinstance(result, tuple) else result.structured_content

    assert data["recovery"] == "unreadable"
    assert data["success"] is False
    assert "changed meanwhile" in data["message"]
    assert "Deleted files" in data["message"]
    # Nothing says the file itself is lost.
    assert "permanently" not in data["message"]


async def test_an_old_entry_that_changes_kind_leaves_it_unconfirmed(mocker):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "mine")}, OLD)

    def changed(nc: Nextcloud) -> None:
        if nc.deletes:
            nc.bin["old.txt.d1"] = ("old.txt", "old.txt", 1, "<folder>")

    nc.on_listing = changed

    result = await _client(mocker, nc).move_to_trash("notes.txt")

    assert result["recovery"] == "unreadable"
    assert "changed during the delete" in result["detail"]


# --- 6. hrefs and property blocks ----------------------------------------------


@pytest.mark.parametrize(
    "href",
    ["notes&#9;.txt.d1", "notes&#10;.txt.d1", "notes%zz.txt.d1", "notes%4.txt.d1"],
    ids=["tab", "newline", "bad-escape", "short-escape"],
)
async def test_a_bin_entry_with_a_broken_href_refuses_the_delete(mocker, href):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "mine")})
    nc.raw_listing = lambda nc: trash_xml(
        trash_entry_xml("notes.txt.d1", "notes.txt", href=href)
    )

    with pytest.raises(FileTrashUnavailableError, match="broken escape"):
        await _client(mocker, nc).move_to_trash("notes.txt")

    assert nc.deletes == []


@pytest.mark.parametrize("status", [OK_LINE, GONE_LINE])
async def test_an_empty_block_of_properties_refuses_the_delete(mocker, status):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "mine")})
    empty = f"<d:propstat><d:prop></d:prop><d:status>{status}</d:status></d:propstat>"
    row = trash_entry_xml("old.txt.d1", "old.txt").replace(
        "</d:response>", empty + "</d:response>"
    )
    nc.raw_listing = lambda nc: trash_xml(row)

    with pytest.raises(FileTrashUnavailableError, match="block of properties"):
        await _client(mocker, nc).move_to_trash("notes.txt")

    assert nc.deletes == []


async def test_list_trash_skips_an_entry_with_a_broken_href(mocker):
    nc = Nextcloud({"": ROOT})
    nc.raw_listing = lambda nc: trash_xml(
        trash_entry_xml("bad.txt.d1", "bad.txt", href="bad%zz.txt.d1"),
        trash_entry_xml("good.txt.d1", "good.txt"),
    )

    items = await _client(mocker, nc).list_trash()

    assert [item["id"] for item in items] == ["good.txt.d1"]


# --- 7. restore and what a person is told ---------------------------------------


async def test_a_restore_by_an_id_of_two_entries_sends_nothing(mocker, switch_on):  # noqa: F811
    # The bin lists x.md.d1 twice: the strict reading refuses the listing.
    nc = Nextcloud({"": ROOT})
    row = trash_entry_xml("x.md.d1", "x.md", filename="x.md", deleted="1")
    nc.raw_listing = lambda nc: trash_xml(row, row)
    webdav = _client(mocker, nc)
    webdav.restore_from_trash = mocker.AsyncMock()
    mcp = _server(mocker, webdav)

    with pytest.raises(Exception, match="more than one trash entry") as refused:
        await mcp.call_tool("nc_webdav_restore_from_trash", {"entry_id": "x.md.d1"})

    assert "A person has to look at Deleted files" in str(refused.value)
    assert "Nothing needs to be deleted for good" in str(refused.value)
    assert "restore the right one" not in str(refused.value)
    webdav.restore_from_trash.assert_not_called()


async def test_only_a_duplicate_id_gets_the_duplicate_advice(mocker):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "mine")})
    nc.raw_listing = lambda nc: b"<not a listing"

    with pytest.raises(FileTrashUnavailableError) as refused:
        await _client(mocker, nc).move_to_trash("notes.txt")

    text = str(refused.value)
    assert "a person should look at Deleted files" in text
    assert "restore one of them" not in text
    for advice in ("permanently", "for good", "empty"):
        assert advice not in text.lower()


# --- 8. a long own file name, as listed without its row ------------------------


async def test_a_long_own_name_listed_by_its_bare_name_is_not_confirmed(mocker):
    long = "L" * 246 + ".txt"
    nc = Nextcloud(
        {"": ROOT, "Box": {**DIR, "id": "42"}, f"Box/{long}": _file("9", "x")}
    )
    # LegacyTrashBackend without the files_trash row: the name is the stored
    # one (shortened with the deletion time), the location that bare name.
    nc.raw_listing = lambda nc: trash_xml(
        *(
            trash_entry_xml(
                entry_id,
                entry_id.rsplit(".d", 1)[0],
                filename=entry_id.rsplit(".d", 1)[0],
                deleted=str(second),
            )
            for entry_id, (_, _, second, _) in nc.bin.items()
        )
    )

    result = await _client(mocker, nc).move_to_trash(f"Box/{long}")

    short = _nc_trash_filename(long, 2)
    assert short != f"{long}.d2"
    assert list(nc.bin) == [short]
    assert result["recovery"] == "none"
    assert result["entry_ids"] == []


@pytest.mark.parametrize("status", [500, 502, 504])
async def test_a_5xx_to_a_delete_holds_back_like_no_answer(mocker, status):
    # A gateway gave up waiting; Nextcloud carries the DELETE out afterwards.
    nc = Nextcloud(TWO)
    nc.delete_status = status
    client = _client(mocker, nc)

    one = await client.move_to_trash("A/notes.txt")
    nc.delete_status = 204
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("B/notes.txt")
    nc._to_trash("A/notes.txt")
    two = await client.move_to_trash("B/notes.txt")

    assert one["recovery"] == "unclear_delete"
    assert two["recovery"] == "confirmed"
    assert nc.lost == []


async def test_a_4xx_to_a_delete_holds_nothing_back(mocker):
    nc = Nextcloud(TWO)
    nc.delete_status = 423
    client = _client(mocker, nc)

    one = await client.move_to_trash("A/notes.txt")
    nc.delete_status = 204

    assert one["recovery"] == "unclear_delete"
    assert (await client.move_to_trash("B/notes.txt"))["recovery"] == "confirmed"


async def test_a_lost_delete_holds_back_only_its_own_trash_name(mocker):
    # Different names cannot displace each other in the trash bin.
    nc = Apache(OTHER_NAMES)
    nc.lose = {1}
    client = _client(mocker, nc)

    await client.move_to_trash("A/x.txt")
    result = await client.move_to_trash("B/y.txt")

    assert result["recovery"] == "confirmed"
    assert set(_trash_state().pending) == {"dot"}


async def test_a_lost_delete_holds_back_a_name_shortened_to_the_same(mocker):
    first = "a" * 130 + "M" + "b" * 130 + ".txt"
    second = "a" * 130 + "N" + "b" * 130 + ".txt"
    nc = Apache(
        {"": ROOT, "A": {**DIR, "id": "30"}, f"A/{first}": _file("60", "first"),
         second: _file("61", "second")}
    )  # fmt: skip
    nc.lose = {1}
    client = _client(mocker, nc)

    await client.move_to_trash(f"A/{first}")
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash(second)

    assert nc.ops == 1


async def test_once_cleared_by_absence_the_time_counts_as_unclear(mocker):
    # The file can be gone before its trash entry is written: the next
    # delete waits past the second of a fresh trash listing.
    nc = Apache(TWO)
    nc.lose = {1}
    nc.raw_listing = _hidden
    client = _client(mocker, nc)
    await client.move_to_trash("A/notes.txt")
    nc.land("A/notes.txt")

    result = await client.move_to_trash("B/notes.txt")

    assert result["recovery"] == "none"
    assert CLOCK.waits == [1]
    assert nc.lost == []


async def test_a_copy_onto_a_name_taken_at_the_last_moment_replaces_nothing(
    mocker,
    switch_on,  # noqa: F811
):
    # Free when the agent looked, taken when the COPY arrives: sent with
    # Overwrite: F, Nextcloud answers 412 and keeps the file.
    nc = Nextcloud({**TWO, "new.txt": _file("50", "new")})
    real = nc.__call__
    sent: list[str] = []

    async def spy(request: httpx2.Request) -> httpx2.Response:
        if request.method == "COPY":
            sent.append(request.headers["Overwrite"])
            nc.files["fresh.txt"] = _file("70", "someone else's")
        return await real(request)

    http = httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(spy))
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()
    mcp = _server(mocker, client)
    mocker.patch(
        "nextcloud_mcp_server.server.webdav._access_policy",
        mocker.AsyncMock(return_value=mocker.MagicMock(is_excluded=lambda p: False)),
    )

    result = await mcp.call_tool(
        "nc_webdav_copy_resource",
        {"source_path": "new.txt", "destination_path": "fresh.txt"},
    )
    data = result[1] if isinstance(result, tuple) else result.structured_content

    assert sent == ["F"]
    assert data["success"] is False
    assert data["status_code"] == 412
    assert data["message"].startswith("A file with that name is already there.")
    assert nc.files["fresh.txt"]["payload"] == "someone else's"


@pytest.mark.parametrize(
    "arguments",
    [{"overwrite": True}, {"overwrite": True, "if_destination_match": '"32aa"'}],
    ids=["unconditional", "conditional"],
)
@pytest.mark.parametrize("destination", ["A/notes.txt", "A"], ids=["file", "folder"])
async def test_the_copy_tool_never_replaces_with_the_switch_on(
    mocker,
    switch_on,  # noqa: F811
    arguments,
    destination,
):
    nc = Nextcloud({**TWO, "new.txt": _file("50", "new")})
    mcp = _server(mocker, _client(mocker, nc))

    with pytest.raises(Exception) as refused:
        await mcp.call_tool(
            "nc_webdav_copy_resource",
            {"source_path": "new.txt", "destination_path": destination, **arguments},
        )

    assert (
        "nc_webdav_copy_resource: refused on this server because "
        "MCP_DISABLE_DESTRUCTIVE_TOOLS is set. a copy may not replace anything at "
        "the destination." in str(refused.value)
    )
    assert nc.log == []


async def test_a_duplicate_id_asks_a_person_to_look_and_never_to_delete(mocker):
    nc = Nextcloud({"": ROOT, "notes.txt": _file("9", "mine")})
    twice = trash_entry_xml("old.txt.d1", "old.txt")
    nc.raw_listing = lambda nc: trash_xml(twice, twice)

    with pytest.raises(FileTrashUnavailableError) as refused:
        await _client(mocker, nc).move_to_trash("notes.txt")

    text = str(refused.value)
    assert "A person has to look at Deleted files" in text
    assert "Nothing needs to be deleted for good" in text
    assert "may stay until Nextcloud's trash retention removes them" in text
    assert "restore one" not in text
    assert nc.deletes == []
