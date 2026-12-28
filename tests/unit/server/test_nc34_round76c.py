"""Round 76c (review of 52b15ff7): several lost deletes per user, and a copy
under the switch that is sent once.

1. A lost delete is kept per user and trash name. While one is unclear, a
   delete of another name may go out and get no answer either: both stay
   held back, each until its own path is clear.
2. With MCP_DISABLE_DESTRUCTIVE_TOOLS a COPY goes out once. After a 5xx or no
   answer the copy may have been made, so the tool says it is unclear and to
   look at the destination, never that nothing was copied.
"""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from nextcloud_client.webdav import (
    FileTrashUnavailableError,
    WebDAVClient,
    _Pending,
    _trash_key,
    _trash_state,
)

from tests.unit._nc34_answers import server_clock  # noqa: F401
from tests.unit.server.test_nc34_allowlist import (
    DIR,
    _server,
    switch_on,  # noqa: F401
)
from tests.unit.server.test_nc34_round75 import ROOT, Nextcloud, _client, _file
from tests.unit.server.test_nc34_round76 import Apache

pytestmark = pytest.mark.unit

NAMES = {
    "": ROOT,
    "A": {**DIR, "id": "30"},
    "B": {**DIR, "id": "31"},
    "C": {**DIR, "id": "32"},
    "D": {**DIR, "id": "33"},
    "A/x.txt": _file("40", "x in A"),
    "B/y.txt": _file("41", "y in B"),
    "C/z.txt": _file("42", "z in C"),
    "D/x.txt": _file("43", "x in D"),
    "D/y.txt": _file("44", "y in D"),
}


def _held(nc: Nextcloud) -> set[str]:
    return set(_trash_state().pending.get("dot", {}))


async def _check_two_held(client: Any, nc: Nextcloud, land: Any) -> None:
    # A and B are unclear: each name is held back, another goes ahead.
    assert _held(nc) == {_trash_key("x.txt"), _trash_key("y.txt")}
    for name in ("D/x.txt", "D/y.txt"):
        with pytest.raises(FileTrashUnavailableError, match="got no answer"):
            await client.move_to_trash(name)
    assert (await client.move_to_trash("C/z.txt"))["recovery"] == "confirmed"

    # A lands late: x is free again, y is still held.
    land("A/x.txt")
    assert (await client.move_to_trash("D/x.txt"))["recovery"] == "confirmed"
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("D/y.txt")
    assert _held(nc) == {_trash_key("y.txt")}
    assert nc.lost == []


async def test_two_lost_deletes_of_different_names_are_both_held(mocker):
    nc = Apache(NAMES)
    nc.lose = {1, 2}
    client = _client(mocker, nc)

    one = await client.move_to_trash("A/x.txt")
    two = await client.move_to_trash("B/y.txt")

    assert one["recovery"] == two["recovery"] == "unclear_delete"
    await _check_two_held(client, nc, nc.land)


async def test_two_deletes_answered_with_a_5xx_are_both_held(mocker):
    nc = Nextcloud(NAMES)
    nc.delete_status = 502
    client = _client(mocker, nc)

    one = await client.move_to_trash("A/x.txt")
    two = await client.move_to_trash("B/y.txt")
    nc.delete_status = 204

    assert one["recovery"] == two["recovery"] == "unclear_delete"
    await _check_two_held(client, nc, nc._to_trash)


async def test_lost_deletes_of_two_users_are_kept_apart(mocker):
    nc = Apache(NAMES)
    nc.lose = {1}
    await _client(mocker, nc).move_to_trash("A/x.txt")
    other: Any = WebDAVClient(
        httpx2.AsyncClient(base_url="http://nc", transport=httpx2.MockTransport(nc)),
        "someone",
    )
    other._ensure_principal_id = mocker.AsyncMock()

    other._mark_pending(_trash_state(), _Pending("B/y.txt", "9", '"9"', True))

    assert _trash_state().pending == {
        "dot": {_trash_key("x.txt"): _Pending("A/x.txt", "40", '"40aa"', True)},
        "someone": {_trash_key("y.txt"): _Pending("B/y.txt", "9", '"9"', True)},
    }
    # someone has no unclear x.txt: nothing to look at, nothing held.
    await other._settle_pending(_trash_state(), "x.txt")
    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await _client(mocker, nc).move_to_trash("D/x.txt")


def _copy_server(mocker, transport: Any) -> Any:
    http = httpx2.AsyncClient(base_url="http://nc", transport=transport)
    client: Any = WebDAVClient(http, "dot")
    client._ensure_principal_id = mocker.AsyncMock()
    mocker.patch(
        "nextcloud_mcp_server.server.webdav._access_policy",
        mocker.AsyncMock(return_value=mocker.MagicMock(is_excluded=lambda p: False)),
    )
    return _server(mocker, client)


async def _copy(mcp: Any) -> dict[str, Any]:
    result = await mcp.call_tool(
        "nc_webdav_copy_resource",
        {"source_path": "A/x.txt", "destination_path": "C/copy.txt"},
    )
    return result[1] if isinstance(result, tuple) else result.structured_content


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_a_copy_that_lands_behind_a_5xx_is_unclear_and_sent_once(
    mocker,
    switch_on,  # noqa: F811
    status,
):
    nc = Nextcloud(NAMES)
    real = nc.__call__
    copies: list[str] = []

    async def gateway(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if request.method == "COPY":
            copies.append(request.headers["Overwrite"])
            # Nextcloud made the copy; the gateway gave up waiting.
            return httpx2.Response(status)
        return response

    data = await _copy(_copy_server(mocker, httpx2.MockTransport(gateway)))

    assert copies == ["F"]
    assert data["success"] is False
    assert data["status_code"] == status
    assert data["message"].startswith("Unclear: ")
    assert "look at the destination" in data["message"]
    assert "Nothing was copied" not in data["message"]
    assert nc.files["C/copy.txt"]["payload"] == "x in A"


async def test_a_copy_without_an_answer_is_unclear_and_sent_once(
    mocker,
    switch_on,  # noqa: F811
):
    nc = Nextcloud(NAMES)
    real = nc.__call__
    copies: list[str] = []

    async def lost(request: httpx2.Request) -> httpx2.Response:
        response = await real(request)
        if request.method == "COPY":
            copies.append(request.headers["Overwrite"])
            raise httpx2.ReadTimeout("no answer", request=request)
        return response

    data = await _copy(_copy_server(mocker, httpx2.MockTransport(lost)))

    assert copies == ["F"]
    assert data["success"] is False
    assert data["status_code"] is None
    assert data["message"].startswith("Unclear: Nextcloud did not answer the COPY")
    assert "look at the destination" in data["message"]


async def test_a_copy_that_never_left_is_an_error_not_unclear(
    mocker,
    switch_on,  # noqa: F811
):
    nc = Nextcloud(NAMES)
    real = nc.__call__

    async def down(request: httpx2.Request) -> httpx2.Response:
        if request.method == "COPY":
            raise httpx2.ConnectError("refused", request=request)
        return await real(request)

    with pytest.raises(Exception, match="ConnectError|refused"):
        await _copy(_copy_server(mocker, httpx2.MockTransport(down)))
    assert "C/copy.txt" not in nc.files
