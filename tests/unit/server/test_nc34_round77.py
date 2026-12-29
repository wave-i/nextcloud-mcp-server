"""Round 77 (review of 60f3c36d): late deletes, unclear answers, two writers.

1. A delete without a clear answer holds back its trash name while it could
   still land: for a file while the path holds the same ETag (the file id
   does not count, If-Match compares the ETag only), for a folder while it is
   there. The last look before another DELETE of that name checks it again,
   and the note goes only once such a DELETE went out and was answered.
2. Only a 204 to a DELETE is done and only a 4xx is "not carried out": a 202
   (or any other answer) is held like no answer.
3. With the switch on, only a 201 to a COPY is a new copy.
4. With the switch on, copies and moves take turns, and the destination of
   one without a clear answer is refused (also inside or above it) until a
   look shows something there.
5. A restore reads the trash listing as strictly as a delete does.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import unquote

import anyio
import httpx2
import pytest
from nextcloud_client.webdav import (
    FileTrashUnavailableError,
    _Pending,
    _trash_key,
    _trash_state,
)

from tests.unit._nc34_answers import (  # noqa: F401
    TRASH,
    server_clock,
    trash_entry_xml,
    trash_xml,
)
from tests.unit.server.test_nc34_allowlist import (
    _server,
    switch_on,  # noqa: F401
)
from tests.unit.server.test_nc34_round75 import FILES, Nextcloud, _client
from tests.unit.server.test_nc34_round76 import Apache
from tests.unit.server.test_nc34_round76c import NAMES, _copy, _copy_server

pytestmark = pytest.mark.unit

X = _trash_key("x.txt")
OTHER_TAG = "&quot;40bb&quot;"
SAME_TAG = "&quot;40aa&quot;"


def _notes() -> list[_Pending]:
    return _trash_state().pending.get("dot", {}).get(X, [])


async def _lose_a(mocker) -> tuple[Apache, Any]:
    nc = Apache(NAMES)
    nc.lose = {1}
    client = _client(mocker, nc)
    assert (await client.move_to_trash("A/x.txt"))["recovery"] == "unclear_delete"
    assert _notes() == [_Pending("A/x.txt", '"40aa"', True)]
    return nc, client


# --- 1. what keeps a lost delete able to land ----------------------------------


async def test_another_file_id_with_the_same_etag_still_holds_the_name(mocker):
    nc, client = await _lose_a(mocker)
    # Another file at the path, with the old ETag: If-Match would let the
    # late DELETE through.
    nc.files["A/x.txt"] = {**nc.files["A/x.txt"], "id": "99"}

    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("D/x.txt")

    assert nc.deletes == ["delete (no answer)"]
    assert len(_notes()) == 1


@pytest.mark.parametrize("meanwhile", ["absent", "other-tag"])
async def test_a_that_comes_back_during_the_wait_refuses_at_the_last_look(
    mocker, meanwhile
):
    nc, client = await _lose_a(mocker)
    saved = dict(nc.files["A/x.txt"])
    if meanwhile == "absent":
        del nc.files["A/x.txt"]
    else:
        nc.files["A/x.txt"]["etag"] = OTHER_TAG

    def back(nc: Nextcloud, name: str, count: int) -> None:
        # The first look at D/x.txt after the wait for a later second.
        if name == "D/x.txt" and count == 3:
            nc.files["A/x.txt"] = saved

    nc.look_hook = back

    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("D/x.txt")

    assert nc.looks["D/x.txt"] >= 3
    assert nc.deletes == ["delete (no answer)"]
    assert len(_notes()) == 1


async def test_a_call_for_a_missing_file_of_that_name_keeps_the_note(mocker):
    nc, client = await _lose_a(mocker)
    saved = nc.files.pop("A/x.txt")

    assert (await client.move_to_trash("C/x.txt"))["recovery"] == "absent"
    assert len(_notes()) == 1

    nc.files["A/x.txt"] = saved
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("D/x.txt")
    assert nc.deletes == ["delete (no answer)"]


async def test_the_note_goes_once_a_delete_of_the_name_was_answered(mocker):
    nc, client = await _lose_a(mocker)
    nc.files["A/x.txt"]["etag"] = OTHER_TAG

    assert (await client.move_to_trash("D/x.txt"))["recovery"] == "confirmed"

    assert _trash_state().pending == {}


async def test_a_delete_without_an_answer_keeps_the_earlier_note(mocker):
    nc, client = await _lose_a(mocker)
    nc.lose = {2}
    saved = nc.files.pop("A/x.txt")

    # Unknown whether it went out: the note for A stays beside its own.
    assert (await client.move_to_trash("D/x.txt"))["recovery"] == "unclear_delete"
    assert [note.path for note in _notes()] == ["A/x.txt", "D/x.txt"]

    nc.files["A/x.txt"] = saved
    del nc.files["D/x.txt"]
    nc.files["B/x.txt"] = {**saved, "id": "77", "etag": "&quot;77&quot;"}
    with pytest.raises(FileTrashUnavailableError, match="'A/x.txt' is gone"):
        await client.move_to_trash("B/x.txt")


async def test_a_delete_of_the_same_path_is_its_own_last_look(mocker):
    nc, client = await _lose_a(mocker)
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("A/x.txt")

    nc.files["A/x.txt"]["etag"] = OTHER_TAG
    assert (await client.move_to_trash("A/x.txt"))["recovery"] == "confirmed"
    assert _trash_state().pending == {}


async def test_a_lost_folder_delete_holds_while_the_folder_is_there(mocker):
    nc = Apache(NAMES)
    nc.lose = {1}
    client = _client(mocker, nc)
    assert (await client.move_to_trash("A"))["recovery"] == "unclear_delete"
    # Another folder of that name, another id and ETag: still deleted by a
    # late arrival, which carries no condition.
    nc.files["A"] = {**nc.files["A"], "id": "98", "etag": OTHER_TAG}

    with pytest.raises(FileTrashUnavailableError, match="'A' is gone\\. "):
        await client.move_to_trash("A")


# --- 2. which answers to a DELETE leave it open ---------------------------------


@pytest.mark.parametrize("status", [200, 202, 302])
async def test_an_answer_other_than_204_or_4xx_is_held_like_no_answer(
    mocker, caplog, status
):
    nc = Nextcloud(NAMES)
    nc.delete_status = status
    client = _client(mocker, nc)

    with caplog.at_level(logging.WARNING):
        result = await client.move_to_trash("A/x.txt")
    nc.delete_status = 204

    assert result["recovery"] == "unclear_delete"
    assert result["status_code"] == status
    assert "may still be carried out" in result["detail"]
    assert "unclear whether anything was deleted" in caplog.text
    assert _notes() == [_Pending("A/x.txt", '"40aa"', True)]
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("D/x.txt")
    assert (await client.move_to_trash("C/z.txt"))["recovery"] == "confirmed"


@pytest.mark.parametrize("status", [404, 423])
async def test_a_404_or_423_is_not_carried_out_and_holds_nothing(mocker, status):
    nc = Nextcloud(NAMES)
    nc.delete_status = status
    client = _client(mocker, nc)

    result = await client.move_to_trash("A/x.txt")
    nc.delete_status = 204

    assert result["recovery"] == "unclear_delete"
    assert result["detail"] == f"Nextcloud answered {status} to the delete"
    assert _trash_state().pending == {}
    assert (await client.move_to_trash("D/x.txt"))["recovery"] == "confirmed"


# --- 3. only a 201 to a COPY is a new copy ---------------------------------------


def _answering(nc: Nextcloud, status: int, copies: list[str]) -> Any:
    real = nc.__call__

    async def gateway(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if request.method == "COPY":
            copies.append(request.headers["Overwrite"])
            return httpx2.Response(status)
        return response

    return httpx2.MockTransport(gateway)


@pytest.mark.parametrize("status", [200, 202, 204, 207])
async def test_a_copy_answered_with_another_2xx_is_unclear(
    mocker,
    switch_on,  # noqa: F811
    status,
):
    nc = Nextcloud(NAMES)
    copies: list[str] = []

    data = await _copy(_copy_server(mocker, _answering(nc, status, copies)))

    assert copies == ["F"]
    assert data["success"] is False
    assert data["status_code"] == status
    assert data["message"] == (
        f"Unclear: Nextcloud answered the COPY with {status}. The copy may have "
        "been made all the same: look at the destination before trying again."
    )


async def test_a_copy_answered_201_is_a_success(
    mocker,
    switch_on,  # noqa: F811
):
    nc = Nextcloud(NAMES)

    data = await _copy(_copy_server(mocker, httpx2.MockTransport(nc)))

    assert data["success"] is True
    assert data["status_code"] == 201
    assert nc.files["C/copy.txt"]["payload"] == "x in A"


# --- 4. two writers to one name inside this connector ----------------------------


async def test_two_copies_at_once_to_one_free_name_take_turns(
    mocker,
    switch_on,  # noqa: F811
):
    nc = Nextcloud(NAMES)
    real = nc.__call__
    made: list[str] = []

    async def checks_before_its_lock(request: httpx2.Request) -> httpx2.Response:
        if request.method != "COPY":
            return await real(request)
        source = unquote(request.url.path)[len(FILES) :]
        target = unquote(httpx2.URL(request.headers["Destination"]).path)
        target = target[len(FILES) :]
        free = target not in nc.files
        await anyio.sleep(0.05)  # Nextcloud takes its lock after the check
        if not free:
            return httpx2.Response(412)
        nc.files[target] = dict(nc.files[source])
        made.append(source)
        return httpx2.Response(201)

    mcp = _copy_server(mocker, httpx2.MockTransport(checks_before_its_lock))
    results: list[dict[str, Any]] = []

    async def copy(source: str) -> None:
        result = await mcp.call_tool(
            "nc_webdav_copy_resource",
            {"source_path": source, "destination_path": "C/new.txt"},
        )
        results.append(result.structured_content)

    async with anyio.create_task_group() as tg:
        tg.start_soon(copy, "A/x.txt")
        tg.start_soon(copy, "B/y.txt")

    assert len(made) == 1
    assert sorted(r["success"] for r in results) == [False, True]
    refused = next(r for r in results if not r["success"])
    assert refused["status_code"] == 412
    assert "Nothing was copied" in refused["message"]


@pytest.mark.parametrize(
    "destination", ["C/copy.txt", "C/copy.txt/inside.txt", "C"], ids=str
)
async def test_a_lost_copy_blocks_its_destination_and_not_another(
    mocker,
    switch_on,  # noqa: F811
    destination,
):
    nc = Nextcloud(NAMES)
    real = nc.__call__
    copies: list[str] = []

    async def lost_first(request: httpx2.Request) -> httpx2.Response:
        if request.method == "COPY":
            copies.append(request.headers["Destination"])
            if len(copies) == 1:
                raise httpx2.ReadTimeout("no answer", request=request)
        return await real(request)

    mcp = _copy_server(mocker, httpx2.MockTransport(lost_first))
    assert (await _copy(mcp))["success"] is False

    with pytest.raises(Exception, match="got no clear answer") as refused:
        await mcp.call_tool(
            "nc_webdav_copy_resource",
            {"source_path": "B/y.txt", "destination_path": destination},
        )
    assert "Choose another name" in str(refused.value)
    assert "Nothing was copied" in str(refused.value)
    assert len(copies) == 1

    other = await mcp.call_tool(
        "nc_webdav_copy_resource",
        {"source_path": "B/y.txt", "destination_path": "C/other.txt"},
    )
    assert other.structured_content["success"] is True

    # The lost copy turns up: the usual answer from then on.
    nc.files["C/copy.txt"] = dict(nc.files["A/x.txt"])
    again = await _copy(mcp)
    assert again["status_code"] == 412
    assert again["message"].startswith("A file with that name is already there")
    assert _trash_state().destinations == {"dot": set()}


async def test_a_lost_copy_is_noted_per_user(
    mocker,
    switch_on,  # noqa: F811
):
    nc = Nextcloud(NAMES)
    # Another Nextcloud user of this connector lost a copy to the same path.
    _trash_state().destinations["someone"] = {"C/copy.txt"}

    data = await _copy(_copy_server(mocker, httpx2.MockTransport(nc)))

    assert data["success"] is True
    assert _trash_state().destinations == {"someone": {"C/copy.txt"}}


# --- 5. a restore reads the listing strictly -------------------------------------


def _second(kind: str) -> str:
    row = trash_entry_xml("x.md.d1", "x.md", filename="x.md", deleted="1")
    if kind == "missing":
        return row.replace(f"<d:href>{TRASH}/x.md.d1</d:href>", "")
    if kind == "malformed":
        return row.replace("x.md.d1</d:href>", "x.md%zz.d1</d:href>")
    # Same name and time, filed under another id.
    return row.replace("x.md.d1</d:href>", "y.md.d1</d:href>")


async def _restore(mocker, listing: bytes) -> tuple[Any, Any]:
    nc = Nextcloud({"": NAMES[""]})
    nc.raw_listing = lambda nc: listing
    client = _client(mocker, nc)
    client.restore_from_trash = mocker.AsyncMock()
    mocker.patch(
        "nextcloud_mcp_server.server.webdav._access_policy",
        mocker.AsyncMock(return_value=mocker.MagicMock(is_excluded=lambda p: False)),
    )
    mcp = _server(mocker, client)
    return mcp, client


@pytest.mark.parametrize("kind", ["missing", "malformed", "contradicting"])
async def test_a_restore_with_a_doubtful_second_row_sends_nothing(mocker, kind):
    row = trash_entry_xml("x.md.d1", "x.md", filename="x.md", deleted="1")
    mcp, client = await _restore(mocker, trash_xml(row, _second(kind)))

    with pytest.raises(Exception, match="Refused: ") as refused:
        await mcp.call_tool("nc_webdav_restore_from_trash", {"entry_id": "x.md.d1"})

    assert "Nothing was restored" in str(refused.value)
    client.restore_from_trash.assert_not_called()


async def test_a_restore_of_a_clear_entry_is_sent(mocker):
    row = trash_entry_xml("x.md.d1", "x.md", filename="x.md", deleted="1")
    mcp, client = await _restore(mocker, trash_xml(row))

    await mcp.call_tool("nc_webdav_restore_from_trash", {"entry_id": "x.md.d1"})

    client.restore_from_trash.assert_awaited_once_with("x.md.d1")
