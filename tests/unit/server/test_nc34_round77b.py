"""Round 77b (review of 8da55661): what a cancelled copy or move leaves, and
which answers to a DELETE end the earlier notes of its name.

1. A guarded COPY or MOVE that is cancelled or fails after its request was
   started notes its destination, like one without a clear answer. A cancel
   during the looks before it, a refusal, a clear 4xx or a request that never
   reached Nextcloud leaves no note: nothing would ever clear it.
2. Only a 204 to a DELETE ends the earlier notes of its trash name. A 4xx
   (not carried out) keeps them; an open answer (202) keeps them and adds its
   own.
"""

from __future__ import annotations

from typing import Any

import anyio
import httpx2
import pytest
from nextcloud_client.webdav import (
    FileTrashUnavailableError,
    MoveRefusedError,
    _Pending,
    _trash_key,
    _trash_state,
)

from tests.unit._nc34_answers import server_clock  # noqa: F401
from tests.unit.server.test_nc34_round75 import FILES, Nextcloud, _client
from tests.unit.server.test_nc34_round76 import Apache
from tests.unit.server.test_nc34_round76c import NAMES

pytestmark = pytest.mark.unit


def _with(nc: Nextcloud, method: str, then: Any, path: str | None = None) -> Any:
    """``nc``, except that ``method`` (on ``path``, if given) does ``then``."""

    async def transport(request: httpx2.Request) -> httpx2.Response:
        here = request.url.path[len(FILES) :]
        if request.method == method and (path is None or here == path):
            return await then(request)
        return await nc(request)

    return transport


def _over(mocker, transport: Any) -> Any:
    client = _client(mocker, Nextcloud({}))
    client._client = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(transport)
    )
    return client


async def _hang(request: httpx2.Request) -> httpx2.Response:
    await anyio.sleep_forever()
    raise AssertionError("unreachable")


async def _refused(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("refused", request=request)


def _noted() -> dict[str, set[str]]:
    return {user: paths for user, paths in _trash_state().destinations.items() if paths}


# --- 1. what a cancelled or failed copy or move leaves -------------------------


@pytest.mark.parametrize("verb", ["COPY", "MOVE"])
async def test_a_cancel_during_the_request_notes_the_destination(mocker, verb):
    nc = Nextcloud(NAMES)
    client = _over(mocker, _with(nc, verb, _hang))
    act = client.guarded_copy if verb == "COPY" else client.guarded_move

    with anyio.move_on_after(0.2):
        await act("A/x.txt", "C/new.txt")

    assert _noted() == {"dot": {"C/new.txt"}}
    with pytest.raises(MoveRefusedError, match="got no clear answer"):
        await client.guarded_copy("B/y.txt", "C/new.txt")


async def test_a_cancel_during_the_looks_before_a_move_notes_nothing(mocker):
    nc = Nextcloud(NAMES)
    client = _over(mocker, _with(nc, "PROPFIND", _hang, "A/x.txt"))

    with anyio.move_on_after(0.2):
        await client.guarded_move("A/x.txt", "C/new.txt")

    assert _noted() == {}
    assert not _trash_state().transfer_lock.locked()


@pytest.mark.parametrize("verb", ["COPY", "MOVE"])
async def test_a_request_that_never_left_notes_nothing(mocker, verb):
    nc = Nextcloud(NAMES)
    client = _over(mocker, _with(nc, verb, _refused))

    if verb == "COPY":
        with pytest.raises(httpx2.ConnectError):
            await client.guarded_copy("A/x.txt", "C/new.txt")
    else:
        with pytest.raises(MoveRefusedError, match="could not be reached"):
            await client.guarded_move("A/x.txt", "C/new.txt")

    assert _noted() == {}
    assert "C/new.txt" not in nc.files


async def test_a_copy_answered_with_a_clear_4xx_notes_nothing(mocker):
    nc = Nextcloud(NAMES)

    async def forbidden(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(403)

    client = _over(mocker, _with(nc, "COPY", forbidden))

    with pytest.raises(httpx2.HTTPStatusError):
        await client.guarded_copy("A/x.txt", "C/new.txt")

    assert _noted() == {}


# --- 2. only a 204 ends the earlier notes of a name -------------------------------


X = _trash_key("x.txt")
A_NOTE = _Pending("A/x.txt", '"40aa"', True)


async def _lose_a_then_gone(mocker) -> tuple[Apache, Any, dict[str, Any]]:
    nc = Apache(NAMES)
    nc.lose = {1}
    client = _client(mocker, nc)
    assert (await client.move_to_trash("A/x.txt"))["recovery"] == "unclear_delete"
    return nc, client, nc.files.pop("A/x.txt")


@pytest.mark.parametrize("status", [412, 423])
async def test_a_delete_not_carried_out_keeps_the_earlier_note(mocker, status):
    nc, client, saved = await _lose_a_then_gone(mocker)
    nc.delete_status = status

    if status == 412:
        with pytest.raises(FileTrashUnavailableError, match="refused the conditional"):
            await client.move_to_trash("D/x.txt")
    else:
        result = await client.move_to_trash("D/x.txt")
        assert result["detail"] == "Nextcloud answered 423 to the delete"
    assert _trash_state().pending == {"dot": {X: [A_NOTE]}}

    # A comes back: its old request could land again, so the name is held.
    nc.files["A/x.txt"] = saved
    nc.delete_status = 204
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("D/x.txt")
    assert "D/x.txt" in nc.files


async def test_an_open_answer_keeps_the_earlier_note_beside_its_own(mocker):
    nc, client, _ = await _lose_a_then_gone(mocker)
    nc.delete_status = 202

    assert (await client.move_to_trash("D/x.txt"))["recovery"] == "unclear_delete"

    assert _trash_state().pending == {
        "dot": {X: [A_NOTE, _Pending("D/x.txt", '"43aa"', True)]}
    }
