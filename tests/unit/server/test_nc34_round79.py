"""Round 79 (review of 4f82c244): the last reads before a trash DELETE.

1. Several notes for one path are compared with one read of it: two lost
   deletes of one path at two versions, and the older version back on that
   one read, refuse.
2. The target is read last and compared with the full identity of the first
   look (and its own notes): an edited folder, a replaced folder, or another
   file with the same ETag at that read refuses, with nothing sent.
3. A guarded MOVE answered 403 or 423 is unclear and holds its destination; a
   412 is a refusal and holds nothing.
"""

from __future__ import annotations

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
from tests.unit.server.test_nc34_allowlist import DIR
from tests.unit.server.test_nc34_round75 import ROOT, Nextcloud, _client, _file
from tests.unit.server.test_nc34_round76 import Apache
from tests.unit.server.test_nc34_round76c import NAMES
from tests.unit.server.test_nc34_round77b import _noted, _over, _with

pytestmark = pytest.mark.unit


def _notes(name: str) -> list[_Pending]:
    return _trash_state().pending.get("dot", {}).get(_trash_key(name), [])


# --- 1. one read per path, against every note of it -----------------------------


async def test_two_versions_of_one_path_are_checked_on_one_read(mocker):
    nc = Apache(NAMES)
    nc.lose = {1, 2}
    client = _client(mocker, nc)
    assert (await client.move_to_trash("A/x.txt"))["recovery"] == "unclear_delete"
    nc.files["A/x.txt"]["etag"] = "&quot;51aa&quot;"
    assert (await client.move_to_trash("A/x.txt"))["recovery"] == "unclear_delete"
    both = [_Pending("A/x.txt", '"40aa"', True), _Pending("A/x.txt", '"51aa"', True)]
    assert _notes("x.txt") == both

    reads = 0

    def flapping(nc: Nextcloud, name: str, count: int) -> None:
        # A third version, then the first one back, read by read.
        nonlocal reads
        if name == "A/x.txt":
            reads += 1
            nc.files[name]["etag"] = (
                "&quot;52aa&quot;" if reads % 2 else "&quot;40aa&quot;"
            )

    nc.look_hook = flapping

    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("D/x.txt")

    assert nc.deletes == ["delete (no answer)", "delete (no answer)"]
    assert _notes("x.txt") == both


async def test_the_old_version_back_before_the_first_look_refuses(mocker):
    nc = Apache(NAMES)
    nc.lose = {1}
    client = _client(mocker, nc)
    assert (await client.move_to_trash("A/x.txt"))["recovery"] == "unclear_delete"
    nc.files["A/x.txt"]["etag"] = "&quot;41aa&quot;"
    base = nc.looks["A/x.txt"]

    def back(nc: Nextcloud, name: str, count: int) -> None:
        # The start of the call reads the newer version; from the first look
        # on, the version the lost delete was sent for is there again.
        if name == "A/x.txt" and count == base + 2:
            nc.files[name]["etag"] = "&quot;40aa&quot;"

    nc.look_hook = back

    with pytest.raises(FileTrashUnavailableError, match="got no answer"):
        await client.move_to_trash("A/x.txt")

    assert nc.deletes == ["delete (no answer)"]
    assert _notes("x.txt") == [_Pending("A/x.txt", '"40aa"', True)]


# --- 2. the target, read last, against the first look ---------------------------

NAMES2 = {
    "": ROOT,
    "P": {**DIR, "id": "60"},
    "Q": {**DIR, "id": "61"},
    "P/F": {**DIR, "id": "62", "etag": "&quot;62aa&quot;"},
    "Q/F": {**DIR, "id": "63", "etag": "&quot;63aa&quot;"},
    "P/f.txt": _file("64", "p"),
    "Q/f.txt": _file("65", "q"),
}
CHANGES = {
    "edited-folder": ("Q/F", {"etag": "&quot;63bb&quot;"}),
    "replaced-folder": ("Q/F", {"id": "99"}),
    "other-file-same-etag": ("Q/f.txt", {"id": "99"}),
}


@pytest.mark.parametrize("change", CHANGES)
async def test_a_change_at_the_last_read_after_another_path_refuses(mocker, change):
    target, values = CHANGES[change]
    other = "P/" + target.rsplit("/", 1)[1]
    nc = Apache(NAMES2)
    nc.lose = {1}
    client = _client(mocker, nc)
    assert (await client.move_to_trash(other))["recovery"] == "unclear_delete"
    nc.files.pop(other)
    held = list(_notes(other))
    base = nc.looks[other]

    def at_the_last_read(nc: Nextcloud, name: str, count: int) -> None:
        # The other path is read at the start and again in the last reads;
        # right after that the target changes, before its own last read.
        if name == other and count == base + 2:
            nc.files[target].update(values)

    nc.look_hook = at_the_last_read

    with pytest.raises(FileTrashUnavailableError, match="changed while it was"):
        await client.move_to_trash(target)

    assert nc.looks[other] == base + 2
    assert nc.deletes == ["delete (no answer)"]
    assert _notes(other) == held


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("note", ["none", "on-the-target"])
async def test_a_change_at_the_target_s_last_read_refuses(mocker, change, note):
    target, values = CHANGES[change]
    if note == "on-the-target" and target == "Q/F":
        pytest.skip("a folder's own note holds it whenever a folder is there")
    nc = Apache(NAMES2)
    client = _client(mocker, nc)
    sends = 0
    if note == "on-the-target":
        nc.lose = {1}
        assert (await client.move_to_trash(target))["recovery"] == "unclear_delete"
        nc.files[target]["etag"] = "&quot;65bb&quot;"  # a newer version
        sends = 1
    held = list(_notes(target))

    def between_the_looks(nc: Nextcloud) -> None:
        # The listing sits between the first look and the second, which is
        # the target's last read when no note names another path.
        nc.files[target].update(values)

    nc.on_listing = between_the_looks

    with pytest.raises(FileTrashUnavailableError, match="changed while it was"):
        await client.move_to_trash(target)

    assert len(nc.deletes) == sends
    assert _notes(target) == held


# --- 3. a guarded MOVE answered with a 4xx ---------------------------------------


@pytest.mark.parametrize("status", [403, 423])
async def test_a_move_answered_403_or_423_is_unclear_and_held(mocker, status):
    nc = Nextcloud(NAMES)

    async def answer(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status)

    client = _over(mocker, _with(nc, "MOVE", answer))

    result = await client.guarded_move("A/x.txt", "C/new.txt")

    assert result["unclear"] is True
    assert result["status_code"] == status
    assert _noted() == {"dot": {"C/new.txt"}}


async def test_a_move_answered_412_is_refused_and_holds_nothing(mocker):
    nc = Nextcloud(NAMES)

    async def answer(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(412)

    client = _over(mocker, _with(nc, "MOVE", answer))

    with pytest.raises(MoveRefusedError, match="changed after it was checked"):
        await client.guarded_move("A/x.txt", "C/new.txt")

    assert _noted() == {}
