"""Answers as Nextcloud 34 sends them, for the move and trash guard tests.

Every PROPFIND answer carries ``Content-Type: application/xml;
charset=utf-8`` and every answer a ``Date``. The trash guard reads the
server's second from that Date, so the tests run on a fake server clock that
starts at second 2 (an entry ``x.d1`` is older than any look, ``x.d2`` is of
the first look's second) and moves on only when the guard waits.
"""

import math
from email.utils import formatdate
from typing import Any
from urllib.parse import quote
from xml.sax.saxutils import escape

import pytest
from nextcloud_client.webdav import _TrashListing, _TrashRow


class ServerClock:
    """The fake server's clock, in whole seconds."""

    def __init__(self) -> None:
        self.now = 2
        self.waits: list[float] = []

    def date(self) -> str:
        return formatdate(self.now, usegmt=True)

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += math.ceil(seconds)


CLOCK = ServerClock()


def xml_headers() -> dict[str, str]:
    """Headers of a PROPFIND answer from Nextcloud 34."""
    return {"content-type": "application/xml; charset=utf-8", "date": CLOCK.date()}


def date_header() -> dict[str, str]:
    """Headers of any other answer (a MOVE, a DELETE, a 404)."""
    return {"date": CLOCK.date()}


def trash_listing(
    entries: dict[str, str], folders: frozenset[str] = frozenset()
) -> _TrashListing:
    """A strict reading of a trash bin from ``{entry id: original location}``.

    Entries are files of size 1, except the ids in ``folders``.
    """
    rows: dict[str, Any] = {}
    for entry_id, location in entries.items():
        name, _, deleted = entry_id.rpartition(".d")
        folder = entry_id in folders
        rows[entry_id] = _TrashRow(
            name, location, int(deleted), folder=folder, size=None if folder else "1"
        )
    return _TrashListing(rows, CLOCK.now)


@pytest.fixture(autouse=True)
def server_clock(mocker) -> ServerClock:
    """A fresh fake server clock per test; the guard waits on it, not for real."""
    CLOCK.now = 2
    CLOCK.waits.clear()
    mocker.patch("nextcloud_client.webdav._sleep", CLOCK.sleep)
    return CLOCK


# A trash listing as Nextcloud 34 sends it (measured on 34.0.4): the bin
# itself with the four properties asked for in one empty 404 block, then each
# entry with its name, original location and deletion time in the 200 block,
# and its size there (a file) or alone in an empty 404 block (a folder).
TRASH = "/remote.php/dav/trashbin/dot/trash"
NC_NS = (
    'xmlns:d="DAV:" xmlns:s="http://sabredav.org/ns" '
    'xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns"'
)
OK_LINE = "HTTP/1.1 200 OK"
GONE_LINE = "HTTP/1.1 404 Not Found"
EMPTY_TRASH_PROPS = (
    "<nc:trashbin-filename/><nc:trashbin-original-location/>"
    "<nc:trashbin-deletion-time/><d:getcontentlength/>"
)


def trash_bin_xml(status: str = GONE_LINE, props: str = EMPTY_TRASH_PROPS) -> str:
    """The trash bin's own response."""
    return (
        f"<d:response><d:href>{TRASH}/</d:href><d:propstat><d:prop>{props}"
        f"</d:prop><d:status>{status}</d:status></d:propstat></d:response>"
    )


def trash_entry_xml(
    entry_id: str,
    location: str | None,
    *,
    status: str = OK_LINE,
    filename: str | None = None,
    deleted: str | None = None,
    href: str | None = None,
    folder: bool = False,
) -> str:
    """One entry; ``location`` and ``filename`` are raw XML text.

    The file name and deletion time default to what the id says. A None
    location goes into the 404 block, which Nextcloud 34 never does.
    """
    name, _, time = entry_id.rpartition(".d")
    found = f"<nc:trashbin-filename>{escape(name) if filename is None else filename}"
    found += "</nc:trashbin-filename>"
    missing = ""
    if location is None:
        missing += "<nc:trashbin-original-location/>"
    else:
        found += (
            f"<nc:trashbin-original-location>{location}</nc:trashbin-original-location>"
        )
    found += (
        f"<nc:trashbin-deletion-time>{time if deleted is None else deleted}"
        "</nc:trashbin-deletion-time>"
    )
    if folder:
        missing += "<d:getcontentlength/>"
    else:
        found += "<d:getcontentlength>1</d:getcontentlength>"
    blocks = (
        f"<d:propstat><d:prop>{found}</d:prop><d:status>{status}</d:status>"
        "</d:propstat>"
    )
    if missing:
        blocks += (
            f"<d:propstat><d:prop>{missing}</d:prop><d:status>{GONE_LINE}"
            "</d:status></d:propstat>"
        )
    where = quote(entry_id) if href is None else href
    return f"<d:response><d:href>{TRASH}/{where}</d:href>{blocks}</d:response>"


def trash_xml(*rows: str, bin_row: str | None = None) -> bytes:
    """A whole trash listing: the bin itself, then ``rows``."""
    me = trash_bin_xml() if bin_row is None else bin_row
    return (
        f'<?xml version="1.0"?>\n<d:multistatus {NC_NS}>{me}{"".join(rows)}'
        "</d:multistatus>\n"
    ).encode()
