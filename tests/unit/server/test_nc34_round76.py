"""Round 76 of the trash and overwrite guard (review of PR 460).

1. The floor for the next operation comes from a read that starts after the
   operation ended: Apache's Date is the start of the request, Nextcloud takes
   the trash entry's second later. Overwrites run the same checks as deletes.
2. A send without an answer blocks every later delete and overwrite of that
   user until a look shows it cannot land any more.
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


async def test_a_slow_overwrite_holds_the_next_delete_back(mocker):
    nc = Apache({**TWO, "new.txt": _file("50", "new")})
    nc.slow = {1}
    nc.raw_listing = _hidden
    client = _client(mocker, nc)

    copied = await client.copy_resource(
        "new.txt", "B/notes.txt", True, if_destination_match='"33aa"'
    )
    result = await client.move_to_trash("A/notes.txt")

    assert copied["status_code"] == 204
    assert result["recovery"] == "none"
    assert CLOCK.waits == [1]
    assert nc.lost == []
    assert _payloads(nc) == {"from A", "from B"}


@pytest.mark.parametrize("slow", [set(), {1}, {2}, {1, 2}], ids=str)
async def test_two_conditional_overwrites_of_one_name_keep_both(mocker, slow):
    # The review's pair: two files named notes.txt replaced one after the
    # other. Both replaced versions stay in the trash bin.
    nc = Apache({**TWO, "new.txt": _file("50", "new")})
    nc.slow = slow
    client = _client(mocker, nc)

    one = await client.copy_resource(
        "new.txt", "A/notes.txt", True, if_destination_match='"32aa"'
    )
    two = await client.copy_resource(
        "new.txt", "B/notes.txt", True, if_destination_match='"33aa"'
    )

    assert one["status_code"] == two["status_code"] == 204
    assert nc.lost == []
    assert _payloads(nc) == {"from A", "from B"}
    assert nc.files["A/notes.txt"]["payload"] == "new"
    assert nc.files["B/notes.txt"]["payload"] == "new"


async def test_an_overwrite_waits_for_a_same_name_entry_of_this_second(mocker):
    nc = Nextcloud(
        {**TWO, "new.txt": _file("50", "new")},
        {"notes.txt.d2": ("notes.txt", "box/notes.txt", 2, "box")},
    )

    await _client(mocker, nc).copy_resource(
        "new.txt", "A/notes.txt", True, if_destination_match='"32aa"'
    )

    assert CLOCK.waits == [1]
    assert nc.lost == []
    assert _payloads(nc) == {"box", "from A"}


async def test_an_overwrite_with_an_unreadable_bin_changes_nothing(mocker):
    nc = Nextcloud({**TWO, "new.txt": _file("50", "new")})
    twice = trash_entry_xml("notes.txt.d1", "notes.txt")
    nc.raw_listing = lambda nc: trash_xml(twice, twice)

    with pytest.raises(FileTrashUnavailableError) as refused:
        await _client(mocker, nc).copy_resource(
            "new.txt", "A/notes.txt", True, if_destination_match='"32aa"'
        )

    assert "A person can restore one of them" in str(refused.value)
    assert not any(line.startswith("copy") for line in nc.log)
    assert nc.files["A/notes.txt"]["payload"] == "from A"


async def test_an_overwrite_whose_destination_changes_in_the_wait_is_refused(mocker):
    nc = Nextcloud(
        {**TWO, "new.txt": _file("50", "new")},
        {"notes.txt.d2": ("notes.txt", "box/notes.txt", 2, "box")},
    )

    def replaced(nc: Nextcloud, name: str, number: int) -> None:
        if name == "A/notes.txt" and number == 2:
            nc.files[name] = _file("777", "someone else's")

    nc.look_hook = replaced

    with pytest.raises(FileTrashUnavailableError, match="changed while"):
        await _client(mocker, nc).copy_resource("new.txt", "A/notes.txt", True)

    assert not any(line.startswith("copy") for line in nc.log)


async def test_the_copy_tool_reports_an_overwrite_refusal(mocker, switch_on):  # noqa: F811
    nc = Nextcloud({**TWO, "new.txt": _file("50", "new")})
    nc.raw_listing = lambda nc: b"not xml"
    mcp = _server(mocker, _client(mocker, nc))
    mocker.patch(
        "nextcloud_mcp_server.server.webdav._access_policy",
        mocker.AsyncMock(return_value=mocker.MagicMock(is_excluded=lambda p: False)),
    )

    with pytest.raises(Exception, match="Refused: this account's trash bin"):
        await mcp.call_tool(
            "nc_webdav_copy_resource",
            {
                "source_path": "new.txt",
                "destination_path": "A/notes.txt",
                "overwrite": True,
                "if_destination_match": '"32aa"',
            },
        )

    assert not any(line.startswith("copy") for line in nc.log)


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
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.copy_resource("A/notes.txt", "B/notes.txt", True)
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
    nc = Apache({"": ROOT, "box": {**DIR, "id": "40"}, "x.txt": _file("41", "x")})
    nc.lose = {1}
    client = _client(mocker, nc)
    await client.move_to_trash("box")

    # Edited, it is still a folder there: a late DELETE (no condition) would
    # take it, so nothing else goes out.
    nc.files["box"]["etag"] = "&quot;ed17ed&quot;"
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("x.txt")

    nc.land("box")
    result = await client.move_to_trash("x.txt")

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
    await other._settle_pending(_trash_state())
    assert set(_trash_state().pending) == {"dot"}


async def test_a_lost_overwrite_is_unclear_and_blocks_until_clear(mocker):
    nc = Apache({**TWO, "new.txt": _file("50", "new")})
    nc.lose = {1}
    client = _client(mocker, nc)

    result = await client.copy_resource(
        "new.txt", "A/notes.txt", True, if_destination_match='"32aa"'
    )

    assert result["unclear"] is True
    assert "may still be carried out" in result["message"]
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("B/notes.txt")

    nc.land("A/notes.txt")
    assert (await client.move_to_trash("B/notes.txt"))["recovery"] == "confirmed"
    assert nc.lost == []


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
    entry = {"id": "x.md.d1", "original_location": "x.md", "filename": "x.md"}
    webdav = mocker.MagicMock()
    webdav.list_trash = mocker.AsyncMock(return_value=[entry, dict(entry)])
    webdav.restore_from_trash = mocker.AsyncMock()
    mcp = _server(mocker, webdav)

    with pytest.raises(Exception, match="more than one trash entry") as refused:
        await mcp.call_tool("nc_webdav_restore_from_trash", {"entry_id": "x.md.d1"})

    assert "Deleted files" in str(refused.value)
    assert "permanently" not in str(refused.value)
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


async def test_an_overwrite_after_a_delete_of_unclear_time_waits(mocker):
    # The listing after the delete has no real Date, and the bin shows
    # nothing (an owner's bin): the overwrite takes the second of its own
    # first listing as the floor, so it cannot land in the delete's second.
    nc = Apache({**TWO, "new.txt": _file("50", "new")})
    nc.raw_listing = _hidden
    real = nc.__call__
    bad: list[int] = []

    async def impossible(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if nc.log[-1] == "listing" and nc.ops == 1 and not bad:
            bad.append(1)
            headers = {**response.headers, "date": "Mon, 31 Feb 2026 10:00:00 GMT"}
            return httpx2.Response(207, content=response.content, headers=headers)
        return response

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(impossible)
    )
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    assert (await client.move_to_trash("A/notes.txt"))["recovery"] == "unreadable"
    await client.copy_resource(
        "new.txt", "B/notes.txt", True, if_destination_match='"33aa"'
    )

    assert CLOCK.waits == [1]
    assert nc.lost == []
    assert _payloads(nc) == {"from A", "from B"}


async def test_an_overwrite_long_past_does_not_slow_the_next_delete(mocker):
    # The look after the copy fixes its second, so a delete a second later
    # need not wait (without it, the next call would wait for safety).
    nc = Nextcloud({**OTHER_NAMES})
    client = _client(mocker, nc)

    await client.copy_resource(
        "new.txt", "B/y.txt", True, if_destination_match='"35aa"'
    )
    CLOCK.now += 1
    result = await client.move_to_trash("A/x.txt")

    assert result["recovery"] == "confirmed"
    assert CLOCK.waits == []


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


async def test_a_5xx_to_an_overwrite_is_unclear_and_holds_back(mocker):
    nc = Nextcloud({**TWO, "new.txt": _file("50", "new")})
    real = nc.__call__

    async def gateway(request: httpx2.Request) -> httpx2.Response:
        if request.method == "COPY":
            nc.log.append("copy (504)")
            return httpx2.Response(504)
        return await real(request)

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(gateway)
    )
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()

    result = await client.copy_resource(
        "new.txt", "A/notes.txt", True, if_destination_match='"32aa"'
    )

    assert result["unclear"] is True
    assert "may still be carried out" in result["message"]
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("B/notes.txt")
