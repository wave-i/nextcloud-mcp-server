"""Round 80 (review of a7f75dd2): one file under two Unicode spellings.

Nextcloud 34 stores and serves a name only in NFC: an upload under an NFD
name lands under its NFC name, and a name on disk in NFD only is not indexed
("incompatible encoding"), so it is reachable under neither form. The
connector therefore deletes, notes and compares in NFC: notes of one file in
both forms are one group read once, and the target's own last read is
compared with a note written in the other form.
"""

from __future__ import annotations

import unicodedata
from typing import Any

import httpx2
import pytest
from nextcloud_client.webdav import (
    FileTrashUnavailableError,
    _Pending,
    _trash_key,
    _trash_state,
)

from tests.unit._nc34_answers import server_clock  # noqa: F401
from tests.unit.server.test_nc34_allowlist import DIR
from tests.unit.server.test_nc34_round75 import ROOT, Nextcloud, _client, _file
from tests.unit.server.test_nc34_round76 import Apache

pytestmark = pytest.mark.unit

NAME = unicodedata.normalize("NFC", "ä.txt")
NFD = unicodedata.normalize("NFD", NAME)
assert NAME != NFD

NAMES = {
    "": ROOT,
    "A": {**DIR, "id": "30"},
    "D": {**DIR, "id": "33"},
    f"A/{NAME}": _file("40", "ä in A"),
    f"D/{NAME}": _file("43", "ä in D"),
}


class Nfc(Apache):
    """Resolves a request in either form to the NFC name, as Nextcloud 34
    does, and echoes the requested form in the href (as it does live)."""

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        asked = request.url.raw_path
        nfc = unicodedata.normalize("NFC", request.url.path)
        headers = dict(request.headers)
        if "Destination" in headers:
            headers["Destination"] = unicodedata.normalize(
                "NFC", headers["Destination"]
            )
        request = httpx2.Request(
            request.method,
            request.url.copy_with(path=nfc),
            headers=headers,
            content=request.content,
        )
        answer = await super().__call__(request)
        body = answer.content.replace(request.url.raw_path, asked)
        return httpx2.Response(answer.status_code, headers=answer.headers, content=body)


def _note(*pending: _Pending) -> None:
    _trash_state().pending["dot"] = {_trash_key(NAME): list(pending)}


def _notes() -> list[_Pending]:
    return _trash_state().pending.get("dot", {}).get(_trash_key(NAME), [])


async def test_notes_of_one_file_in_both_forms_are_one_group(mocker):
    nc = Nfc(NAMES)
    client = _client(mocker, nc)
    both = [
        _Pending(f"A/{NAME}", '"40aa"', True),
        _Pending(f"A/{NFD}", '"51aa"', True),
    ]
    _note(*both)
    reads = 0

    def flapping(nc: Nextcloud, name: str, count: int) -> None:
        # A third version, then the first one back, read by read.
        nonlocal reads
        if name == f"A/{NAME}":
            reads += 1
            nc.files[name]["etag"] = (
                "&quot;52aa&quot;" if reads % 2 else "&quot;40aa&quot;"
            )

    nc.look_hook = flapping

    with pytest.raises(FileTrashUnavailableError, match="got no answer") as e:
        await client.move_to_trash(f"D/{NAME}")

    assert "look at it failed" not in str(e.value)
    # One read at the start (52aa) and one in the last reads (40aa, which the
    # NFC note matches): each against both notes.
    assert reads == 2
    assert nc.deletes == []
    assert _notes() == both


@pytest.mark.parametrize("given", ["NFC", "NFD"])
async def test_a_note_in_the_other_form_is_the_target_s_own(mocker, given):
    nc = Nfc(NAMES)
    client = _client(mocker, nc)
    held = [_Pending(f"A/{NFD if given == 'NFC' else NAME}", '"40aa"', True)]
    _note(*held)
    nc.files[f"A/{NAME}"]["etag"] = "&quot;52aa&quot;"

    def back(nc: Nextcloud, name: str, count: int) -> None:
        # The start reads a newer version; from the first look on, the one
        # the note was sent for is there again.
        if count == 2:
            nc.files[name]["etag"] = "&quot;40aa&quot;"

    nc.look_hook = back

    with pytest.raises(FileTrashUnavailableError, match="got no answer") as e:
        await client.move_to_trash(f"A/{NAME if given == 'NFC' else NFD}")

    assert "look at it failed" not in str(e.value)
    # The note is compared with the target's own last read (the second look,
    # right after a listing), not read again as another path.
    assert nc.log[-2:] == ["listing", f"look A/{NAME}"]
    assert nc.deletes == []
    assert _notes() == held


async def test_a_delete_given_in_nfd_is_sent_and_noted_in_nfc(mocker):
    nc = Nfc(NAMES)
    nc.lose = {1}
    seen: list[str] = []
    client = _client(mocker, nc)
    inner = client._client._transport.handler

    async def spy(request: httpx2.Request) -> Any:
        if request.method == "DELETE":
            seen.append(request.url.path)
        return await inner(request)

    client._client._transport.handler = spy

    result = await client.move_to_trash(f"A/{NFD}")

    assert result["recovery"] == "unclear_delete"
    assert [unicodedata.is_normalized("NFC", p) for p in seen] == [True]
    assert _notes() == [_Pending(f"A/{NAME}", '"40aa"', True)]
