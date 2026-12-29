"""WebDAV client for Nextcloud file operations."""

import logging
import mimetypes
import re
import unicodedata
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit
from xml.sax.saxutils import escape as xml_escape

import anyio
from anyio.lowlevel import RunVar
from httpx2 import (
    ConnectError,
    ConnectTimeout,
    HTTPError,
    HTTPStatusError,
    PoolTimeout,
    RemoteProtocolError,
    Response,
)

from . import instrumentation
from .base import BaseNextcloudClient, ResponseTooLarge, _expected_content_length
from .dav_urls import encode_dav_path
from .ocs import OCS_REQUEST_HEADERS

logger = logging.getLogger(__name__)

# ``OCS-APIRequest`` is not spelled anywhere in this module: the shared httpx2
# client sends it on every request (``nextcloud_client.http.NEXTCLOUD_DEFAULT_HEADERS``). DAV
# requests here pass only their request-specific ``Depth`` / ``Content-Type`` /
# ``Destination`` headers, and deliberately not ``ocs.OCS_REQUEST_HEADERS`` --
# Sabre answers in XML, so its ``Accept: application/json`` would be a lie.
_XML_CONTENT_TYPE = "text/xml"

# XML 1.0's Char production, as code-point ranges. ``xml_escape`` handles
# markup characters but cannot make anything outside these representable; sent
# anyway, such a character produces a body the server rejects unexplained.
# Spelled as integers, not a regex character class: formatters rewrite \uXXXX
# escapes into literal (often invisible) characters.
_XML_CHAR_RANGES = (
    (0x09, 0x0A),
    (0x0D, 0x0D),
    (0x20, 0xD7FF),
    (0xE000, 0xFFFD),
    (0x10000, 0x10FFFF),
)


def xml_text_problem(text: str) -> str | None:
    """Why ``text`` cannot be sent as XML character data, or None if it can."""
    for char in text:
        code = ord(char)
        if not any(low <= code <= high for low, high in _XML_CHAR_RANGES):
            return f"it contains the character U+{code:04X}, which XML cannot carry"
    return None


class OversizeDownload(Exception):
    """A streamed download exceeded its byte budget and was aborted.

    Distinct from the pre-flight size gate: that acts on the size the server
    advertised at scan time, this acts on what actually arrives, so it still
    holds when ``Content-Length`` is absent or untrue.

    ``size`` is the advertised length, or the bytes received when the transfer
    was aborted (a lower bound), when the raiser knows it.
    """

    def __init__(self, message: str, size: int | None = None) -> None:
        super().__init__(message)
        self.size = size


class UnexpectedContentType(Exception):
    """A download was refused because of the content type the server reported."""


class VersionLabelRejected(Exception):
    """The server answered a version-label PROPPATCH but refused the update."""


_RANGE_TOTAL = re.compile(r"[0-9]+")


def _range_total(response: Response) -> int | None:
    """The total size from ``Content-Range: bytes <range>/<total>``, if given.

    ASCII digits only: ``str.isdigit`` accepts "²", which ``int`` rejects.
    """
    total = response.headers.get("content-range", "").rpartition("/")[2].strip()
    return int(total) if _RANGE_TOTAL.fullmatch(total) else None


def _read_complete_body(response: Response, label: str) -> bytes:
    """Return the response body, raising on a short read vs ``Content-Length``.

    A truncated/desynced response on a pooled keep-alive connection can hand
    back an empty/short body that the document parser then reads as ``0 chars``
    and the vector-sync processor permanently dead-letters (#965). Compare the
    received byte count against the declared ``Content-Length`` and raise a
    retryable :class:`httpx2.RemoteProtocolError` on a mismatch: the processor
    retries/re-queues a raised transport error instead of dead-lettering the
    document, so a healthy file recovers on the next scan. (httpx2 already
    raises on most genuine truncations during the read; this is the
    belt-and-suspenders guard for the cases it returns intact. The robust
    mitigation for connection poisoning is ``NEXTCLOUD_HTTP_KEEPALIVE=false``.)
    A missing or malformed header (e.g. ``Transfer-Encoding: chunked``) skips
    the check so legitimately header-less responses never raise.

    ``Content-Length`` on a compressed response describes the compressed
    size on the wire, not the decompressed ``response.content`` httpx2 hands
    back — comparing the two would misfire on every compressible file
    Nextcloud happens to gzip, so the check only applies to identity-encoded
    responses (see #1099).
    """
    content = response.content
    _verify_content_length(response, len(content), label)
    return content


def _verify_content_length(response: Response, received: int, label: str) -> None:
    """Raise :class:`RemoteProtocolError` when ``received`` is a short read.

    Shared by the buffered (:func:`_read_complete_body`) and streaming
    (``WebDavClient.stream_to_file``) download paths so the #965 truncation
    guard and the #1099 content-encoding carve-out cannot drift apart between
    them.
    """
    expected = _expected_content_length(response)
    if expected is None or received == expected:
        return
    instrumentation.hooks.on_download_truncated()
    # Log here, not just in the message: callers funnel this through a
    # generic ``except Exception`` that would otherwise report it as an
    # opaque "Unexpected error reading file".
    logger.warning(
        "Truncated download for %r: expected %d bytes, got %d "
        "(poisoned keep-alive connection? set NEXTCLOUD_HTTP_KEEPALIVE=false "
        "— see #965)",
        label,
        expected,
        received,
    )
    raise RemoteProtocolError(
        f"Truncated download for {label!r}: expected {expected} bytes, "
        f"got {received} (poisoned keep-alive connection? see #965)",
        request=response.request,
    )


# Paging defaults for WebDAV SEARCH. Nextcloud's SEARCH returns a server-default
# page (~100 results) when no ``<d:nresults>`` is sent, silently truncating large
# folders. ``search_files_all`` pages explicitly to fetch the complete result set.
# Small enough that one page returns well inside the client read timeout even on a
# slow instance: a single 50k-row SEARCH over a ~10k-file folder exceeded 30 s and
# the resulting truncated discovery purged the index (Deck #1373).
WEBDAV_SEARCH_PAGE_SIZE = 1000
# Nextcloud's SEARCH (icewind/searchdav) reads the offset from its *own* XML
# namespace, not ``DAV:`` -- a ``<d:firstresult>`` is silently ignored.
SEARCHDAV_NS = "https://github.com/icewind1991/SearchDAV/ns"
# Hard ceiling so a pathologically large folder can't drive an unbounded crawl.
# Crossing it is logged as a truncation warning (and surfaced via a metric) so the
# cap can never again silently hide files.
WEBDAV_SEARCH_MAX_RESULTS = 50000
# ids OR-ed into one ``find_files_by_ids`` SEARCH. A search page verifies at most
# a few hundred files, so this is usually a single request.
FILE_ID_BATCH = 100
FILE_ID_HEADROOM = 8


def _reject_path_traversal(path: str) -> str:
    """Reject a DAV path that walks out of the user's home, returning it as-is.

    Every WebDAV request path is built by ``WebDAVClient._webdav_path``, which
    concatenates caller input onto ``/remote.php/dav/files/<principal>``. MCP
    tool arguments reach that unmodified, so a path containing ``..`` segments
    is normalised away by the URL layer *before* the request leaves us and can
    address another user's home or the DAV root
    (pythonsecurity:S2083). There is no legitimate use of ``..`` in a path
    relative to one's own home, so this fails closed rather than normalising:
    silently rewriting the path would turn a caller's mistake into a
    successful operation on a file they did not name.

    Backslashes are folded to ``/`` first — Nextcloud treats ``\\`` as a literal
    filename character, but the URL layer does not, so ``..\\..`` must not slip
    past a ``/``-only split.
    """
    if any(segment == ".." for segment in path.replace("\\", "/").split("/")):
        raise ValueError(
            f"Path may not contain '..' segments; it must stay within the "
            f"user's files: {path!r}"
        )
    return path


def normalize_etag(raw: Optional[str]) -> Optional[str]:
    """Strip the quotes an ETag is transported in, so callers can pass it back.

    Every etag this client surfaces goes through here — ``read_file``,
    ``list_directory``, the search parser and now ``write_file`` — so the
    representation cannot drift between the value we hand out and the value
    ``_write_precondition_header`` expects to re-quote.

    Two shapes need repairing beyond the quotes:

    *Weak validators.* ``W/"abc"`` used to come out as ``W/"abc`` because
    ``strip`` only removes characters from the *ends* and the leading ``W``
    protected the opening quote — usable as neither an etag nor an ``If-Match``
    value (RFC 9110 requires strong comparison there anyway). The prefix is now
    removed first.

    *Content-coding suffixes.* Apache's ``mod_deflate`` appends ``-gzip`` (and
    front ends that compress with zstd append ``-zstd``) to the
    ETag of every compressed response unless ``DeflateAlterETag NoChange`` is
    set; ``AddSuffix`` is the default and the directive did not exist before
    Apache 2.4.15, so many deployments never set it. The etag a caller reads
    back is then not the etag the origin stored, and handing it to ``If-Match``
    makes Nextcloud reject the write — so every overwrite of an existing file
    fails behind such a proxy, with an error that reads like a real conflict.
    """
    if raw is None:
        return None
    # Repeat until nothing changes, so the result is a fixed point: normalising
    # a normalised etag must be a no-op, or the value handed out drifts from the
    # one ``_write_precondition_header`` re-normalises. One pass was not enough
    # for whitespace inside the quotes (``'"\r0'``) or a stacked suffix.
    cleaned = raw
    while True:
        previous = cleaned
        cleaned = cleaned.strip().removeprefix("W/").strip('"')
        for suffix in ("-gzip", "-br", "-deflate", "-zstd"):
            cleaned = cleaned.removesuffix(suffix)
        if cleaned == previous:
            return cleaned


#: Collection holding one file's comments, addressed by file id.
_COMMENTS_PATH = "/remote.php/dav/comments/files"


_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def _http_date(value: str | None) -> datetime | None:
    """Parse a DAV ``getlastmodified`` (RFC 1123) value, or None if unusable."""
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        logger.debug("Unparseable getlastmodified %r", value)
        return None
    # A "-0000" zone parses naive; sorting must never mix naive and aware.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _dav_props_ok(response_elem: ET.Element, *, strip: bool = True) -> dict[str, str]:
    """Return a multistatus response's ``200 OK`` properties, keyed by local name.

    A response carries one ``propstat`` block per status: the 200 one holds the
    values, while a 404 one lists the properties the server does *not* have.
    Folding those in would fabricate empty values for them.
    """
    props: dict[str, str] = {}
    for propstat in response_elem.findall("{DAV:}propstat"):
        # "HTTP/1.1 200 OK" -> the code is the second token. Matching the token
        # rather than a " 200 " substring keeps a reason-phrase-less status line
        # (legal per RFC 9110) working.
        status = (propstat.findtext("{DAV:}status") or "").split()
        if len(status) < 2 or status[1] != "200":
            continue
        prop = propstat.find("{DAV:}prop")
        if prop is None:
            continue
        for child in prop:
            text = child.text or ""
            props[str(child.tag).rsplit("}", 1)[-1]] = text.strip() if strip else text
    return props


def _parse_comment_props(props: dict[str, str]) -> dict[str, Any] | None:
    """Shape one comment's DAV properties into the dict ``FileComment`` consumes.

    Returns None for a row without a usable id — one malformed comment should
    cost the caller that comment, not the whole thread.
    """
    try:
        comment_id = int(props["id"])
    except (KeyError, ValueError):
        logger.warning("Skipping comment with unusable id %r", props.get("id"))
        return None
    return {
        "id": comment_id,
        "message": props.get("message", ""),
        "actor_id": props.get("actorId", ""),
        "actor_type": props.get("actorType", ""),
        "actor_display_name": props.get("actorDisplayName") or None,
        # Raw DAV date (RFC 1123), like every other timestamp this client
        # surfaces -- see FileInfo.last_modified.
        "creation_datetime": props.get("creationDateTime") or None,
        "verb": props.get("verb", ""),
        "is_unread": props.get("isUnread", "").lower() == "true",
    }


def _destination_precondition_header(
    destination_webdav_path: str, if_destination_match: str
) -> dict[str, str]:
    """Build the tagged-list ``If:`` header that conditions the *destination*.

    ``If-Match`` is the obvious choice here and it is **wrong**: per RFC 9110 it
    applies to the request-URI, which for MOVE/COPY is the *source*. Conditioning
    the destination needs RFC 4918 §10.4's tagged-list form, where the resource
    the condition applies to is named explicitly::

        If: <destination-uri> (["etag"])

    Three details are load-bearing, all dictated by sabre/dav's parser
    (``Server::getIfConditions``)::

        /(?:\\<(?P<uri>.*?)\\>\\s)?\\((?P<not>Not\\s)?...(?:\\[(?P<etag>[^\\]]*)\\])?\\)/im

    * the **space after ``>``** is required by the regex — without it the URI is
      not captured and the condition silently applies to the request-URI instead,
      i.e. it guards the wrong resource;
    * the etag **keeps its quotes inside the brackets**, because the comparison is
      ``$node->getETag() == $token['etag']`` and Nextcloud's ``Node::getETag()``
      returns a quoted value;
    * the URI is resolved with ``calculateUri()``, so it must be the same
      percent-encoded absolute DAV path used in ``Destination``, including
      the ``base_url`` subpath (see ``BaseNextcloudClient._dav_header_uri``).
    """
    etag = normalize_etag(if_destination_match)
    return {"If": f'<{destination_webdav_path}> (["{etag}"])'}


#: What an etag may contain once normalised, before it goes into an ``If:``
#: header. Nextcloud's are hexadecimal; anything with ``] ) ( < > "`` or
#: whitespace could close the tagged list and add a condition of its own.
_PLAIN_ETAG = re.compile(r"[A-Za-z0-9._:+=-]{1,256}")


def _validate_destination_precondition(
    if_destination_match: Optional[str], overwrite: bool
) -> None:
    """Reject combinations the WebDAV ``If:`` grammar cannot express.

    Raised at the client boundary rather than silently reinterpreted, so a
    caller never believes a guard is in force when it is not.
    """
    if if_destination_match is None:
        return
    if if_destination_match == "*":
        raise ValueError(
            "if_destination_match='*' is not expressible: RFC 4918's tagged-list "
            "If: grammar has no wildcard, and 'the destination must exist' cannot "
            "be asserted this way — an If: condition naming a missing URI returns "
            "404, not 412. Use overwrite=True without a destination etag."
        )
    if not _PLAIN_ETAG.fullmatch(normalize_etag(if_destination_match) or ""):
        raise ValueError(
            "if_destination_match must be an etag as returned by a read: letters, "
            "digits and . _ : + = - only. It goes into the WebDAV If: header, where "
            "brackets, parentheses or quotes could change the condition."
        )
    if not overwrite:
        raise ValueError(
            "if_destination_match with overwrite=False is contradictory: the etag "
            "asserts which version of the destination to replace, while "
            "overwrite=False refuses to replace it at all. Pass overwrite=True to "
            "replace exactly that version."
        )


def like_predicate(prop_element: str, value: str) -> str:
    """Build a ``<d:like>`` SEARCH predicate with *value* XML-escaped.

    Every caller-supplied literal in a SEARCH body goes through here. A value
    containing ``&``, ``<`` or ``>`` -- "Costs & Revenue%" is the everyday case
    -- otherwise produces malformed XML that Sabre/DAV rejects with 400, and
    the search fails rather than returning nothing.

    It exists as a shared builder rather than an escaping call each site
    remembers to make: the same predicate was being assembled in five places,
    two of which had no escaping at all. Routing construction through one
    function makes the escaping structural instead of a convention.

    Args:
        prop_element: Namespaced property element, e.g. ``"d:displayname"`` or
            ``"oc:tags"``. Not caller-supplied -- callers pass a literal.
        value: The match value, including any ``%`` wildcards. Escaped here.
    """
    return (
        "<d:like>"
        f"<d:prop><{prop_element}/></d:prop>"
        f"<d:literal>{xml_escape(value)}</d:literal>"
        "</d:like>"
    )


def _write_precondition_header(if_match: Optional[str]) -> dict[str, str]:
    """Pick the single conditional header for a fail-closed PUT.

    A write always carries a precondition so it can never silently clobber an
    existing file (the server evaluates it atomically before the PUT):

    - ``None``  -> ``If-None-Match: *`` (create-only)
    - ``"*"``   -> ``If-Match: *`` (force-overwrite an existing file)
    - an etag   -> ``If-Match: "<etag>"`` (overwrite iff unchanged)
    """
    if if_match is None:
        return {"If-None-Match": "*"}
    if if_match == "*":
        return {"If-Match": "*"}
    return {"If-Match": f'"{normalize_etag(if_match)}"'}


def _write_conflict_result(
    if_match: Optional[str], status_code: int, path: str
) -> Optional[Dict[str, Any]]:
    """Map a known write-conflict status to a structured result, else ``None``.

    412 and 423 are conditions a caller must react to (not transport failures),
    so :meth:`WebDAVClient.write_file` returns them rather than raising, matching
    ``move_resource``/``copy_resource``. Which 412 message applies depends on
    which precondition we sent -- the client knows, so it gives a cause-specific,
    actionable message instead of parsing the server's response body. Any other
    status returns ``None`` so the caller re-raises.
    """
    if status_code == 412:
        if if_match is None:
            logger.debug(
                "Precondition failed writing '%s': file already exists "
                "(create-only If-None-Match)",
                path,
            )
            return {
                "status_code": 412,
                "message": "File already exists — read it first to get its etag "
                "and pass if_match to overwrite safely, or pass if_match='*' to "
                "overwrite deliberately",
            }
        if if_match == "*":
            logger.debug(
                "Precondition failed writing '%s': file does not exist "
                "(force-overwrite If-Match: *)",
                path,
            )
            return {
                "status_code": 412,
                "message": "File does not exist — cannot force-overwrite a missing "
                "file; omit if_match to create it",
            }
        logger.debug(
            "Precondition failed writing '%s': file changed since if_match etag "
            "was read",
            path,
        )
        return {
            "status_code": 412,
            "message": "File was modified since the given etag was read "
            "(concurrent edit) — re-read before writing",
        }
    if status_code == 423:
        logger.debug("Resource locked writing '%s'", path)
        return {
            "status_code": 423,
            "message": "File is locked by another client (e.g. open in the "
            "Nextcloud web editor) — not retried automatically",
        }
    return None


class FileTrashUnavailableError(ValueError):
    """Deleting this path would not, or might not, land it in a trash bin."""


class MoveRefusedError(ValueError):
    """A move could take a file away from someone, or replace one.

    Also raised for a guarded copy that must not go out (see
    :meth:`WebDAVClient._one_transfer`).
    """


class DavDescriptionError(ValueError):
    """A PROPFIND answer was missing, ambiguous, or about another path."""


# A multistatus answer the move and trash guards act on is read strictly
# (RFC 4918, 14.16 and 14.22-14.24): only these parts, each where it belongs.
# What Nextcloud 34 (Sabre 4) sends in a PROPFIND answer, and nothing else:
# responses with one href and propstat blocks of one prop and one status. Sabre
# writes the status as "HTTP/1.1 <code> <reason>"; for these reads only 200
# (the properties) and 404 (a property the item does not have) occur. Anything
# else is refused rather than interpreted.
_MULTISTATUS_PARTS = frozenset({"{DAV:}response"})
_RESPONSE_PARTS = frozenset({"{DAV:}href", "{DAV:}propstat"})
_PROPSTAT_PARTS = frozenset({"{DAV:}prop", "{DAV:}status"})
_DAV_STATUSES = {"HTTP/1.1 200 OK": "200", "HTTP/1.1 404 Not Found": "404"}

# Values as Nextcloud 34 writes them (lib/public/Files/DavUtil.php,
# apps/dav Node::getETag, User\Manager::validateUserId, Trashbin::getTrashFilename):
#   permissions  S R M G D N V in this order, then W (a file) or CK (a folder)
#   ETag         the cache ETag (md5 or uniqid, lower-case hex) in double quotes
#   file id      a decimal number
#   owner        a user id: letters, digits, space, _ . @ - ' , not blank, no
#                space at either end
#   trash entry  <name>.d<deletion time>
_NC_PERMISSIONS = re.compile(r"S?R?M?G?D?N?V?(W|CK)?")
_NC_ETAG = re.compile(r'"[0-9a-f]+"')
_NC_FILEID = re.compile(r"[1-9][0-9]*")
_NC_USER_ID = re.compile(r"[A-Za-z0-9_.@'-](?:[A-Za-z0-9 _.@'-]*[A-Za-z0-9_.@'-])?")
_NC_USER_ID_BYTES = 64  # lib/public/IUser.php MAX_USERID_LENGTH
_NC_TRASH_ID = re.compile(r".+\.d[0-9]+", re.DOTALL)
_NC_TRASH_TIME = re.compile(r"[1-9][0-9]*")
# Sabre percent-encodes every href it writes: a raw control character or a
# "%" not followed by two hex digits is not one of its hrefs. urlsplit drops
# tabs and newlines without a word, so this is checked before it.
_HREF_NOT_SABRE = re.compile(r"[\x00-\x1f\x7f]|%(?![0-9A-Fa-f]{2})")
_NC_SIZE = re.compile(r"0|[1-9][0-9]*")

# The XML of a PROPFIND answer as Nextcloud 34 writes it (Sabre's XML writer):
# UTF-8 with Content-Type "application/xml; charset=utf-8", the declaration
# <?xml version="1.0"?>, the namespaces declared once on the root, no other
# attribute anywhere, text only in elements without child elements, and no
# DOCTYPE, entity, comment, CDATA section or processing instruction. A name
# with "<" or "&" in it arrives escaped (&lt; &amp;) and reads as itself.
_NC_XML_NAMESPACES = frozenset(
    {
        ("d", "DAV:"),
        ("s", "http://sabredav.org/ns"),
        ("oc", "http://owncloud.org/ns"),
        ("nc", "http://nextcloud.org/ns"),
    }
)
_NC_XML_CONTENT_TYPE = "application/xml; charset=utf-8"
_HTTP_DATE = re.compile(
    r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun), [0-9]{2} "
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) [0-9]{4} "
    r"[0-9]{2}:[0-9]{2}:[0-9]{2} GMT"
)


def _nc_xml_policy(content: bytes) -> None:
    """Refuse XML that Nextcloud 34 does not write, while it is parsed.

    Checked by the parser itself, not by looking for bytes: the parser reads
    the document as UTF-8 (no byte order mark, no NUL byte, which only UTF-16
    has here) and it may declare no other encoding, so a UTF-16 body fails
    here, and every DOCTYPE, entity, comment, CDATA
    section, processing instruction, attribute and piece of mixed text is
    reported by the parser and refused.
    """
    if content.startswith(b"\xef\xbb\xbf"):
        raise DavDescriptionError("the answer starts with a byte order mark")
    # XML 1.0 has no NUL character, so UTF-8 XML has no NUL byte. Expat would
    # read a UTF-16 body without byte order mark as UTF-16 even when told
    # UTF-8; every other byte that is not UTF-8 the parser refuses itself.
    if b"\x00" in content:
        raise DavDescriptionError("the answer is not UTF-8")

    def refuse(*_: Any) -> None:
        raise DavDescriptionError("the answer has XML markup Nextcloud does not send")

    # One frame per open element: [has text, has child element].
    stack: list[list[bool]] = []

    def declaration(version: str, encoding: str | None, standalone: int) -> None:
        if (
            version != "1.0"
            or standalone != -1
            or (encoding is not None and encoding.lower() != "utf-8")
        ):
            raise DavDescriptionError("the answer declares XML Nextcloud does not send")

    def namespace(prefix: str | None, uri: str | None) -> None:
        # Declarations are reported before the element they sit on is opened.
        if stack or (prefix, uri) not in _NC_XML_NAMESPACES:
            raise DavDescriptionError(
                "the answer declares a namespace Nextcloud does not send here"
            )

    def start(_name: str, attributes: dict[str, str]) -> None:
        if attributes:
            raise DavDescriptionError("an element of the answer has attributes")
        if stack:
            stack[-1][1] = True
            if stack[-1][0]:
                raise DavDescriptionError("the answer mixes text and elements")
        stack.append([False, False])

    def end(_name: str) -> None:
        stack.pop()

    def characters(_data: str) -> None:
        if not stack:
            return
        if stack[-1][1]:
            raise DavDescriptionError("the answer mixes text and elements")
        stack[-1][0] = True

    parser = expat.ParserCreate(encoding="UTF-8", namespace_separator="}")
    parser.XmlDeclHandler = declaration
    parser.StartNamespaceDeclHandler = namespace
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    # Entities can only be declared inside a DOCTYPE, so refusing it
    # refuses them too.
    parser.StartDoctypeDeclHandler = refuse
    parser.CommentHandler = refuse
    parser.StartCdataSectionHandler = refuse
    parser.ProcessingInstructionHandler = refuse
    try:
        parser.Parse(content, True)
    except expat.ExpatError as e:
        raise DavDescriptionError("the answer is not readable XML") from e


def _server_second(response: Response) -> int:
    """The server's clock, in whole seconds, from the Date header of an answer.

    Nextcloud names trash entries by the server's second, so only the server's
    clock counts here, never this machine's. Refuses anything but the one
    format HTTP servers send (IMF-fixdate).
    """
    value = response.headers.get("date")
    if not isinstance(value, str) or not _HTTP_DATE.fullmatch(value):
        raise DavDescriptionError("the answer carries no clear server time")
    try:
        return int(parsedate_to_datetime(value).timestamp())
    except (ValueError, OverflowError) as e:
        # Of the right form but no real time ("Mon, 31 Feb 2026 ...").
        raise DavDescriptionError("the answer carries no clear server time") from e


def _nc_trash_filename(name: str, timestamp: int) -> str:
    """The name Nextcloud 34 gives a trash entry (Trashbin::getTrashFilename).

    ``<name>.d<time>``, shortened in the middle to 250 bytes the way the PHP
    does it: the byte count decides how many characters go, the character
    count where they go, and a negative length cuts from the end.
    """
    trash_name = f"{name}.d{timestamp}"
    length = len(trash_name.encode("utf-8"))
    if length <= 250:
        return trash_name
    remove = length - 250 + 1
    middle = len(trash_name) // 2
    return trash_name[: middle - remove] + "_" + trash_name[middle:]


def _strict_unquote(path: str) -> str:
    """Percent-decode a path, refusing bytes that are not UTF-8."""
    try:
        return unquote(path, errors="strict")
    except UnicodeDecodeError as e:
        raise DavDescriptionError("an answer names a path that is not UTF-8") from e


def _strict_multistatus(response: Response) -> tuple[ET.Element, str]:
    """The multistatus root of a PROPFIND answer and the requested path.

    Raises :class:`DavDescriptionError` unless the answer is a 207 whose body
    is a multistatus with nothing but responses in it, and its request is known.
    """
    try:
        url = urlsplit(str(response.request.url))
    except RuntimeError as e:
        raise DavDescriptionError("the request behind the answer is unknown") from e
    if response.status_code != 207:
        raise DavDescriptionError(
            f"the server answered {response.status_code}, not 207 Multi-Status"
        )
    content_type = response.headers.get("content-type") or ""
    if content_type.lower().replace(" ", "") != _NC_XML_CONTENT_TYPE.replace(" ", ""):
        raise DavDescriptionError("the answer is not labelled as UTF-8 XML")
    _nc_xml_policy(response.content)
    try:
        root = ET.fromstring(response.content)
    except ET.ParseError as e:
        raise DavDescriptionError("the answer is not readable XML") from e
    if root.tag != "{DAV:}multistatus" or any(
        str(part.tag) not in _MULTISTATUS_PARTS for part in root
    ):
        raise DavDescriptionError("the answer has parts a multistatus does not have")
    return root, unquote(url.path).rstrip("/")


def _dav_text(element: ET.Element | None) -> str | None:
    """The text of a scalar element, exactly as sent; None if absent or nested.

    Nothing is stripped: a leading or trailing space, also a no-break space,
    is part of a name, and " A/notes.txt" is not "A/notes.txt".
    """
    if element is None or len(element):
        return None
    return element.text or ""


def _reason(error: BaseException) -> str:
    """Why a read failed, without the URL or path an HTTP error carries."""
    if isinstance(error, DavDescriptionError):
        return str(error)
    if isinstance(error, HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


def _strict_dav_answer(
    answer: ET.Element,
) -> tuple[str, dict[str, ET.Element], set[str]]:
    """The decoded href path, the ``200`` properties and every listed property.

    Raises :class:`DavDescriptionError` unless the response is what Nextcloud
    34 sends: exactly one scalar href that is an absolute path on this server
    (Sabre never writes a full URL), nothing but href and propstat, at least
    one propstat, and every propstat exactly one prop and one status line that
    is ``HTTP/1.1 200 OK`` or ``HTTP/1.1 404 Not Found``. A property may appear
    once in the whole response: listed twice, in one block or in two blocks
    with different statuses, it says two things. A status has one block, and a
    property in the 404 block is empty. Values are returned as
    elements; read text with :func:`_dav_text`. The third value names every
    property listed, so a 404 (the item has no such property) can be told
    apart from a property left out of the answer.
    """
    if any(str(part.tag) not in _RESPONSE_PARTS for part in answer):
        raise DavDescriptionError("an answer has parts a response does not have")
    hrefs = answer.findall("{DAV:}href")
    href = _dav_text(hrefs[0]) if len(hrefs) == 1 else None
    if not href:
        raise DavDescriptionError("an answer does not name exactly one path")
    if _HREF_NOT_SABRE.search(href):
        raise DavDescriptionError(
            "an answer names a path with a control character or a broken escape"
        )
    where = urlsplit(href)
    if where.scheme or where.netloc:
        raise DavDescriptionError(
            "an answer names a full URL, not a path on this server"
        )
    if not where.path.startswith("/"):
        raise DavDescriptionError("an answer names a path that is not absolute")
    if where.query or where.fragment:
        raise DavDescriptionError("an answer names a path with a query or fragment")
    propstats = answer.findall("{DAV:}propstat")
    if not propstats:
        raise DavDescriptionError("an answer has no block of properties")
    seen: set[str] = set()
    codes: set[str] = set()
    values: dict[str, ET.Element] = {}
    for propstat in propstats:
        if any(str(part.tag) not in _PROPSTAT_PARTS for part in propstat):
            raise DavDescriptionError("a block of properties has unexpected parts")
        statuses = propstat.findall("{DAV:}status")
        props = propstat.findall("{DAV:}prop")
        if len(statuses) != 1 or len(props) != 1:
            raise DavDescriptionError(
                "a block of properties does not have exactly one status and one "
                "list of properties"
            )
        if not len(props[0]):
            # Nextcloud leaves a status out when it has no property in it.
            raise DavDescriptionError("a block of properties is empty")
        code = _DAV_STATUSES.get(_dav_text(statuses[0]) or "")
        if code is None:
            raise DavDescriptionError(
                "a block of properties has a status Nextcloud does not send here"
            )
        # Sabre writes one block per status.
        if code in codes:
            raise DavDescriptionError("two blocks of properties have the same status")
        codes.add(code)
        for child in props[0]:
            tag = str(child.tag)
            if tag in seen:
                raise DavDescriptionError("the server sent a property twice")
            seen.add(tag)
            if code == "200":
                values[tag] = child
            elif child.text or len(child):
                # A 404 says the item has no such property: Nextcloud sends it
                # empty, and anything in it would be a value read nowhere.
                raise DavDescriptionError(
                    "a property the server says is missing is not empty"
                )
    return _strict_unquote(where.path).rstrip("/"), values, seen


def _trash_location_key(location: str) -> str:
    """One spelling of a trash entry's original location or a deleted path.

    Nextcloud stores names NFC-normalized and writes the location without a
    leading slash in the deleter's trash; edge and doubled slashes and the
    Unicode form of the caller's spelling must not tell two paths apart.
    """
    return unicodedata.normalize(
        "NFC", "/".join(part for part in location.split("/") if part)
    )


def _clean_dav_path(path: str) -> str:
    """One spelling per path: no '..', no '.', no empty segments, no edge slashes.

    The guarded move checks and moves the same cleaned path, so double slashes,
    './' segments or a trailing slash cannot make the check look at something
    other than what is moved.
    """
    _reject_path_traversal(path)
    return "/".join(part for part in path.split("/") if part not in ("", "."))


# Where a WebDAV DELETE lands, by the target's nc:mount-type (verified on
# Nextcloud 34 with files_trashbin and Collectives 4.7):
#   ""           the user's own file: their files trash bin
#   "shared"     inside a folder someone shared: the owner's trash bin, plus a
#                copy in the deleter's that only the owner's entry can restore
#   "collective" a Collectives page: the collective's page trash
# Anything else -- external storage, federated shares, group folders -- is
# refused: their trash depends on settings the client cannot read.
_TRASHABLE_MOUNT_TYPES = frozenset({"", "shared", "collective"})


class _TrashRow(NamedTuple):
    """One trash entry as Nextcloud 34 lists it.

    ``location`` is None when Nextcloud sends it empty: it does not know it.
    Such an entry never stands for a deleted path.
    """

    filename: str
    location: str | None
    deleted_at: int
    folder: bool
    size: str | None


class _TrashListing(NamedTuple):
    """A strict reading of the trash bin and the server's second it was read."""

    entries: Dict[str, _TrashRow]
    second: int


# Trash deletes of this process run one at a time (see move_to_trash). A call
# waits at most _TRASH_LOCK_WAIT seconds for the one before it, at most
# _TRASH_MAX_WAIT seconds for a later server second, and checks everything
# again at most _TRASH_ATTEMPTS times.
# What a person can do about a trash bin the connector cannot read. Names no
# file: the entry at fault may be someone else's page in a shared collective.
# Never advises deleting an entry for good.
_TRASH_DUPLICATE_HELP = (
    "Two entries in the trash bin have the same name and deletion time. A "
    "person has to look at Deleted files in the Nextcloud Files app. Nothing "
    "needs to be deleted for good: the entries may stay until Nextcloud's "
    "trash retention removes them, and deleting works again then"
)
_TRASH_LOOK_HELP = (
    "If this repeats, a person should look at Deleted files in the Nextcloud Files app"
)


class _DuplicateTrashIdError(DavDescriptionError):
    """The trash listing names one id twice (see :meth:`_trash_snapshot`)."""


def _trash_key(path: str) -> str:
    """The trash name a delete of ``path`` gets, up to its second.

    Two deletes in one second collide exactly when their keys are equal. The
    shortening cuts by the length of ``<name>.d<second>``; every second until
    the year 2286 has ten digits, so one such second decides for all.
    """
    name = unicodedata.normalize("NFC", path.rsplit("/", 1)[-1])
    return _nc_trash_filename(name, 1_000_000_000)


def _trash_help(error: BaseException) -> str:
    """What a person can do about a trash bin that could not be read."""
    if isinstance(error, _DuplicateTrashIdError):
        return _TRASH_DUPLICATE_HELP
    return _TRASH_LOOK_HELP


class _Pending(NamedTuple):
    """A delete without a clear answer: it may still be carried out.

    ``path`` is what it would remove; ``conditional`` says whether it was
    sent with that file's ETag as condition (``If-Match``), so that a late
    arrival fails once the file there has another ETag. Sabre compares the
    ETag only, so another file id with the same ETag would still be deleted.
    """

    path: str
    etag: str
    conditional: bool

    def matches(self, found: Dict[str, Any] | None) -> bool:
        """Whether a late arrival could still delete what a look ``found``."""
        return found is not None and (
            not self.conditional or found["etag"] == self.etag
        )


def _outstanding(status: int) -> bool:
    """Whether a DELETE answered with ``status`` may still be carried out.

    Only a 204 says it is done, and only a 4xx that it was not carried out.
    Anything else -- a 202, another 2xx, a 3xx, a gateway's 5xx -- leaves it
    open.
    """
    return status != 204 and not 400 <= status < 500


# Requests that certainly never reached the server.
_NOT_SENT = (ConnectError, ConnectTimeout, PoolTimeout)
_TRASH_LOCK_WAIT = 30.0
_TRASH_MAX_WAIT = 2
_TRASH_ATTEMPTS = 3
# How a call waits for a later server second (replaced in tests by a fake clock).
_sleep = anyio.sleep


class _TrashState:
    """What this process knows about its own deletes into a trash bin.

    ``lock``: one delete at a time. ``floor``: a server second no
    earlier than any trash entry this process's operations can have made, read
    after they ended. ``time_unclear``: the last one ended but no clear time
    was read after it, so the next takes the second of its first read.
    ``pending``: per Nextcloud user and trash name (:func:`_trash_key`), the
    deletes without a clear answer that may still be carried out, so no
    delete of that user's that could get the same trash name goes out while
    one of them could still land (see :meth:`WebDAVClient._settle_pending`).
    Other names go ahead and may add their own.

    ``transfer_lock``: one guarded COPY or MOVE at a time.
    ``destinations``: per Nextcloud user, the destinations of guarded copies
    and moves without a clear answer (see :meth:`WebDAVClient._one_transfer`).

    All of it lives in memory: a restart of the process forgets it.
    """

    def __init__(self) -> None:
        self.lock = anyio.Lock()
        self.floor = 0
        self.time_unclear = False
        self.pending: dict[str, dict[str, list[_Pending]]] = {}
        self.transfer_lock = anyio.Lock()
        self.destinations: dict[str, set[str]] = {}


# One per event loop: an anyio lock belongs to the loop that runs it.
_TRASH_STATE: RunVar[_TrashState] = RunVar("nextcloud_trash_state")


def _trash_state() -> _TrashState:
    try:
        return _TRASH_STATE.get()
    except LookupError:
        state = _TrashState()
        _TRASH_STATE.set(state)
        return state


async def _take_trash_turn() -> _TrashState:
    """Wait at most ``_TRASH_LOCK_WAIT`` seconds for this process's trash lock.

    The caller releases ``state.lock``; a cancelled or failed call releases it
    on the way out. Refuses with :class:`FileTrashUnavailableError` if the
    call before does not finish in time.
    """
    state = _trash_state()
    try:
        with anyio.fail_after(_TRASH_LOCK_WAIT):
            await state.lock.acquire()
    except TimeoutError as e:
        raise FileTrashUnavailableError(
            "another trash delete of this connector is still being checked, "
            "so nothing was deleted. Try again in a moment"
        ) from e
    return state


class WebDAVClient(BaseNextcloudClient):
    """Client for Nextcloud WebDAV operations."""

    app_name = "webdav"

    def _webdav_path(self, path: str) -> str:
        """Build the request path for ``path`` under the user's DAV root.

        Percent-encodes the caller-supplied portion (see ``encode_dav_path``)
        so names with ``#``, commas, or spaces don't truncate/404; the base
        ``/remote.php/dav/files/<principal>`` segment is left as-is.

        Precondition: ``path`` is a **decoded** path (the convention everywhere
        in this client — PROPFIND/REPORT hrefs are ``unquote``d before storage,
        and MCP-tool inputs are raw). It is encoded exactly once, so passing an
        already-encoded path would double-encode it (``%20`` → ``%2520``).

        Raises ``ValueError`` for a path containing ``..``. This is the single
        chokepoint every WebDAV request path goes through, so guarding here
        covers read/write/delete/move/copy/list at once rather than per caller.
        """
        safe_path = _reject_path_traversal(path)
        return (
            f"{self._get_webdav_base_path()}/{encode_dav_path(safe_path.lstrip('/'))}"
        )

    async def delete_resource(self, path: str) -> Dict[str, Any]:
        """Delete a resource (file or directory) via WebDAV DELETE."""
        await self._ensure_principal_id()
        # Ensure path ends with a slash if it's a directory
        if not path.endswith("/"):
            path_with_slash = f"{path}/"
        else:
            path_with_slash = path

        webdav_path = self._webdav_path(path_with_slash)
        logger.debug("Deleting WebDAV resource: %s", webdav_path)

        try:
            # First try a PROPFIND to verify resource exists
            propfind_headers = {"Depth": "0"}
            try:
                propfind_resp = await self._make_request(
                    "PROPFIND", webdav_path, headers=propfind_headers
                )
                logger.debug(
                    "Resource exists check status: %s", propfind_resp.status_code
                )
            except HTTPStatusError as e:
                if e.response.status_code == 404:
                    logger.debug(
                        "Resource '%s' doesn't exist, no deletion needed", path
                    )
                    return {"status_code": 404}
                # For other errors, continue with deletion attempt

            # Proceed with deletion
            response = await self._make_request("DELETE", webdav_path)
            logger.debug("Successfully deleted WebDAV resource '%s'", path)
            return {"status_code": response.status_code}

        except HTTPStatusError as e:
            if e.response.status_code == 404:
                logger.debug("Resource '%s' not found, no deletion needed", path)
                return {"status_code": 404}
            else:
                logger.error("HTTP error deleting WebDAV resource '%s': %s", path, e)
                raise e
        except Exception as e:
            logger.error("Unexpected error deleting WebDAV resource '%s': %s", path, e)
            raise e

    async def cleanup_old_attachment_directory(
        self, note_id: int, old_category: str
    ) -> Dict[str, Any]:
        """Remove the husk left at a note's old category after a category change.

        Only removes the directory if it is EMPTY. The Notes app relocates
        ``.attachments.<note_id>`` to the new category itself as part of the
        category change, so by the time this runs the old path is normally
        already gone. Anything still *in* it is live attachment data the server
        has not moved yet — deleting that would destroy the user's attachments
        rather than tidy up after them, and the directory the caller wants gone
        would take the files with it.
        """
        old_category_path_part = f"{old_category}/" if old_category else ""
        old_attachment_dir_path = (
            f"Notes/{old_category_path_part}.attachments.{note_id}/"
        )

        logger.debug(
            "Cleaning up old attachment directory: %s", old_attachment_dir_path
        )
        try:
            try:
                remaining = await self.list_directory(old_attachment_dir_path)
            except HTTPStatusError as e:
                if e.response.status_code != 404:
                    raise
                # Already gone (the normal case — the server moved it). Fall
                # through to the DELETE, which no-ops on 404.
                remaining = []

            if remaining:
                logger.warning(
                    "Refusing to delete old attachment directory %s for note %s: "
                    "it still holds %d item(s), so the server has not relocated "
                    "them to the new category yet. Leaving it in place — deleting "
                    "it here would destroy those attachments.",
                    old_attachment_dir_path,
                    note_id,
                    len(remaining),
                )
                # 412: we refused because the "directory is empty" precondition
                # did not hold. Keeps the {"status_code": int} shape callers see.
                return {"status_code": 412, "deleted": False}

            # ponytail: probe-then-delete, not an atomic conditional delete —
            # a write into this old path between the two calls would still be
            # removed. WebDAV has no "delete only if empty" (DELETE on a
            # collection is always infinite-depth), so closing it means an
            # If-Match on the collection etag. Not worth it for a window that
            # needs someone writing into the *previous* category of a note that
            # just moved; upgrade if that ever shows up in practice.
            delete_result = await self.delete_resource(path=old_attachment_dir_path)
            logger.debug("Cleanup result: %s", delete_result)
            return delete_result
        except Exception as e:
            logger.error("Error during cleanup of old attachment directory: %s", e)
            raise e

    async def cleanup_note_attachments(
        self, note_id: int, category: str
    ) -> Dict[str, Any]:
        """Clean up attachment directory for a specific note and category."""
        cat_path_part = f"{category}/" if category else ""
        attachment_dir_path = f"Notes/{cat_path_part}.attachments.{note_id}/"

        logger.debug(
            "Cleaning up attachments for note %s in category '%s'", note_id, category
        )
        try:
            delete_result = await self.delete_resource(path=attachment_dir_path)
            logger.debug("Cleanup result for note %s: %s", note_id, delete_result)
            return delete_result
        except Exception as e:
            logger.error("Failed cleaning up attachments for note %s: %s", note_id, e)
            raise e

    async def add_note_attachment(
        self,
        note_id: int,
        filename: str,
        content: bytes,
        category: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Add/Update an attachment to a note via WebDAV PUT."""
        await self._ensure_principal_id()
        # Construct paths based on provided category. Encode via _webdav_path so
        # categories/filenames with '#', commas or spaces don't truncate/404.
        category_path_part = f"{category}/" if category else ""
        attachment_dir_segment = f".attachments.{note_id}"
        parent_dir_webdav_rel_path = (
            f"Notes/{category_path_part}{attachment_dir_segment}"
        )
        parent_dir_path = self._webdav_path(parent_dir_webdav_rel_path)
        attachment_path = self._webdav_path(f"{parent_dir_webdav_rel_path}/{filename}")

        logger.debug("Uploading attachment '%s' for note %s", filename, note_id)

        if not mime_type:
            mime_type, _ = mimetypes.guess_type(filename)
            if not mime_type:
                mime_type = "application/octet-stream"

        headers = {"Content-Type": mime_type}
        try:
            # First check if we can access WebDAV at all
            notes_dir_path = self._webdav_path("Notes")
            propfind_headers = {"Depth": "0"}
            notes_dir_response = await self._make_request(
                "PROPFIND", notes_dir_path, headers=propfind_headers
            )

            if notes_dir_response.status_code == 401:
                logger.error("WebDAV authentication failed for Notes directory")
                raise HTTPStatusError(
                    f"Authentication error accessing WebDAV Notes directory: {notes_dir_response.status_code}",
                    request=notes_dir_response.request,
                    response=notes_dir_response,
                )
            elif notes_dir_response.status_code >= 400:
                logger.error(
                    "Error accessing WebDAV Notes directory: %s",
                    notes_dir_response.status_code,
                )
                notes_dir_response.raise_for_status()

            # Ensure the parent directory exists using MKCOL
            mkcol_response = await self._make_request("MKCOL", parent_dir_path)

            # MKCOL should return 201 Created or 405 Method Not Allowed (if directory already exists)
            if mkcol_response.status_code not in [201, 405]:
                logger.error(
                    "Unexpected status code %s when creating attachments directory",
                    mkcol_response.status_code,
                )
                mkcol_response.raise_for_status()

            # Proceed with the PUT request
            response = await self._make_request(
                "PUT", attachment_path, content=content, headers=headers
            )
            response.raise_for_status()
            logger.debug(
                "Successfully uploaded attachment '%s' to note %s", filename, note_id
            )
            return {"status_code": response.status_code}

        except HTTPStatusError as e:
            logger.error(
                "HTTP error uploading attachment '%s' to note %s: %s",
                filename,
                note_id,
                e,
            )
            raise e
        except Exception as e:
            logger.error(
                "Unexpected error uploading attachment '%s' to note %s: %s",
                filename,
                note_id,
                e,
            )
            raise e

    async def get_note_attachment(
        self,
        note_id: int,
        filename: str,
        category: Optional[str] = None,
        *,
        max_bytes: int | None = None,
    ) -> Tuple[bytes, str]:
        """Fetch a specific attachment from a note via WebDAV GET.

        ``max_bytes`` streams the body instead of buffering it and raises
        :class:`OversizeDownload` as soon as more than that many bytes are
        advertised (``Content-Length``) or have arrived, so an oversized
        attachment is never held in memory whole.
        """
        await self._ensure_principal_id()
        category_path_part = f"{category}/" if category else ""
        attachment_dir_segment = f".attachments.{note_id}"
        attachment_path = self._webdav_path(
            f"Notes/{category_path_part}{attachment_dir_segment}/{filename}"
        )

        logger.debug("Fetching attachment '%s' for note %s", filename, note_id)

        try:
            if max_bytes is not None:
                content, mime_type, _ = await self._read_capped(
                    attachment_path, filename, max_bytes
                )
                logger.debug(
                    "Successfully fetched attachment '%s' (%s bytes)",
                    filename,
                    len(content),
                )
                return content, mime_type

            # File content: no buffered-response limit (callers that need one
            # pass ``max_bytes``, which streams with a cap above).
            response = await self._make_request(
                "GET", attachment_path, max_response_bytes=None
            )
            response.raise_for_status()

            content = _read_complete_body(response, filename)
            mime_type = response.headers.get("content-type", "application/octet-stream")

            logger.debug(
                "Successfully fetched attachment '%s' (%s bytes)",
                filename,
                len(content),
            )
            return content, mime_type

        except HTTPStatusError as e:
            if e.response.status_code == 404:
                logger.debug("Attachment '%s' not found for note %s", filename, note_id)
            else:
                logger.error(
                    "HTTP error fetching attachment '%s' for note %s: %s",
                    filename,
                    note_id,
                    e,
                )
            raise e
        except OversizeDownload:
            logger.debug(
                "Attachment '%s' for note %s exceeds %s bytes",
                filename,
                note_id,
                max_bytes,
            )
            raise
        except Exception as e:
            logger.error(
                "Unexpected error fetching attachment '%s' for note %s: %s",
                filename,
                note_id,
                e,
            )
            raise e

    async def _read_capped(
        self, dav_path: str, label: str, max_bytes: int
    ) -> Tuple[bytes, str, Optional[str]]:
        """Stream a GET into memory, refusing more than ``max_bytes``.

        Returns ``(content, content_type, etag)``; the etag is ``None`` when
        the server sent no ``ETag``. Raises :class:`OversizeDownload`
        before reading the body when ``Content-Length`` already exceeds the
        limit, and mid-body when the bytes that arrive do (the header can be
        absent or compressed), and :class:`httpx2.RemoteProtocolError` on a
        short read (#965).
        """
        async with self._stream_request("GET", dav_path) as response:
            content_type = response.headers.get(
                "content-type", "application/octet-stream"
            )
            etag = normalize_etag(response.headers.get("etag"))
            declared = _expected_content_length(response)
            if declared is not None and declared > max_bytes:
                raise OversizeDownload(
                    f"{label!r} is {declared} bytes, over the {max_bytes} byte limit",
                    size=declared,
                )
            buffer = bytearray()
            async for chunk in response.aiter_bytes():
                buffer.extend(chunk)
                if len(buffer) > max_bytes:
                    raise OversizeDownload(
                        f"Download of {label!r} exceeded {max_bytes} bytes "
                        f"(aborted after {len(buffer)})",
                        size=len(buffer),
                    )
            _verify_content_length(response, len(buffer), label)
        return bytes(buffer), content_type, etag

    async def list_directory(self, path: str = "") -> List[Dict[str, Any]]:
        """List files and directories in the specified path via WebDAV PROPFIND."""
        await self._ensure_principal_id()
        webdav_path = self._webdav_path(path)
        if not webdav_path.endswith("/"):
            webdav_path += "/"

        logger.debug("Listing directory: %s", path)

        # oc:fileid is requested alongside the DAV properties because it is the
        # only stable identity a browser link can use (/index.php/f/<id>); paths
        # move and rename. The search PROPFINDs below already ask for it.
        propfind_body = """<?xml version="1.0"?>
        <d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
            <d:prop>
                <d:displayname/>
                <d:getcontentlength/>
                <d:getcontenttype/>
                <d:getlastmodified/>
                <d:getetag/>
                <d:resourcetype/>
                <oc:fileid/>
            </d:prop>
        </d:propfind>"""

        headers = {"Depth": "1", "Content-Type": _XML_CONTENT_TYPE}

        try:
            response = await self._make_request(
                "PROPFIND", webdav_path, content=propfind_body, headers=headers
            )
            response.raise_for_status()

            # Parse the XML response
            root = ET.fromstring(response.content)
            items = []

            # Skip the first response (the directory itself)
            responses = root.findall(".//{DAV:}response")[1:]

            for response_elem in responses:
                href = response_elem.find(".//{DAV:}href")
                if href is None:
                    continue

                # Extract file/directory name from href. <d:href> is required by
                # RFC 3986 to be percent-encoded, so non-ASCII names arrive
                # encoded — decode before exposing to callers (issue #776).
                href_text = href.text or ""
                name = unquote(href_text.rstrip("/").split("/")[-1])
                if not name:
                    continue

                # Get properties
                propstat = response_elem.find(".//{DAV:}propstat")
                if propstat is None:
                    continue

                prop = propstat.find(".//{DAV:}prop")
                if prop is None:
                    continue

                # Determine if it's a directory
                resourcetype = prop.find(".//{DAV:}resourcetype")
                is_directory = (
                    resourcetype is not None
                    and resourcetype.find(".//{DAV:}collection") is not None
                )

                # Get other properties
                size_elem = prop.find(".//{DAV:}getcontentlength")
                size = (
                    int(size_elem.text)
                    if size_elem is not None and size_elem.text
                    else 0
                )

                content_type_elem = prop.find(".//{DAV:}getcontenttype")
                content_type = (
                    content_type_elem.text if content_type_elem is not None else None
                )

                modified_elem = prop.find(".//{DAV:}getlastmodified")
                modified = modified_elem.text if modified_elem is not None else None

                # Strip surrounding quotes to match every other etag path in
                # this client (a caller feeds this straight into write_file's
                # if_match, which re-adds the quotes for the If-Match header).
                etag_elem = prop.find(".//{DAV:}getetag")
                etag = (
                    normalize_etag(etag_elem.text)
                    if etag_elem is not None and etag_elem.text
                    else None
                )

                # Parsed defensively, unlike the sizes above: file_id only feeds
                # the deep link, so a server that ever returns a non-numeric one
                # should cost the caller that link, not the whole listing.
                fileid_elem = prop.find(".//{http://owncloud.org/ns}fileid")
                file_id = None
                if fileid_elem is not None and fileid_elem.text:
                    try:
                        file_id = int(fileid_elem.text)
                    except ValueError:
                        logger.warning(
                            "Ignoring non-numeric oc:fileid %r for %s",
                            fileid_elem.text,
                            name,
                        )

                items.append(
                    {
                        "name": name,
                        "path": f"{path.rstrip('/')}/{name}" if path else name,
                        "is_directory": is_directory,
                        "size": size if not is_directory else None,
                        "content_type": content_type,
                        "last_modified": modified,
                        "etag": etag,
                        "file_id": file_id,
                    }
                )

            logger.debug("Found %s items in directory: %s", len(items), path)
            return items

        except HTTPStatusError as e:
            # A missing directory is an expected outcome for callers that probe
            # before acting (see cleanup_old_attachment_directory), not a fault.
            if e.response.status_code == 404:
                logger.debug("Directory '%s' not found", webdav_path)
            else:
                logger.error("HTTP error listing directory '%s': %s", webdav_path, e)
            raise e
        except Exception as e:
            logger.error("Unexpected error listing directory '%s': %s", webdav_path, e)
            raise e

    async def stream_to_file(
        self,
        path: str,
        dest: Path,
        *,
        max_bytes: int | None = None,
        expected_type: str | None = None,
    ) -> Tuple[int, str, Optional[str]]:
        """Stream a WebDAV GET straight to ``dest``, never holding the whole body.

        :meth:`read_file` buffers the entire response (``response.content``), so
        peak memory scales with file size -- a 531 MB PDF OOMKilled an ingest
        worker mid-download. Streaming keeps resident memory at one chunk
        regardless of how large the document is.

        ``max_bytes`` aborts the transfer as soon as the limit is exceeded and
        removes the partial file. This is the guard that survives an absent or
        untrue ``Content-Length``: the pre-flight size gate can only act on what
        the server advertised at scan time, whereas this acts on what actually
        arrives.

        ``expected_type`` refuses any other media type once the response headers
        are in, before the body is read. Parameters such as ``charset`` are
        ignored.

        Returns ``(bytes_written, content_type, etag)`` -- the same triple
        :meth:`read_file` returns, so a caller that streams a document can still
        hand the etag back as ``write_file``'s ``if_match`` (or report it) without
        a second request. The etag is ``None`` if the server sent no ``ETag``.
        Raises :class:`OversizeDownload` if ``max_bytes`` is exceeded,
        :class:`UnexpectedContentType` if the file is not of ``expected_type``, or
        :class:`httpx2.RemoteProtocolError` on a short read (#965).
        """
        await self._ensure_principal_id()
        return await self._stream_dav_to_file(
            self._webdav_path(path),
            path,
            dest,
            max_bytes=max_bytes,
            expected_type=expected_type,
        )

    async def _stream_dav_to_file(
        self,
        dav_path: str,
        path: str,
        dest: Path,
        *,
        max_bytes: int | None = None,
        expected_type: str | None = None,
    ) -> Tuple[int, str, Optional[str]]:
        """Shared body of :meth:`stream_to_file` and :meth:`stream_version_to_file`.

        ``dav_path`` is the DAV URL path to GET; ``path`` is what the caller
        knows the resource as, used only in log and error messages.
        """
        logger.debug("Streaming file to %s: %s", dest, path)

        written = 0
        try:
            async with self._stream_request("GET", dav_path) as response:
                content_type = response.headers.get(
                    "content-type", "application/octet-stream"
                )
                media_type = content_type.split(";", 1)[0].strip().lower()
                if expected_type is not None and media_type != expected_type:
                    raise UnexpectedContentType(
                        f"{path!r} is {media_type!r}, not {expected_type!r}"
                    )
                etag = normalize_etag(response.headers.get("etag"))
                # anyio's async file wrapper, not pathlib.Path.open: the writes
                # run on a worker thread, so streaming a multi-hundred-MB
                # document does not block the event loop (and with it every other
                # in-flight job on this worker) for the duration of the download.
                async with await anyio.open_file(dest, "wb") as fh:
                    async for chunk in response.aiter_bytes():
                        written += len(chunk)
                        if max_bytes is not None and written > max_bytes:
                            raise OversizeDownload(
                                f"Download of {path!r} exceeded {max_bytes} bytes "
                                f"(aborted after {written})"
                            )
                        await fh.write(chunk)
                # Same short-read guard as the buffered path, against bytes
                # written rather than bytes held in memory.
                _verify_content_length(response, written, path)
        except BaseException:
            # Never leave a partial or over-cap file behind for the parser to
            # read as a valid (truncated) document.
            dest.unlink(missing_ok=True)
            raise

        logger.debug("Streamed '%s' to %s (%s bytes)", path, dest, written)
        return written, content_type, etag

    async def read_file(self, path: str) -> Tuple[bytes, str, Optional[str]]:
        """Read a file's content via WebDAV GET.

        Returns the ``ETag`` alongside the content so a caller that intends to
        write the file back can pass it as ``write_file``'s ``if_match`` and
        detect a concurrent edit (made e.g. directly in the Nextcloud web UI)
        instead of silently overwriting it -- there was previously no way for
        a caller to even notice that race. The etag is ``None`` if the server
        did not return an ``ETag`` header.
        """
        await self._ensure_principal_id()
        webdav_path = self._webdav_path(path)

        logger.debug("Reading file: %s", path)

        try:
            # File content: no buffered-response limit (see read_file_capped).
            response = await self._make_request(
                "GET", webdav_path, max_response_bytes=None
            )
            response.raise_for_status()

            content = _read_complete_body(response, path)
            content_type = response.headers.get(
                "content-type", "application/octet-stream"
            )
            etag = normalize_etag(response.headers.get("etag"))

            logger.debug("Successfully read file '%s' (%s bytes)", path, len(content))
            return content, content_type, etag

        except HTTPStatusError as e:
            logger.error("HTTP error reading file '%s': %s", path, e)
            raise e
        except Exception as e:
            logger.error("Unexpected error reading file '%s': %s", path, e)
            raise e

    async def read_file_capped(
        self, path: str, max_bytes: int
    ) -> Tuple[bytes, str, Optional[str]]:
        """Read a file like :meth:`read_file`, but never more than ``max_bytes``.

        The body is streamed and the transfer aborted with
        :class:`OversizeDownload` as soon as ``Content-Length`` or the bytes
        that arrive exceed the limit, so a wrong or missing listed size cannot
        put the whole file in memory. Returns ``(content, content_type, etag)``
        like :meth:`read_file`.
        """
        await self._ensure_principal_id()
        logger.debug("Reading file (capped at %s bytes): %s", max_bytes, path)
        return await self._read_capped(self._webdav_path(path), path, max_bytes)

    async def read_file_range(
        self, path: str, offset: int, length: int
    ) -> tuple[bytes, int | None, str | None]:
        """Read ``length`` bytes of a file from ``offset`` with a ranged GET.

        Returns ``(data, total_size, etag)``. ``data`` is shorter than
        ``length`` at the end of the file, and empty at or past it (416).
        ``total_size`` is None when the server doesn't say.

        A server that ignores ``Range`` answers 200 with the whole file, and the
        slice is cut from it: every page then costs a full download. Nextcloud's
        WebDAV honours ``Range``, so this is logged as unexpected.
        """
        await self._ensure_principal_id()
        try:
            response = await self._make_request(
                "GET",
                self._webdav_path(path),
                headers={"Range": f"bytes={offset}-{offset + length - 1}"},
                # File content, and a server that ignores Range sends it all.
                max_response_bytes=None,
            )
        except HTTPStatusError as e:
            if e.response.status_code != 416:
                raise
            # Range Not Satisfiable: an empty file, or offset at/past the end.
            # Content-Range: bytes */<total>
            return b"", _range_total(e.response), None
        data = _read_complete_body(response, path)
        etag = normalize_etag(response.headers.get("etag"))
        if response.status_code != 206:
            logger.warning(
                "Server ignored Range for %s (status %s); sliced the full body",
                path,
                response.status_code,
            )
            return data[offset : offset + length], len(data), etag
        return data, _range_total(response), etag

    async def get_preview(self, path: str, size: int) -> tuple[bytes, str]:
        """Fetch Nextcloud's preview of a file, scaled to fit ``size`` x ``size``.

        Uses ``GET /index.php/core/preview.png?file=<path>``, the route the
        Files app loads thumbnails from. Despite the name it answers with what
        the preview provider produces: JPEG for photos, PNG for images with
        transparency. Nextcloud keeps the aspect ratio (``a=1``), applies the
        EXIF orientation, never upscales, and only renders a few sizes,
        rounding the request up to the next one (256, 1024, or the largest
        preview the server allows).

        ``forceIcon=0`` and ``mimeFallback=false`` make a file without a
        preview provider answer 404 instead of a generic file-type icon.

        Args:
            path: File path relative to the user's files root.
            size: Requested bounding box edge, in pixels.

        Returns:
            ``(content, content_type)`` of the preview image.

        Raises:
            HTTPStatusError: 404 when the file does not exist or Nextcloud
                cannot render a preview for it.
        """
        response = await self._make_request(
            "GET",
            "/core/preview.png",
            max_response_bytes=None,  # Image content, not a listing.
            params={
                "file": "/" + path.lstrip("/"),
                "x": size,
                "y": size,
                "a": 1,
                "forceIcon": 0,
                "mimeFallback": "false",
            },
        )
        content = _read_complete_body(response, path)
        content_type = response.headers.get("content-type", "application/octet-stream")
        return content, content_type

    async def write_file(
        self,
        path: str,
        content: bytes,
        content_type: Optional[str] = None,
        if_match: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Write content to a file via WebDAV PUT.

        Every PUT is conditional: the write is fail-closed so an existing file
        is never silently overwritten. Exactly one precondition header is sent,
        chosen by ``if_match``:

        =================  ====================  ======================================
        ``if_match``       Header sent           Behaviour (412 = precondition failed)
        =================  ====================  ======================================
        ``None`` (default) ``If-None-Match: *``  Create-only. 412 if the path already
                                                 exists -- read it first to get an etag.
        an etag, e.g. abc  ``If-Match: "abc"``   Conditional overwrite. 412 if the file
                                                 changed since that etag (or is gone).
        ``"*"``            ``If-Match: *``       Force-overwrite an existing file. 412 if
                                                 it does not exist.
        =================  ====================  ======================================

        Args:
            path: Destination path.
            content: Raw bytes to write.
            content_type: MIME type (guessed from ``path`` if omitted).
            if_match: ``None`` to create a new file (fails if it exists); an
                etag from :meth:`read_file` to overwrite only if unchanged; or
                the literal ``"*"`` to force-overwrite an existing file.

        Returns:
            ``{"status_code": ...}`` on success. On a 412 (a precondition above
            failed) or a 423 (WebDAV lock held by another client, e.g. the file
            is open in the Nextcloud web editor), returns ``{"status_code": ...,
            "message": ...}`` instead of raising, matching ``move_resource``/
            ``copy_resource``'s handling of their own known conflict statuses
            -- both are conditions a caller should react to, not a transport
            failure. Any other error status still raises ``HTTPStatusError``.
        """
        await self._ensure_principal_id()
        webdav_path = self._webdav_path(path)

        logger.debug("Writing file: %s", path)

        if not content_type:
            content_type, _ = mimetypes.guess_type(path)
            if not content_type:
                content_type = "application/octet-stream"

        headers = {"Content-Type": content_type}
        # Always send a precondition so a write can never silently clobber an
        # existing file. The server (Sabre checkPreconditions) evaluates it
        # atomically before the PUT, so this is race-free.
        headers.update(_write_precondition_header(if_match))

        try:
            response = await self._make_request(
                "PUT", webdav_path, content=content, headers=headers
            )
            response.raise_for_status()

            logger.debug("Successfully wrote file '%s'", path)
            # Surface the new etag so a read-modify-write loop can chain writes
            # without a re-GET. Nextcloud also sends OC-ETag; prefer the standard
            # header and fall back. May be None if a proxy stripped both, in
            # which case the caller must re-read before its next conditional
            # write.
            return {
                "status_code": response.status_code,
                "etag": normalize_etag(
                    response.headers.get("etag") or response.headers.get("oc-etag")
                ),
            }

        except HTTPStatusError as e:
            # 412/423 are actionable conflicts the caller must handle -> return
            # a structured result. Anything else is a genuine transport error.
            conflict = _write_conflict_result(if_match, e.response.status_code, path)
            if conflict is not None:
                return conflict
            logger.error("HTTP error writing file '%s': %s", path, e)
            raise e
        except Exception as e:
            logger.error("Unexpected error writing file '%s': %s", path, e)
            raise e

    async def create_directory(
        self, path: str, recursive: bool = False
    ) -> Dict[str, Any]:
        """Create a directory via WebDAV MKCOL."""
        await self._ensure_principal_id()
        webdav_path = self._webdav_path(path)
        if not webdav_path.endswith("/"):
            webdav_path += "/"

        logger.debug("Creating directory: %s", path)

        try:
            response = await self._make_request("MKCOL", webdav_path)
            response.raise_for_status()

            logger.debug("Successfully created directory '%s'", path)
            return {"status_code": response.status_code}

        except HTTPStatusError as e:
            # Method Not Allowed - directory already exists
            if e.response.status_code == 405:
                logger.debug("Directory '%s' already exists", path)
                return {"status_code": 405, "message": "Directory already exists"}

            # File Conflict - parent directory does not exist
            if e.response.status_code == 409 and recursive:
                # Extract parent directory path
                path_parts = path.strip("/").split("/")
                if len(path_parts) > 1:
                    parent_dir = "/".join(path_parts[:-1])
                    logger.debug(
                        "Parent directory '%s' doesn't exist, creating recursively",
                        parent_dir,
                    )
                    await self.create_directory(parent_dir, recursive)
                    # Now try to create the original directory again
                    return await self.create_directory(path, recursive)
                else:
                    # This shouldn't happen for single-level directories under root
                    logger.error("409 conflict for single-level directory '%s'", path)
                    raise e

            logger.error("HTTP error creating directory '%s': %s", path, e)
            raise e
        except Exception as e:
            logger.error("Unexpected error creating directory '%s': %s", path, e)
            raise e

    @staticmethod
    def _transfer_conflict_result(
        status_code: int,
        if_destination_match: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """Map a known MOVE/COPY conflict status to a structured result, else None.

        Mirrors ``_write_conflict_result``. ``None`` means "not a conflict we
        model" — the caller re-raises.

        404 and 412 mean different things depending on whether a destination etag
        was sent, because sabre resolves the tagged ``If:`` URI with
        ``getNodeForPath``: a missing destination raises NotFound and surfaces as
        404, not 412.
        """
        if status_code == 404:
            if if_destination_match is not None:
                return {
                    "status_code": 404,
                    "message": (
                        "Source not found, or the destination whose etag was "
                        "asserted does not exist (an If: condition naming a "
                        "missing URI yields 404, not 412)."
                    ),
                }
            return {"status_code": 404, "message": "Source resource not found"}
        if status_code == 412:
            if if_destination_match is not None:
                return {
                    "status_code": 412,
                    "message": (
                        "Destination changed since that etag was read — re-read "
                        "it before retrying. Note the etag condition applies to "
                        "files only: a directory destination always fails this "
                        "check."
                    ),
                }
            return {
                "status_code": 412,
                "message": "Destination already exists and overwrite is false",
            }
        if status_code == 409:
            return {
                "status_code": 409,
                "message": "Parent directory of destination doesn't exist",
            }
        return None

    async def _transfer_resource(
        self,
        method: str,
        source_path: str,
        destination_path: str,
        overwrite: bool = False,
        *,
        if_destination_match: Optional[str] = None,
        send_once: bool = False,
        on_send: Callable[[], None] | None = None,
    ) -> Dict[str, Any]:
        """Shared implementation of WebDAV MOVE and COPY.

        The two verbs differ only in the HTTP method and log wording — path
        normalisation, header construction, the destination precondition and the
        conflict mapping are identical, so they live here rather than being
        maintained (and drifting) in two places.

        ``send_once``: no retry, and a 5xx answer or a request that was sent
        but got no answer is returned as ``unclear`` (it may have been carried
        out: a retry would then meet our own copy). A request that certainly
        never reached the server still raises. ``on_send`` is called right
        before the request goes out.
        """
        await self._ensure_principal_id()
        source_webdav_path = self._webdav_path(source_path)
        destination_webdav_path = self._webdav_path(destination_path)

        # Ensure paths have consistent trailing slashes for directories
        if source_path.endswith("/") and not destination_path.endswith("/"):
            destination_webdav_path += "/"
        elif not source_path.endswith("/") and destination_path.endswith("/"):
            source_webdav_path += "/"

        logger.debug(
            "%s resource from '%s' to '%s'", method, source_path, destination_path
        )

        _validate_destination_precondition(if_destination_match, overwrite)

        # Destination and If: are headers, so httpx2 does not add the base_url
        # subpath to them the way it does for the request URL.
        destination_uri = self._dav_header_uri(destination_webdav_path)
        headers = {
            "Destination": destination_uri,
            "Overwrite": "T" if overwrite else "F",
        }
        if if_destination_match is not None:
            headers.update(
                _destination_precondition_header(destination_uri, if_destination_match)
            )
        if on_send is not None:
            on_send()
        try:
            response = await self._make_request(
                method,
                source_webdav_path,
                headers=headers,
                **({"send_once": True} if send_once else {}),
            )
        except HTTPStatusError as e:
            response = e.response
        except _NOT_SENT:
            raise
        except Exception as e:
            if send_once:
                return {
                    "status_code": None,
                    "unclear": True,
                    "message": f"Nextcloud did not answer the {method} "
                    f"({type(e).__name__})",
                }
            logger.error(
                "Unexpected error on %s from '%s' to '%s': %s",
                method,
                source_path,
                destination_path,
                e,
            )
            raise
        if send_once and response.status_code >= 500:
            return {
                "status_code": response.status_code,
                "unclear": True,
                "message": f"Nextcloud answered the {method} with "
                f"{response.status_code}",
            }
        return self._transfer_outcome(
            method, source_path, destination_path, if_destination_match, response
        )

    def _transfer_outcome(
        self,
        method: str,
        source_path: str,
        destination_path: str,
        if_destination_match: Optional[str],
        response: Response,
    ) -> Dict[str, Any]:
        """The result of a MOVE or COPY from its answer: conflicts or raise."""
        if 200 <= response.status_code < 300:
            logger.debug(
                "%s succeeded from '%s' to '%s'", method, source_path, destination_path
            )
            return {"status_code": response.status_code}
        conflict = self._transfer_conflict_result(
            response.status_code, if_destination_match
        )
        if conflict is not None:
            logger.debug(
                "%s conflict (%s) from '%s' to '%s'",
                method,
                response.status_code,
                source_path,
                destination_path,
            )
            return conflict
        try:
            response.raise_for_status()
        except HTTPStatusError as e:
            logger.error(
                "HTTP error on %s from '%s' to '%s': %s",
                method,
                source_path,
                destination_path,
                e,
            )
            raise
        return {"status_code": response.status_code}

    async def move_resource(
        self,
        source_path: str,
        destination_path: str,
        overwrite: bool = False,
        *,
        if_destination_match: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Move or rename a resource (file or directory) via WebDAV MOVE.

        Args:
            source_path: The path of the file or directory to move
            destination_path: The new path for the file or directory
            overwrite: Whether to overwrite the destination if it exists
            if_destination_match: Optional ETag of the destination. When given,
                the move replaces the destination only if it is still that exact
                version, closing the window where ``overwrite=True`` clobbers a
                file someone else changed in the meantime.

                Requires ``overwrite=True`` (the two are contradictory otherwise)
                and does not accept ``"*"``; both raise ``ValueError``.

                Two limitations, both from sabre/dav and neither hideable: the
                etag condition is evaluated only for files
                (``$node instanceof IFile``), so a **directory** destination
                always fails it with 412; and an ``If:`` condition naming a URI
                that does not exist yields **404, not 412**.

        Returns:
            Dict with status_code and optional message
        """
        return await self._transfer_resource(
            "MOVE",
            source_path,
            destination_path,
            overwrite,
            if_destination_match=if_destination_match,
        )

    async def copy_resource(
        self,
        source_path: str,
        destination_path: str,
        overwrite: bool = False,
        *,
        if_destination_match: Optional[str] = None,
        send_once: bool = False,
    ) -> Dict[str, Any]:
        """Copy a resource (file or directory) via WebDAV COPY.

        Args:
            source_path: The path of the file or directory to copy
            destination_path: The destination path for the copy
            overwrite: Whether to overwrite the destination if it exists
            if_destination_match: Optional ETag of the destination. When given,
                the copy replaces the destination only if it is still that exact
                version, closing the window where ``overwrite=True`` clobbers a
                file someone else changed in the meantime.

                Requires ``overwrite=True`` (the two are contradictory otherwise)
                and does not accept ``"*"``; both raise ``ValueError``.

                Two limitations, both from sabre/dav and neither hideable: the
                etag condition is evaluated only for files
                (``$node instanceof IFile``), so a **directory** destination
                always fails it with 412; and an ``If:`` condition naming a URI
                that does not exist yields **404, not 412**.

            send_once: Send once, never again: a 5xx or a missing answer is
                returned with ``unclear`` True, since the copy may have been
                made.

        Returns:
            Dict with status_code and optional message (and ``unclear``)
        """
        return await self._transfer_resource(
            "COPY",
            source_path,
            destination_path,
            overwrite,
            if_destination_match=if_destination_match,
            send_once=send_once,
        )

    async def search_files(
        self,
        scope: str = "",
        where_conditions: Optional[str] = None,
        properties: Optional[List[str]] = None,
        order_by: Optional[List[Tuple[str, str]]] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Search for files using WebDAV SEARCH method (RFC 5323).

        Args:
            scope: Directory path to search in (empty string for user root)
            where_conditions: XML string for where clause conditions
            properties: List of property names to retrieve (defaults to basic set)
            order_by: List of (property, direction) tuples for sorting, e.g. [("getlastmodified", "descending")]
            limit: Maximum number of results to return
            offset: Number of leading results to skip (``<sd:firstresult>``). Note
                that not every Nextcloud release honours offset paging; callers
                that need guaranteed completeness should use ``search_files_all``,
                which detects an ignored offset and falls back.

        Returns:
            List of file/directory dictionaries with requested properties
        """
        # The scope goes into a <d:href>, not through _webdav_path, so it needs
        # the same '..' guard here (GHSA-hm6h-w267-3m7j).
        _reject_path_traversal(scope)
        await self._ensure_principal_id()
        # Default properties if not specified
        if properties is None:
            properties = [
                "displayname",
                "getcontentlength",
                "getcontenttype",
                "getlastmodified",
                "resourcetype",
                "getetag",
            ]

        # Build the SEARCH request XML
        search_body = self._build_search_xml(
            scope=scope,
            where_conditions=where_conditions,
            properties=properties,
            order_by=order_by,
            limit=limit,
            offset=offset,
        )

        # The SEARCH endpoint is at the dav root
        search_path = "/remote.php/dav/"

        headers = {"Content-Type": _XML_CONTENT_TYPE}

        logger.debug("Searching files in scope: %s", scope)

        try:
            response = await self._make_request(
                "SEARCH", search_path, content=search_body, headers=headers
            )
            response.raise_for_status()

            # Parse the XML response
            results = self._parse_search_response(response.content, scope)

            logger.debug("Search returned %s results", len(results))
            return results

        except HTTPStatusError as e:
            # Surface the server's actual reason: Nextcloud/Sabre returns an XML
            # error body (e.g. "<s:message>...</s:message>") that pinpoints the
            # cause — far more actionable than the generic httpx2
            # "Client error '400 Bad Request' for url '.../dav/'" string. A 400
            # here almost always means a malformed SEARCH body (commonly an
            # un-escaped character in the scope path).
            detail = (e.response.text or "").strip().replace("\n", " ")
            logger.error(
                "WebDAV SEARCH failed: HTTP %s for scope %r — %s",
                e.response.status_code,
                scope or "<user root>",
                detail[:500] or "(empty response body)",
            )
            raise e
        except Exception as e:
            logger.error(
                "Unexpected error during WebDAV SEARCH (scope %r): %s", scope, e
            )
            raise e

    async def search_files_all(
        self,
        scope: str = "",
        where_conditions: Optional[str] = None,
        properties: Optional[List[str]] = None,
        order_by: Optional[List[Tuple[str, str]]] = None,
        page_size: int = WEBDAV_SEARCH_PAGE_SIZE,
        max_results: int = WEBDAV_SEARCH_MAX_RESULTS,
    ) -> List[Dict[str, Any]]:
        """Fetch the *complete* SEARCH result set, paging past the server default.

        A plain ``search_files`` with no ``limit`` returns only Nextcloud's default
        page (~100), silently dropping the rest of a large folder. This method pages
        with ``<sd:firstresult>`` until a short page signals the end. If the server
        ignores the offset (a page repeats results already seen), it falls back to a
        single fetch with an explicit large ``nresults`` so completeness never depends
        on offset support.

        Args:
            scope: Directory path to search in (empty string for user root)
            where_conditions: XML where-clause conditions
            properties: Properties to retrieve (must include ``fileid`` for dedup)
            order_by: Optional sort order
            page_size: Results requested per page
            max_results: Hard ceiling; crossing it logs a truncation warning and
                increments ``webdav_search_truncated_total``

        Returns:
            All matching file/directory dicts, de-duplicated by file id / path.
        """
        paged = await self._search_offset_paged(
            scope, where_conditions, properties, order_by, page_size, max_results
        )
        # ``None`` signals the server ignored the offset (or an offset page
        # failed) -- fetch everything in one bounded request instead.
        if paged is None:
            return await self._single_fetch_fallback(
                scope, where_conditions, properties, order_by, max_results
            )
        self._warn_if_truncated(len(paged), scope, max_results)
        return paged[:max_results]

    async def _search_offset_paged(
        self,
        scope: str,
        where_conditions: Optional[str],
        properties: Optional[List[str]],
        order_by: Optional[List[Tuple[str, str]]],
        page_size: int,
        max_results: int,
    ) -> Optional[List[Dict[str, Any]]]:
        """Page the SEARCH with ``<sd:firstresult>`` until exhausted.

        Returns the accumulated rows, or ``None`` when the server ignores the
        offset (a page repeats already-seen rows, or an offset page errors) and
        the caller should fall back to a single bounded fetch.
        """

        def _key(item: Dict[str, Any]) -> Any:
            # file_id is globally unique; path is the stable fallback when a
            # producer omits fileid. ``id(item)`` is a last resort so an item
            # missing both never collapses into another under a shared ``None``
            # key (which would silently drop rows from the result set).
            # ``is not None`` rather than truthiness so a (hypothetical)
            # file_id of 0 isn't treated as absent.
            file_id = item.get("file_id")
            if file_id is not None:
                return file_id
            return item.get("path") or id(item)

        results: List[Dict[str, Any]] = []
        seen: set[Any] = set()
        offset = 0

        while len(results) < max_results:
            try:
                page = await self.search_files(
                    scope=scope,
                    where_conditions=where_conditions,
                    properties=properties,
                    order_by=order_by,
                    limit=page_size,
                    offset=offset,
                )
            except ResponseTooLarge:
                # A page too large to buffer says nothing about offset support,
                # and the single fetch would be larger still. Never fall back
                # or return the rows so far: a partial listing would read as
                # deleted files.
                raise
            except Exception:
                # A failure on the very first page is a real error, not a
                # paging quirk -- surface it. A later page failing means offset
                # paging is unusable; signal a fallback rather than lose the tail.
                if offset == 0:
                    raise
                logger.warning(
                    "WebDAV SEARCH offset page failed for scope %r; "
                    "falling back to single fetch",
                    scope,
                    exc_info=True,
                )
                return None

            if not page:
                break

            fresh = [item for item in page if _key(item) not in seen]

            # Server ignored the offset (returned an already-seen page); signal
            # the caller to re-fetch in one bounded request. The accumulated
            # ``results`` are intentionally discarded -- the single fetch is
            # authoritative and re-returns them, so nothing is lost.
            if offset > 0 and not fresh:
                logger.warning(
                    "WebDAV SEARCH ignored offset for scope %r; "
                    "falling back to single fetch (limit=%d)",
                    scope,
                    max_results,
                )
                return None

            for item in fresh:
                seen.add(_key(item))
                results.append(item)

            # A short page means we've reached the end of the result set.
            if len(page) < page_size:
                break

            offset += page_size

        return results

    async def _single_fetch_fallback(
        self,
        scope: str,
        where_conditions: Optional[str],
        properties: Optional[List[str]],
        order_by: Optional[List[Tuple[str, str]]],
        max_results: int,
    ) -> List[Dict[str, Any]]:
        """Single SEARCH with a large explicit ``nresults`` (offset-free fallback)."""
        results = await self.search_files(
            scope=scope,
            where_conditions=where_conditions,
            properties=properties,
            order_by=order_by,
            limit=max_results,
        )
        self._warn_if_truncated(len(results), scope, max_results)
        return results

    @staticmethod
    def _warn_if_truncated(count: int, scope: str, max_results: int) -> None:
        """Warn + count when a SEARCH hit the ceiling, so a cap is never silent."""
        if count >= max_results:
            instrumentation.hooks.on_scan_truncated()
            logger.warning(
                "WebDAV SEARCH reached max_results=%d for scope %r; "
                "results may be truncated -- raise WEBDAV_SEARCH_MAX_RESULTS",
                max_results,
                scope,
            )

    def _build_search_xml(
        self,
        scope: str,
        where_conditions: Optional[str],
        properties: List[str],
        order_by: Optional[List[Tuple[str, str]]],
        limit: Optional[int],
        offset: Optional[int] = None,
    ) -> str:
        """Build the XML body for a SEARCH request."""
        # Construct the scope path
        principal = self._principal_or_username()
        scope_path = f"/files/{principal}"
        if scope:
            scope_path = f"{scope_path}/{scope.lstrip('/')}"
        # XML-escape before embedding in <d:href>: a folder whose name contains
        # '&', '<' or '>' (e.g. "Reports & Plans") otherwise produces a malformed
        # SEARCH body that Nextcloud's Sabre/DAV parser rejects with 400 Bad
        # Request — silently skipping that folder and all of its descendants
        # during the tag-based indexing walk. Escaping keeps the path literal
        # (Sabre unescapes it back), matching how folders without special
        # characters already resolve.
        scope_href = xml_escape(scope_path)

        # Build property list
        prop_xml = "\n".join([self._property_to_xml(prop) for prop in properties])

        # Build where clause. An *empty* ``<d:where>`` is not a match-all:
        # Nextcloud answers it with ``500`` and a Sabre ``TypeError`` document
        # (verified against 32.0.14). So an unfiltered search -- "everything
        # under this folder", the most obvious call an MCP client can make --
        # needs an explicit predicate that holds for every row instead.
        # ``displayname LIKE '%'`` is that predicate, and reuses the operator
        # the filtered callers already build.
        where_xml = (where_conditions or "").strip() or (
            "<d:like><d:prop><d:displayname/></d:prop><d:literal>%</d:literal></d:like>"
        )

        # Build order by clause
        orderby_xml = ""
        if order_by:
            order_elements = []
            for prop, direction in order_by:
                prop_element = self._property_to_xml(prop)
                dir_element = (
                    "<d:ascending/>"
                    if direction.lower() == "ascending"
                    else "<d:descending/>"
                )
                order_elements.append(f"<d:order>{prop_element}{dir_element}</d:order>")
            orderby_xml = "\n".join(order_elements)
        else:
            orderby_xml = ""

        # Build limit clause. ``<d:nresults>`` caps the page size; ``<sd:firstresult>``
        # is the paging offset, in the searchdav namespace (see ``SEARCHDAV_NS``).
        # A server that still ignores it returns the first page again rather than
        # erroring -- ``search_files_all`` detects that non-progress and falls back
        # to a single bounded fetch.
        limit_parts = []
        if limit:
            limit_parts.append(f"<d:nresults>{limit}</d:nresults>")
        # ``is not None`` (not truthiness) so a future explicit offset=0 is
        # emitted rather than silently dropped.
        if offset is not None:
            limit_parts.append(f"<sd:firstresult>{offset}</sd:firstresult>")
        limit_xml = f"<d:limit>{''.join(limit_parts)}</d:limit>" if limit_parts else ""

        # Construct the full SEARCH XML
        search_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<d:searchrequest xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns" xmlns:sd="{SEARCHDAV_NS}">
    <d:basicsearch>
        <d:select>
            <d:prop>
                {prop_xml}
            </d:prop>
        </d:select>
        <d:from>
            <d:scope>
                <d:href>{scope_href}</d:href>
                <d:depth>infinity</d:depth>
            </d:scope>
        </d:from>
        <d:where>
            {where_xml}
        </d:where>
        <d:orderby>
            {orderby_xml}
        </d:orderby>
        {limit_xml}
    </d:basicsearch>
</d:searchrequest>"""

        return search_xml

    def _property_to_xml(self, prop: str) -> str:
        """Convert a property name to its XML element."""
        # Handle properties with namespace prefixes
        if prop.startswith("{"):
            # Already a full namespace
            namespace_end = prop.index("}")
            namespace = prop[1:namespace_end]
            local_name = prop[namespace_end + 1 :]

            # Map namespace URIs to prefixes
            ns_map = {
                "DAV:": "d",
                "http://owncloud.org/ns": "oc",  # NOSONAR(S5332) XML namespace URI, never fetched
                "http://nextcloud.org/ns": "nc",  # NOSONAR(S5332) XML namespace URI, never fetched
            }

            prefix = ns_map.get(namespace, "d")
            return f"<{prefix}:{local_name}/>"
        else:
            # Guess namespace based on common properties
            if prop in [
                "displayname",
                "getcontentlength",
                "getcontenttype",
                "getlastmodified",
                "resourcetype",
                "getetag",
                "quota-available-bytes",
                "quota-used-bytes",
            ]:
                return f"<d:{prop}/>"
            elif prop in [
                "fileid",
                "size",
                "permissions",
                "favorite",
                "tags",
                "owner-id",
                "owner-display-name",
                "share-types",
                "checksums",
                "comments-count",
                "comments-unread",
            ]:
                return f"<oc:{prop}/>"
            else:
                # Assume nc namespace for newer properties
                return f"<nc:{prop}/>"

    def _parse_search_response(
        self, xml_content: bytes, scope: str
    ) -> List[Dict[str, Any]]:
        """Parse the XML response from a SEARCH request."""
        root = ET.fromstring(xml_content)
        items = []

        # Process each response element
        responses = root.findall(".//{DAV:}response")

        for response_elem in responses:
            href = response_elem.find(".//{DAV:}href")
            if href is None:
                continue

            # Extract file/directory path from href. <d:href> is required by
            # RFC 3986 to be percent-encoded, so non-ASCII paths arrive
            # encoded — decode before exposing to callers (issue #776).
            href_text = unquote(href.text or "")
            # Remove the /remote.php/dav/files/<principal>/ prefix to get relative path.
            path_parts = href_text.split("/files/")
            if len(path_parts) > 1:
                # Get the path after the principal segment.
                path_after_user = "/".join(path_parts[1].split("/")[1:])
                relative_path = path_after_user.rstrip("/")
            else:
                relative_path = href_text.rstrip("/").split("/")[-1]

            # Get properties
            propstat = response_elem.find(".//{DAV:}propstat")
            if propstat is None:
                continue

            prop = propstat.find(".//{DAV:}prop")
            if prop is None:
                continue

            # Build item dictionary
            item = {"path": relative_path, "href": href_text}

            # Extract all properties
            for child in prop:
                tag = child.tag
                value = child.text

                # Remove namespace from tag
                if "}" in tag:
                    tag = tag.split("}", 1)[1]

                # Handle special properties
                if tag == "resourcetype":
                    item["is_directory"] = child.find(".//{DAV:}collection") is not None
                elif tag == "getcontentlength":
                    item["size"] = int(value) if value else 0
                elif tag == "displayname":
                    item["name"] = value
                elif tag == "getcontenttype":
                    item["content_type"] = value
                elif tag == "getlastmodified":
                    item["last_modified"] = value
                elif tag == "getetag":
                    item["etag"] = normalize_etag(value) if value else None
                elif tag == "fileid":
                    item["file_id"] = int(value) if value else None
                elif tag == "favorite":
                    item["is_favorite"] = value == "1"
                elif tag == "tags":
                    # Tags can be comma-separated or have multiple child elements
                    if value:
                        # Handle comma-separated tags
                        item["tags"] = [
                            t.strip() for t in value.split(",") if t.strip()
                        ]
                    else:
                        # Check for child tag elements (alternative format)
                        tag_elements = child.findall(".//{http://owncloud.org/ns}tag")
                        if tag_elements:
                            item["tags"] = [t.text for t in tag_elements if t.text]
                        else:
                            item["tags"] = []
                elif tag == "permissions":
                    item["permissions"] = value
                elif tag == "size":
                    # oc:size includes folder sizes
                    item["total_size"] = int(value) if value else 0
                else:
                    # Store other properties as-is
                    item[tag] = value

            items.append(item)

        return items

    async def find_by_name(
        self, pattern: str, scope: str = "", limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Find files by name pattern using LIKE matching.

        Args:
            pattern: Name pattern to search for (supports % wildcard)
            scope: Directory path to search in (empty string for user root)
            limit: Maximum number of results to return

        Returns:
            List of matching files/directories

        Examples:
            # Find all .txt files
            results = await find_by_name("%.txt")

            # Find files starting with "report"
            results = await find_by_name("report%")
        """
        where_conditions = like_predicate("d:displayname", pattern)

        return await self.search_files(
            scope=scope, where_conditions=where_conditions, limit=limit
        )

    async def find_by_type(
        self, mime_type: str, scope: str = "", limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Find files by MIME type.

        Args:
            mime_type: MIME type to search for (supports % wildcard, e.g., "image/%")
            scope: Directory path to search in (empty string for user root)
            limit: Maximum number of results to return

        Returns:
            List of matching files

        Examples:
            # Find all images
            results = await find_by_type("image/%")

            # Find all PDFs
            results = await find_by_type("application/pdf")

        Note:
            With ``limit=None`` this returns only Nextcloud's default SEARCH page
            (~100 results), so it truncates large folders. Use ``find_all_by_type``
            when complete coverage matters (e.g. building an indexing work-list).
        """
        where_conditions, properties = self._type_search_args(mime_type)
        return await self.search_files(
            scope=scope,
            where_conditions=where_conditions,
            properties=properties,
            limit=limit,
        )

    async def find_all_by_type(
        self, mime_type: str, scope: str = ""
    ) -> List[Dict[str, Any]]:
        """Find *all* files of a MIME type, paging past the SEARCH default page.

        Unlike ``find_by_type`` (single default-capped page), this pages the SEARCH
        to completion so a large tagged folder is fully discovered. Used by the
        vector-sync scanner's tagged-folder expansion, where a missed file means a
        document that is never indexed.

        Args:
            mime_type: MIME type to search for (supports % wildcard)
            scope: Directory path to search in (empty string for user root)

        Returns:
            All matching files (bounded by ``WEBDAV_SEARCH_MAX_RESULTS``).
        """
        where_conditions, properties = self._type_search_args(mime_type)
        return await self.search_files_all(
            scope=scope,
            where_conditions=where_conditions,
            properties=properties,
        )

    @staticmethod
    def _type_search_args(mime_type: str) -> Tuple[str, List[str]]:
        """Build the where-clause + property list for a MIME-type SEARCH."""
        # Escape so a caller-supplied MIME type can't break the SEARCH XML or
        # inject elements. All current callers pass literal strings, but this
        # keeps the boundary safe for any future user-supplied value.
        where_conditions = like_predicate("d:getcontenttype", mime_type)

        # fileid is required by callers like NextcloudClient.find_files_by_tag
        # that dedupe results by id; the default property set in search_files
        # omits it.
        properties = [
            "displayname",
            "getcontentlength",
            "getcontenttype",
            "getlastmodified",
            "resourcetype",
            "getetag",
            "fileid",
        ]
        return where_conditions, properties

    async def list_favorites(
        self, scope: str = "", limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """List all favorite files.

        Args:
            scope: Directory path to search in (empty string for user root)
            limit: Maximum number of results to return

        Returns:
            List of favorite files/directories

        Examples:
            # List all favorites
            results = await list_favorites()

            # List favorites in a specific folder
            results = await list_favorites(scope="Documents")
        """
        # Use REPORT method for favorites as it's more efficient
        # But we can also use SEARCH as fallback
        where_conditions = """
            <d:eq>
                <d:prop>
                    <oc:favorite/>
                </d:prop>
                <d:literal>1</d:literal>
            </d:eq>
        """

        # Request favorite property
        properties = [
            "displayname",
            "getcontentlength",
            "getcontenttype",
            "getlastmodified",
            "resourcetype",
            "getetag",
            "fileid",
            "favorite",
        ]

        return await self.search_files(
            scope=scope,
            where_conditions=where_conditions,
            properties=properties,
            limit=limit,
        )

    async def find_by_tag(
        self, tag_name: str, scope: str = "", limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Find files by tag name.

        DEPRECATED: Use NextcloudClient.find_files_by_tag() instead, which uses
        the proper OCS Tags API rather than WebDAV SEARCH.

        Args:
            tag_name: Tag to filter by (e.g., "vector-index")
            scope: Directory path to search in (empty string for user root)
            limit: Maximum number of results to return

        Returns:
            List of files/directories with the specified tag

        Examples:
            # Find all files tagged with "vector-index"
            results = await find_by_tag("vector-index")

            # Find tagged files in a specific folder
            results = await find_by_tag("vector-index", scope="Documents")
        """
        # Use LIKE for tag matching since tags can be comma-separated
        where_conditions = like_predicate("oc:tags", f"%{tag_name}%")

        # Request tag property along with standard properties
        properties = [
            "displayname",
            "getcontentlength",
            "getcontenttype",
            "getlastmodified",
            "resourcetype",
            "getetag",
            "fileid",
            "tags",
        ]

        return await self.search_files(
            scope=scope,
            where_conditions=where_conditions,
            properties=properties,
            limit=limit,
        )

    async def file_accessible_by_id(self, file_id: int) -> bool:
        """ACL-aware access check for a file by its global Nextcloud file ID.

        Used by verify-on-read (ADR-019). Searches the authenticated user's
        whole files tree — which *includes mounted shares* — via WebDAV SEARCH
        (RFC 5323) filtered on ``oc:fileid``, returning True iff the user can
        currently access the file.

        This is the only check that resolves shared files correctly:

        - :meth:`get_file_info` resolves a path under the caller's *own* root,
          so it 404s on a file shared into the caller's account (Nextcloud
          mounts received shares at the recipient's root by basename, a
          different path than the owner indexed).
        - The ``/remote.php/dav/meta/{id}/`` endpoint resolves only the user's
          *own* storage, so it 404s on shared files too.

        SEARCH-by-fileid handles all cases: owned files, directly-shared files,
        and files reachable via a shared parent folder (verified empirically).

        Args:
            file_id: Nextcloud internal (global) file ID.

        Returns:
            True if the user can access the file, False if it is not present
            in their tree (not owned and not shared with them).

        Raises:
            HTTPStatusError: On transport/server errors — callers treat these
                as transient (keep the result), not as a definitive denial.
        """
        where = (
            "<d:eq><d:prop><oc:fileid/></d:prop>"
            f"<d:literal>{int(file_id)}</d:literal></d:eq>"
        )
        results = await self.search_files(
            scope="",  # user's whole files tree, incl. mounted shares
            where_conditions=where,
            properties=["fileid"],
            limit=1,
        )
        return len(results) > 0

    async def find_files_by_ids(self, file_ids: list[int]) -> list[dict[str, Any]]:
        """The files among ``file_ids`` the user can currently reach.

        Batched form of :meth:`file_accessible_by_id`: one SEARCH over the
        user's whole files tree (incl. mounted shares) per ``FILE_ID_BATCH``
        ids, OR-ing an ``oc:fileid`` match per id. Each row carries ``file_id``,
        the user-relative ``path``, ``content_type`` and ``size``; an id absent from the
        result is not in the user's tree. Raises on transport/server errors,
        like ``file_accessible_by_id``.
        """
        found: list[dict[str, Any]] = []
        for start in range(0, len(file_ids), FILE_ID_BATCH):
            batch = file_ids[start : start + FILE_ID_BATCH]
            matches = "".join(
                "<d:eq><d:prop><oc:fileid/></d:prop>"
                f"<d:literal>{int(file_id)}</d:literal></d:eq>"
                for file_id in batch
            )
            # Headroom over len(batch): a file mounted at two paths (shared to
            # the user twice) returns one row per path. The constant is for small
            # batches: a lone id with two paths must not fill the page.
            limit = 2 * len(batch) + FILE_ID_HEADROOM
            page = await self.search_files(
                scope="",
                where_conditions=matches
                if len(batch) == 1
                else f"<d:or>{matches}</d:or>",
                properties=["fileid", "getcontenttype", "getcontentlength"],
                limit=limit,
            )
            if len(page) >= limit:
                # A full page may be truncated, and a missing row reads as
                # "inaccessible", which evicts a live file. Raise instead so
                # the caller fails open.
                raise RuntimeError(
                    f"SEARCH-by-fileid returned a full page ({limit} rows) "
                    f"for {len(batch)} ids; result may be truncated"
                )
            found += page
        return found

    async def get_fileid(self, path: str) -> str | None:
        """Return the Nextcloud fileid of a file/folder path, or None if absent.

        A Depth-0 ``PROPFIND`` for ``oc:fileid`` on the principal-scoped path.
        Used by the folder-ancestor resolver (ADR-033 Phase 3) to map an ancestor
        folder path to its canonical fileid — stable across every user who mounts
        a shared folder, which is what makes the folder-scope search filter
        user-agnostic. A 404 (path gone/inaccessible) returns None so callers
        degrade gracefully rather than aborting an index.
        """
        await self._ensure_principal_id()
        webdav_path = self._webdav_path(path)
        propfind_body = (
            '<?xml version="1.0"?>'
            '<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
            "<d:prop><oc:fileid/></d:prop></d:propfind>"
        )
        headers = {"Depth": "0", "Content-Type": _XML_CONTENT_TYPE}
        try:
            response = await self._make_request(
                "PROPFIND", webdav_path, content=propfind_body, headers=headers
            )
            response.raise_for_status()
        except HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise
        root = ET.fromstring(response.content)
        # Match oc:fileid by local name (namespace-agnostic) rather than a
        # namespace map, so the owncloud namespace URL is not embedded as a
        # standalone string literal (it stays only inside the request-body XML).
        for elem in root.iter():
            if isinstance(elem.tag, str) and elem.tag.rsplit("}", 1)[-1] == "fileid":
                text = (elem.text or "").strip()
                if text:
                    return text
        return None

    async def get_lock(self, path: str) -> dict[str, Any] | None:
        """Return the files_lock lock on ``path``, or None if it is not locked.

        A Depth-0 ``PROPFIND`` for the ``nc:lock*`` properties files_lock
        publishes. The result carries ``file_id``, ``owner_type`` (0 user,
        1 app, 2 token, as ``ILock::TYPE_*``) and ``editor`` (the app id for an
        app lock, e.g. ``text`` for the Text editor's session lock), so a
        caller can tell an editor's session lock from a lock a person set.
        """
        await self._ensure_principal_id()
        webdav_path = self._webdav_path(path)
        propfind_body = (
            '<?xml version="1.0"?>'
            '<d:propfind xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns"'
            ' xmlns:oc="http://owncloud.org/ns">'
            "<d:prop><nc:lock/><nc:lock-owner-type/><nc:lock-owner-editor/>"
            "<oc:fileid/></d:prop></d:propfind>"
        )
        headers = {"Depth": "0", "Content-Type": _XML_CONTENT_TYPE}
        response = await self._make_request(
            "PROPFIND", webdav_path, content=propfind_body, headers=headers
        )
        props: dict[str, str] = {}
        for elem in ET.fromstring(response.content).iter():
            if isinstance(elem.tag, str):
                name = elem.tag.rsplit("}", 1)[-1]
                if name in {"lock", "lock-owner-type", "lock-owner-editor", "fileid"}:
                    props.setdefault(name, (elem.text or "").strip())
        if props.get("lock") != "1":
            return None
        owner_type = props.get("lock-owner-type", "")
        file_id = props.get("fileid", "")
        return {
            "file_id": int(file_id) if file_id.isdigit() else None,
            "owner_type": int(owner_type) if owner_type.isdigit() else None,
            "editor": props.get("lock-owner-editor") or None,
        }

    async def release_lock(self, file_id: int) -> bool:
        """Release the files_lock lock on a file through the files_lock OCS API.

        files_lock lets the file's owner release any lock on it, including an
        app lock such as the Text editor's. Returns True when the file is
        unlocked afterwards (released now, or there was no lock: 412), False
        when files_lock refuses because this user may not release it (423).
        """
        try:
            await self._make_request(
                "DELETE",
                f"/ocs/v2.php/apps/files_lock/lock/{file_id}",
                headers=dict(OCS_REQUEST_HEADERS),
            )
        except HTTPStatusError as e:
            if e.response.status_code == 412:
                return True
            if e.response.status_code == 423:
                return False
            raise
        return True

    async def list_comments(
        self, file_id: int, *, limit: int = 20, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Return comments on a file, newest first.

        A ``REPORT`` carrying ``oc:filter-comments`` rather than a ``PROPFIND``:
        the report is the only form that takes ``limit``/``offset``, and a
        Depth-1 PROPFIND on the collection would return the entire thread.

        Args:
            file_id: Nextcloud file ID (see :meth:`get_fileid`).
            limit: Maximum comments to return.
            offset: How many of the newest comments to skip.

        Returns:
            One dict per comment, in the shape ``FileComment`` expects.
        """
        # The owncloud namespace stays inside the request body, never a
        # standalone string constant -- same reason as get_fileid, which matches
        # oc properties by local name rather than naming the URL (see
        # _dav_props_ok). A bare URL literal also trips Sonar's python:S5332.
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<oc:filter-comments xmlns:oc="http://owncloud.org/ns">'
            f"<oc:limit>{int(limit)}</oc:limit>"
            f"<oc:offset>{int(offset)}</oc:offset>"
            "</oc:filter-comments>"
        )
        response = await self._make_request(
            "REPORT",
            f"{_COMMENTS_PATH}/{int(file_id)}",
            content=body,
            headers={
                "Depth": "0",
                "Content-Type": _XML_CONTENT_TYPE,
            },
        )

        root = ET.fromstring(response.content)
        comments = []
        for response_elem in root.findall("{DAV:}response"):
            props = _dav_props_ok(response_elem)
            if not props:
                continue
            comment = _parse_comment_props(props)
            if comment is not None:
                comments.append(comment)

        logger.debug("Found %s comment(s) on file %s", len(comments), file_id)
        return comments

    async def create_comment(self, file_id: int, message: str) -> int | None:
        """Post a comment on a file and return the new comment's ID.

        Nextcloud answers ``201`` with an **empty body**, naming the new comment
        only in the ``Content-Location`` header — so the ID is read from there
        rather than by fetching the comment back.

        Mentions are the server's business: it parses ``@"username"`` out of the
        message when storing it and sends the notification itself.

        Args:
            file_id: Nextcloud file ID (see :meth:`get_fileid`).
            message: Comment text. The caller is expected to have checked it
                against Nextcloud's 1000-character limit.

        Returns:
            The new comment's ID, or None if the server named no location.
        """
        response = await self._make_request(
            "POST",
            f"{_COMMENTS_PATH}/{int(file_id)}",
            json={"actorType": "users", "verb": "comment", "message": message},
        )

        location = response.headers.get("Content-Location", "")
        comment_id = location.rstrip("/").rsplit("/", 1)[-1]
        try:
            return int(comment_id)
        except ValueError:
            logger.warning(
                "Comment created on file %s but Content-Location %r carries no id",
                file_id,
                location,
            )
            return None

    async def _get_file_info_by_id(self, file_id: int) -> Dict[str, Any]:
        """Get file information by Nextcloud file ID using WebDAV.

        Args:
            file_id: Nextcloud internal file ID

        Returns:
            File information dictionary with path, size, content_type, etc.

        Raises:
            HTTPStatusError: If file not found or request fails
        """
        # Nextcloud allows accessing files by ID via special meta endpoint
        meta_path = f"/remote.php/dav/meta/{file_id}/"

        propfind_body = """<?xml version="1.0"?>
        <d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
            <d:prop>
                <d:displayname/>
                <d:getcontentlength/>
                <d:getcontenttype/>
                <d:getlastmodified/>
                <d:resourcetype/>
                <d:getetag/>
                <oc:fileid/>
            </d:prop>
        </d:propfind>"""

        headers = {"Depth": "0", "Content-Type": _XML_CONTENT_TYPE}

        response = await self._make_request(
            "PROPFIND", meta_path, content=propfind_body, headers=headers
        )
        response.raise_for_status()

        # Parse the XML response
        root = ET.fromstring(response.content)
        responses = root.findall(".//{DAV:}response")

        if not responses:
            raise RuntimeError(f"File ID {file_id} not found")

        response_elem = responses[0]
        href = response_elem.find(".//{DAV:}href")
        if href is None:
            raise RuntimeError(f"No href in response for file ID {file_id}")

        propstat = response_elem.find(".//{DAV:}propstat")
        if propstat is None:
            raise RuntimeError(f"No propstat for file ID {file_id}")

        prop = propstat.find(".//{DAV:}prop")
        if prop is None:
            raise RuntimeError(f"No prop for file ID {file_id}")

        # Extract file path from displayname or construct from file ID
        displayname_elem = prop.find(".//{DAV:}displayname")
        name = (
            displayname_elem.text if displayname_elem is not None else f"file_{file_id}"
        )

        # Get file properties
        size_elem = prop.find(".//{DAV:}getcontentlength")
        size = int(size_elem.text) if size_elem is not None and size_elem.text else 0

        content_type_elem = prop.find(".//{DAV:}getcontenttype")
        content_type = content_type_elem.text if content_type_elem is not None else None

        modified_elem = prop.find(".//{DAV:}getlastmodified")
        modified = modified_elem.text if modified_elem is not None else None

        etag_elem = prop.find(".//{DAV:}getetag")
        etag = (
            normalize_etag(etag_elem.text)
            if etag_elem is not None and etag_elem.text
            else None
        )

        # Check if it's a directory
        resourcetype = prop.find(".//{DAV:}resourcetype")
        is_directory = (
            resourcetype is not None
            and resourcetype.find(".//{DAV:}collection") is not None
        )

        # Try to get actual file path - meta endpoint doesn't give us the real path
        # so we'll construct a reasonable path from the name
        # The calling code in NextcloudClient will have the context to determine the actual path
        file_info = {
            "name": name,
            "path": f"/{name}",  # Placeholder - caller should use WebDAV to get real path if needed
            "size": size,
            "content_type": content_type,
            "last_modified": modified,
            "etag": etag,
            "is_directory": is_directory,
            "file_id": file_id,
        }

        logger.debug("Retrieved file info for ID %s: %s", file_id, name)
        return file_info

    async def get_tag_by_name(self, tag_name: str) -> dict[str, Any] | None:
        """Get a system tag by its name via WebDAV.

        Args:
            tag_name: Name of the tag to find (case-sensitive)

        Returns:
            Tag dictionary if found, None otherwise
        """
        # Use WebDAV PROPFIND to list all systemtags
        propfind_body = """<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:prop>
    <oc:id/>
    <oc:display-name/>
    <oc:user-visible/>
    <oc:user-assignable/>
  </d:prop>
</d:propfind>"""

        response = await self._make_request(
            "PROPFIND",
            "/remote.php/dav/systemtags/",
            headers={
                "Depth": "1",
                "Content-Type": _XML_CONTENT_TYPE,
            },
            content=propfind_body,
        )
        # Redundant after _make_request (which raises on non-2xx) but
        # makes the contract explicit at the call site so a future
        # refactor of _make_request cannot silently feed an error body
        # into ET.fromstring below.
        response.raise_for_status()

        # Parse XML response
        root = ET.fromstring(response.content)
        ns = {
            "d": "DAV:",
            "oc": "http://owncloud.org/ns",  # NOSONAR(S5332) XML namespace URI, never fetched
        }

        for response_elem in root.findall("d:response", ns):
            href = response_elem.find("d:href", ns)
            if href is None or href.text == "/remote.php/dav/systemtags/":
                # Skip the collection itself
                continue

            propstat = response_elem.find("d:propstat", ns)
            if propstat is None:
                continue

            prop = propstat.find("d:prop", ns)
            if prop is None:
                continue

            # Extract tag properties
            tag_id_elem = prop.find("oc:id", ns)
            display_name_elem = prop.find("oc:display-name", ns)
            user_visible_elem = prop.find("oc:user-visible", ns)
            user_assignable_elem = prop.find("oc:user-assignable", ns)

            if display_name_elem is not None and display_name_elem.text == tag_name:
                tag_info = {
                    "id": int(tag_id_elem.text)
                    if tag_id_elem is not None and tag_id_elem.text is not None
                    else None,
                    "name": display_name_elem.text,
                    "userVisible": user_visible_elem.text.lower() == "true"
                    if user_visible_elem is not None
                    and user_visible_elem.text is not None
                    else True,
                    "userAssignable": user_assignable_elem.text.lower() == "true"
                    if user_assignable_elem is not None
                    and user_assignable_elem.text is not None
                    else True,
                }
                logger.debug("Found tag %r with ID %s", tag_name, tag_info["id"])
                return tag_info

        logger.debug("Tag %r not found", tag_name)
        return None

    async def get_files_by_tag(self, tag_id: int) -> list[dict[str, Any]]:
        """Get all files tagged with a specific system tag via WebDAV REPORT.

        Args:
            tag_id: Numeric ID of the tag

        Returns:
            List of file info dictionaries with path, size, content_type, etc.
        """
        await self._ensure_principal_id()
        # Use WebDAV REPORT method with systemtag filter. resourcetype is
        # included so callers can distinguish folders from files (needed for
        # recursive exclusion of tagged directories — see issue #710).
        report_body = f"""<?xml version="1.0"?>
<oc:filter-files xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns">
  <d:prop>
    <oc:fileid/>
    <d:displayname/>
    <d:getcontentlength/>
    <d:getcontenttype/>
    <d:getlastmodified/>
    <d:getetag/>
    <d:resourcetype/>
  </d:prop>
  <oc:filter-rules>
    <oc:systemtag>{tag_id}</oc:systemtag>
  </oc:filter-rules>
</oc:filter-files>"""

        response = await self._make_request(
            "REPORT",
            f"{self._get_webdav_base_path()}/",
            headers={"Content-Type": _XML_CONTENT_TYPE},
            content=report_body,
        )
        # Redundant after _make_request (which raises on non-2xx) but
        # makes the contract explicit at the call site — see the same
        # rationale in get_tag_by_name.
        response.raise_for_status()

        # Parse XML response
        root = ET.fromstring(response.content)
        ns = {
            "d": "DAV:",
            "oc": "http://owncloud.org/ns",  # NOSONAR(S5332) XML namespace URI, never fetched
        }

        files = []
        for response_elem in root.findall("d:response", ns):
            # Extract href (file path)
            href_elem = response_elem.find("d:href", ns)
            if href_elem is None or not href_elem.text:
                continue

            propstat = response_elem.find("d:propstat", ns)
            if propstat is None:
                continue

            prop = propstat.find("d:prop", ns)
            if prop is None:
                continue

            # Extract all properties
            fileid_elem = prop.find("oc:fileid", ns)
            displayname_elem = prop.find("d:displayname", ns)
            contentlength_elem = prop.find("d:getcontentlength", ns)
            contenttype_elem = prop.find("d:getcontenttype", ns)
            lastmodified_elem = prop.find("d:getlastmodified", ns)
            etag_elem = prop.find("d:getetag", ns)
            resourcetype_elem = prop.find("d:resourcetype", ns)

            if fileid_elem is None or not fileid_elem.text:
                continue

            # A resourcetype with a <d:collection/> child indicates a folder.
            is_directory = (
                resourcetype_elem is not None
                and resourcetype_elem.find("d:collection", ns) is not None
            )

            # Decode href path and extract the user-relative file path.
            # str.replace() would strip every occurrence of the prefix,
            # so an adversarially-named directory could collide; strip
            # only the leading occurrence via startswith + slice.
            href_path = unquote(href_elem.text)
            webdav_prefix = f"/remote.php/dav/files/{self._principal_or_username()}/"
            if href_path.startswith(webdav_prefix):
                file_path = "/" + href_path[len(webdav_prefix) :]
            else:
                file_path = href_path

            # Parse last modified timestamp
            last_modified_timestamp = None
            if lastmodified_elem is not None and lastmodified_elem.text:
                try:
                    dt = parsedate_to_datetime(lastmodified_elem.text)
                    last_modified_timestamp = int(dt.timestamp())
                except (TypeError, ValueError):
                    logger.debug(
                        "Unparseable getlastmodified %r", lastmodified_elem.text
                    )

            file_info = {
                "id": int(fileid_elem.text),
                "path": file_path,
                "name": displayname_elem.text
                if displayname_elem is not None
                else file_path.split("/")[-1],
                "size": int(contentlength_elem.text)
                if contentlength_elem is not None and contentlength_elem.text
                else 0,
                "content_type": contenttype_elem.text
                if contenttype_elem is not None
                else "",
                "last_modified": lastmodified_elem.text
                if lastmodified_elem is not None
                else None,
                "last_modified_timestamp": last_modified_timestamp,
                "etag": etag_elem.text if etag_elem is not None else None,
                "is_directory": is_directory,
            }
            files.append(file_info)

        logger.debug("Found %d files with tag ID %s", len(files), tag_id)
        return files

    async def get_file_info(self, path: str) -> dict[str, Any] | None:
        """Get file info including file ID via WebDAV PROPFIND.

        .. note::
            **Behavior change (ADR-019):** previously this method returned
            ``None`` for HTTP 404. It now raises ``HTTPStatusError`` for any
            non-2xx status, including 404. ``None`` is reserved for the
            ambiguous *malformed PROPFIND* case (server returned 2xx with a
            response body missing required XML elements). External callers
            updating from the old contract must catch ``HTTPStatusError``
            and inspect ``e.response.status_code`` to handle 404 explicitly.

        Args:
            path: Path to the file (relative to user's files directory)

        Returns:
            File info dictionary with id, name, size, content_type, etc.
            Returns ``None`` ONLY when the server returned a malformed
            PROPFIND response (missing ``<d:response>`` /
            ``<d:propstat>`` / ``<d:prop>`` elements) — an ambiguous
            state where we cannot tell whether the file exists.

        Raises:
            HTTPStatusError: For any non-2xx HTTP status, including 404
                ("not found"). Callers that want to treat 404 as
                "absent" should catch ``HTTPStatusError`` and check
                ``e.response.status_code``. This matches the convention
                of the rest of this client and lets verify-on-read
                distinguish a definitive absence (HTTP 404) from a
                brittle response (None).
        """
        await self._ensure_principal_id()
        webdav_path = self._webdav_path(path)

        propfind_body = """<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:prop>
    <oc:fileid/>
    <d:displayname/>
    <d:getcontentlength/>
    <d:getcontenttype/>
    <d:getlastmodified/>
    <d:getetag/>
    <d:resourcetype/>
  </d:prop>
</d:propfind>"""

        response = await self._client.request(
            "PROPFIND",
            webdav_path,
            headers={"Depth": "0"},
            content=propfind_body,
        )
        response.raise_for_status()

        # Parse XML response
        root = ET.fromstring(response.content)
        ns = {
            "d": "DAV:",
            "oc": "http://owncloud.org/ns",  # NOSONAR(S5332) XML namespace URI, never fetched
        }

        response_elem = root.find("d:response", ns)
        if response_elem is None:
            return None

        propstat = response_elem.find("d:propstat", ns)
        if propstat is None:
            return None

        prop = propstat.find("d:prop", ns)
        if prop is None:
            return None

        # Extract properties
        fileid_elem = prop.find("oc:fileid", ns)
        displayname_elem = prop.find("d:displayname", ns)
        contentlength_elem = prop.find("d:getcontentlength", ns)
        contenttype_elem = prop.find("d:getcontenttype", ns)
        lastmodified_elem = prop.find("d:getlastmodified", ns)
        etag_elem = prop.find("d:getetag", ns)
        resourcetype_elem = prop.find("d:resourcetype", ns)

        is_directory = (
            resourcetype_elem is not None
            and resourcetype_elem.find("d:collection", ns) is not None
        )

        file_info = {
            "id": int(fileid_elem.text)
            if fileid_elem is not None and fileid_elem.text is not None
            else None,
            "path": path,
            "name": displayname_elem.text
            if displayname_elem is not None
            else path.split("/")[-1],
            "size": int(contentlength_elem.text)
            if contentlength_elem is not None and contentlength_elem.text
            else 0,
            "content_type": contenttype_elem.text
            if contenttype_elem is not None
            else "",
            "last_modified": lastmodified_elem.text
            if lastmodified_elem is not None
            else None,
            "etag": normalize_etag(etag_elem.text)
            if etag_elem is not None and etag_elem.text
            else None,
            "is_directory": is_directory,
        }

        logger.debug("Got file info for '%s': id=%s", path, file_info["id"])
        return file_info

    async def create_tag(
        self,
        name: str,
        user_visible: bool = True,
        user_assignable: bool = True,
    ) -> dict[str, Any]:
        """Create a system tag via WebDAV.

        Args:
            name: Name of the tag to create
            user_visible: Whether the tag is visible to users
            user_assignable: Whether users can assign this tag

        Returns:
            Tag dictionary with id, name, userVisible, userAssignable

        Raises:
            HTTPStatusError: If tag creation fails (409 if already exists)
        """
        # Use WebDAV POST with JSON body to create tag
        response = await self._client.post(
            "/remote.php/dav/systemtags/",
            headers={"Content-Type": "application/json"},
            json={
                "name": name,
                "userVisible": user_visible,
                "userAssignable": user_assignable,
            },
        )
        response.raise_for_status()

        # Extract tag ID from Content-Location header (e.g., /remote.php/dav/systemtags/42)
        content_location = response.headers.get("Content-Location", "")
        tag_id = None
        if content_location:
            # Extract the numeric ID from the path
            try:
                tag_id = int(content_location.rstrip("/").split("/")[-1])
            except (ValueError, IndexError):
                logger.debug("No tag id in Content-Location %r", content_location)

        tag_info = {
            "id": tag_id,
            "name": name,
            "userVisible": user_visible,
            "userAssignable": user_assignable,
        }

        logger.info("Created tag '%s' with ID %s", name, tag_info["id"])
        return tag_info

    async def get_or_create_tag(
        self,
        name: str,
        user_visible: bool = True,
        user_assignable: bool = True,
    ) -> dict[str, Any]:
        """Get a tag by name, creating it if it doesn't exist.

        Args:
            name: Name of the tag
            user_visible: Whether the tag is visible to users (for creation)
            user_assignable: Whether users can assign this tag (for creation)

        Returns:
            Tag dictionary with id, name, userVisible, userAssignable
        """
        # First try to get existing tag
        existing_tag = await self.get_tag_by_name(name)
        if existing_tag:
            logger.debug("Tag '%s' already exists with ID %s", name, existing_tag["id"])
            return existing_tag

        # Create new tag
        try:
            return await self.create_tag(name, user_visible, user_assignable)
        except HTTPStatusError as e:
            if e.response.status_code == 409:
                # Tag was created between our check and creation, fetch it
                existing_tag = await self.get_tag_by_name(name)
                if existing_tag:
                    return existing_tag
            raise

    async def assign_tag_to_file(self, file_id: int, tag_id: int) -> bool:
        """Assign a system tag to a file.

        Args:
            file_id: Numeric file ID
            tag_id: Numeric tag ID

        Returns:
            True if tag was assigned successfully (or already assigned)

        Raises:
            HTTPStatusError: If tag assignment fails
        """
        response = await self._client.request(
            "PUT",
            f"/remote.php/dav/systemtags-relations/files/{file_id}/{tag_id}",
            headers={"Content-Length": "0"},
            content=b"",
        )

        # 201 = Created (new assignment), 409 = Conflict (already assigned)
        if response.status_code in (201, 409):
            logger.info("Tagged file %s with tag %s", file_id, tag_id)
            return True

        response.raise_for_status()
        return True

    async def remove_tag_from_file(self, file_id: int, tag_id: int) -> bool:
        """Remove a system tag from a file.

        Args:
            file_id: Numeric file ID
            tag_id: Numeric tag ID

        Returns:
            True if tag was removed successfully (or wasn't assigned)

        Raises:
            HTTPStatusError: If tag removal fails
        """
        response = await self._client.request(
            "DELETE",
            f"/remote.php/dav/systemtags-relations/files/{file_id}/{tag_id}",
        )

        # 204 = No Content (removed), 404 = Not Found (wasn't assigned)
        if response.status_code in (204, 404):
            logger.info("Removed tag %s from file %s", tag_id, file_id)
            return True

        response.raise_for_status()
        return True

    # -- Trash bin and file versions ----------------------------------------
    #
    # Nextcloud serves both from dedicated DAV endpoints rather than the files
    # endpoint:
    #   /remote.php/dav/trashbin/<principal>/trash
    #   /remote.php/dav/versions/<principal>/versions/<fileid>
    # Restoring is a MOVE into a "restore" collection in both cases -- that is
    # the interface Nextcloud provides, not a workaround.

    _TRASH_PROPS = (
        ("trashbin_filename", "{http://nextcloud.org/ns}trashbin-filename"),
        ("original_location", "{http://nextcloud.org/ns}trashbin-original-location"),
        ("deleted_at", "{http://nextcloud.org/ns}trashbin-deletion-time"),
        ("size", "{DAV:}getcontentlength"),
    )

    _VERSION_PROPS = (
        ("size", "{DAV:}getcontentlength"),
        ("modified", "{DAV:}getlastmodified"),
        ("content_type", "{DAV:}getcontenttype"),
        # A version's ETag is its revision id, not the live file's ETag.
        ("revision_etag", "{DAV:}getetag"),
        ("label", "{http://nextcloud.org/ns}version-label"),
        ("author", "{http://nextcloud.org/ns}version-author"),
    )

    def _trashbin_base(self) -> str:
        return f"/remote.php/dav/trashbin/{self._principal_or_username()}"

    def _versions_base(self) -> str:
        return f"/remote.php/dav/versions/{self._principal_or_username()}"

    @staticmethod
    def _propfind_body(props: tuple[tuple[str, str], ...]) -> str:
        lines = []
        for _, qualified in props:
            namespace, _, local = qualified.partition("}")
            namespace = namespace.lstrip("{")
            prefix = "d" if namespace == "DAV:" else "nc"
            lines.append(f"<{prefix}:{local} />")
        inner = "".join(lines)
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<d:propfind xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns">'
            f"<d:prop>{inner}</d:prop>"
            "</d:propfind>"
        )

    @staticmethod
    def _read_props(
        response_elem: "ET.Element",
        props: tuple[tuple[str, str], ...],
        *,
        strip: bool = True,
    ) -> Dict[str, Any]:
        """Read the requested properties out of a multistatus response.

        Only the ``200 OK`` propstat block is consulted. A response carries one
        block per status, and the 404 one lists the properties the server does
        *not* have -- folding those in would fabricate values for them.
        """
        # _dav_props_ok keys by local name; the tables here carry the fully
        # qualified name, so strip the namespace before the lookup.
        available = _dav_props_ok(response_elem, strip=strip)
        return {
            key: available.get(qualified.rpartition("}")[2]) for key, qualified in props
        }

    async def list_trash(self) -> List[Dict[str, Any]]:
        """List the files currently in the trash bin."""
        await self._ensure_principal_id()
        response = await self._make_request(
            "PROPFIND",
            f"{self._trashbin_base()}/trash",
            content=self._propfind_body(self._TRASH_PROPS),
            headers={
                "Depth": "1",
                "Content-Type": "application/xml",
            },
        )

        root = ET.fromstring(response.content)
        items: List[Dict[str, Any]] = []
        for response_elem in root.findall(".//{DAV:}response"):
            href_elem = response_elem.find("{DAV:}href")
            if href_elem is None or not href_elem.text:
                continue
            href = href_elem.text
            if _HREF_NOT_SABRE.search(href):
                logger.warning("Trash listing: skipped an entry with a broken href")
                continue
            try:
                entry_id = unquote(href.rstrip("/").split("/")[-1], errors="strict")
            except UnicodeDecodeError:
                # Nextcloud names are UTF-8; an id that is not cannot be
                # restored by name, so it is not offered as one.
                logger.warning("Trash listing: skipped an entry id that is not UTF-8")
                continue
            # The 'trash' collection itself is not an entry.
            if not entry_id or entry_id == "trash":
                continue
            # Names and locations exactly as sent: " notes.txt" is not
            # "notes.txt", and the user is told to look for the exact one.
            entry = self._read_props(response_elem, self._TRASH_PROPS, strip=False)
            entry["id"] = entry_id
            entry["href"] = href
            items.append(entry)
        return items

    _TRASH_CHECK_PROPS = (
        ("owner_id", "{http://owncloud.org/ns}owner-id"),
        ("mount_type", "{http://nextcloud.org/ns}mount-type"),
        ("permissions", "{http://owncloud.org/ns}permissions"),
        ("is_mount_root", "{http://nextcloud.org/ns}is-mount-root"),
        ("fileid", "{http://owncloud.org/ns}fileid"),
        ("etag", "{DAV:}getetag"),
    )
    _RESOURCETYPE = "{DAV:}resourcetype"
    _MOUNT_BODY = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns" '
        'xmlns:nc="http://nextcloud.org/ns"><d:prop>'
        "<oc:owner-id /><nc:mount-type /><oc:permissions />"
        "<nc:is-mount-root /><oc:fileid /><d:getetag /><d:resourcetype />"
        "</d:prop></d:propfind>"
    )

    async def _mount_props(self, path: str) -> Dict[str, Any] | None:
        """What the guards need to know about ``path``; None on 404.

        Owner, mount type, permissions, mount-root flag, file id, ETag and
        whether it is a folder. Raises :class:`DavDescriptionError` unless the
        answer is exactly one response, about exactly the requested path, with
        every property in a single ``200`` block (see :meth:`_parse_mount_props`).
        """
        found, _ = await self._mount_look(path)
        return found

    async def _mount_look(self, path: str) -> tuple[Dict[str, Any] | None, Response]:
        """:meth:`_mount_props` plus the answer it was read from (for its Date)."""
        try:
            response = await self._make_request(
                "PROPFIND",
                self._webdav_path(path),
                content=self._MOUNT_BODY,
                headers={"Depth": "0", "Content-Type": "application/xml"},
            )
        except HTTPStatusError as e:
            if e.response.status_code == 404:
                return None, e.response
            raise
        return self._parse_mount_props(response), response

    @classmethod
    def _parse_mount_props(cls, response: Response) -> Dict[str, Any]:
        """Read the guard properties, refusing anything but a clear answer.

        A property the server leaves out, or lists in a 404 block, must not
        read as an empty value: an empty ``mount-type`` means the account's own
        files, and two empty owners would compare equal. So every property must
        be present in the one ``200`` block. Present but empty is kept apart
        from absent: Nextcloud 34 sends ``<nc:mount-type></nc:mount-type>`` for
        a file in the account's own files. Values are taken exactly as sent.

        The structure is read strictly too (:func:`_strict_dav_answer`): one
        scalar href on this server, one scalar status and one prop per block,
        no property in two blocks, no unexpected parts, and a 207 status. The
        resource type must be empty (a file) or exactly a collection (a folder).
        """
        root, requested = _strict_multistatus(response)
        answers = root.findall("{DAV:}response")
        if len(answers) != 1:
            raise DavDescriptionError(
                f"the server sent {len(answers)} answers for one path"
            )
        href, values, _ = _strict_dav_answer(answers[0])
        if href != requested:
            raise DavDescriptionError("the server answered about another path")
        # Every one of these properties exists on every file and folder, so
        # Nextcloud 34 answers with exactly one block, a 200.
        if (
            len(answers[0].findall("{DAV:}propstat")) != 1
            or len(values) != len(cls._TRASH_CHECK_PROPS) + 1
        ):
            raise DavDescriptionError(
                "the server did not send exactly one block of readable properties"
            )
        info = {
            key: _dav_text(values.get(qualified))
            for key, qualified in cls._TRASH_CHECK_PROPS
        }
        missing = [
            qualified.rpartition("}")[2]
            for key, qualified in cls._TRASH_CHECK_PROPS
            if info[key] is None
        ]
        if missing:
            raise DavDescriptionError("the server did not send " + ", ".join(missing))
        kind = values.get(cls._RESOURCETYPE)
        if kind is None:
            raise DavDescriptionError("the server did not send resourcetype")
        # Only values of the form Nextcloud 34 writes (see _NC_*). Nothing is
        # trimmed: a value with anything around it is refused, not cleaned.
        owner = info["owner_id"] or ""
        if (
            not _NC_USER_ID.fullmatch(owner)
            or owner in (".", "..")
            or len(owner.encode("utf-8")) > _NC_USER_ID_BYTES
        ):
            raise DavDescriptionError("the server sent an owner that is no user id")
        if not _NC_FILEID.fullmatch(info["fileid"] or ""):
            raise DavDescriptionError("the server sent a file id that is no number")
        if not _NC_ETAG.fullmatch(info["etag"] or ""):
            raise DavDescriptionError(
                "the server sent an ETag that is not one plain quoted value"
            )
        if info["is_mount_root"] not in ("true", "false"):
            raise DavDescriptionError("the server sent an unclear mount-root flag")
        # The resource type is empty (a file) or one empty collection (a
        # folder), with no text anywhere: <d:resourcetype/> or
        # <d:resourcetype><d:collection/></d:resourcetype>.
        children = list(kind)
        if (
            kind.text
            or any(
                str(child.tag) != "{DAV:}collection"
                or len(child)
                or child.text
                or child.tail
                or child.attrib
                for child in children
            )
            or len(children) > 1
            or kind.attrib
        ):
            raise DavDescriptionError("the server sent an unclear resource type")
        folder = len(children) == 1
        permissions = _NC_PERMISSIONS.fullmatch(info["permissions"] or "")
        if (
            not info["permissions"]
            or permissions is None
            or permissions.group(1) == ("W" if folder else "CK")
        ):
            raise DavDescriptionError(
                "the server sent permissions Nextcloud does not write"
            )
        return {
            "owner": info["owner_id"],
            "mount_type": info["mount_type"],
            "permissions": info["permissions"],
            "mount_root": info["is_mount_root"] == "true",
            "fileid": info["fileid"],
            "etag": info["etag"],
            "folder": folder,
        }

    # What must not change between the first look and the action. For what is
    # moved or deleted that includes the ETag, also of a folder: a folder's
    # ETag changes whenever anything inside it changes, so a file added to it
    # while it is being checked stops the action instead of going with it.
    # The destination folder of a move is held to everything but its ETag:
    # other files in it may come and go.
    _IDENTITY = (
        "fileid",
        "etag",
        "owner",
        "mount_type",
        "permissions",
        "mount_root",
        "folder",
    )

    @classmethod
    def _identity(cls, found: Dict[str, Any], *, contents: bool = True) -> tuple:
        return tuple(found[key] for key in cls._IDENTITY if contents or key != "etag")

    async def _send_guarded(
        self, method: str, path: str, headers: Dict[str, str]
    ) -> Response:
        """Send a guarded MOVE or DELETE exactly once (``send_once``).

        No automatic resend after a timeout, 5xx, 423 or 429: the first send
        may have landed, and a second one could act on a file that took its
        place. The caller reports whatever comes back.
        """
        return await self._make_request(
            method, self._webdav_path(path), headers=headers, send_once=True
        )

    async def _one_transfer(
        self,
        destination_path: str,
        send: Callable[[Callable[[], None]], Awaitable[Dict[str, Any]]],
    ) -> Dict[str, Any]:
        """Run a guarded COPY or MOVE to ``destination_path`` through ``send``.

        Nextcloud checks that the destination is free before it takes its
        lock, so two writes of one new name in the same moment could both
        pass, and the second replace the first. So this process's guarded
        copies and moves take turns (a call waits at most
        ``_TRASH_LOCK_WAIT`` seconds for the one before it). One without a
        clear answer (``unclear`` in its result) may still be carried out
        later: its destination is noted per user, and another guarded copy or
        move to it, or to a path inside or above it, is refused until a look
        shows something there (then the usual refusal applies). So is one
        that ends in an error or a cancellation after its request was started
        (``send`` calls the function it is given right before the request goes
        out). A refusal, a clear 3xx or 4xx answer, the looks before the
        request, or a request that certainly never reached the server leave no
        note, since nothing would clear it. Raises :class:`MoveRefusedError` for both. Another client
        writing the same new name in the same moment is not covered, and
        neither is a folder that a lost copy is still filling: it is there
        once it shows, and its note is dropped.
        """
        state = _trash_state()
        try:
            with anyio.fail_after(_TRASH_LOCK_WAIT):
                await state.transfer_lock.acquire()
        except TimeoutError as e:
            raise MoveRefusedError(
                "another copy or move of this connector is still running. Try "
                "again in a moment."
            ) from e
        try:
            target = unicodedata.normalize("NFC", _clean_dav_path(destination_path))
            mine = state.destinations.get(self.username, set())
            for earlier in sorted(mine):
                if not (
                    earlier == target
                    or earlier.startswith(target + "/")
                    or target.startswith(earlier + "/")
                ):
                    continue
                try:
                    arrived = await self._mount_props(earlier) is not None
                except (DavDescriptionError, HTTPError):
                    arrived = False
                if arrived:
                    mine.discard(earlier)
                    continue
                raise MoveRefusedError(
                    f"an earlier copy or move to {earlier!r} by this connector got "
                    "no clear answer and may still be carried out, so nothing goes "
                    "to that name, or inside or above it, until it is there. "
                    "Choose another name."
                )
            started = False

            def going_out() -> None:
                nonlocal started
                started = True

            def note() -> None:
                state.destinations.setdefault(self.username, set()).add(target)

            try:
                result = await send(going_out)
            except (MoveRefusedError, HTTPStatusError, *_NOT_SENT):
                # A refusal, a clear answer (a 3xx or 4xx: not carried out),
                # or a request that never reached the server.
                raise
            except BaseException:
                if started:
                    note()
                raise
            if result.get("unclear"):
                note()
            return result
        finally:
            state.transfer_lock.release()

    async def guarded_copy(
        self, source_path: str, destination_path: str
    ) -> Dict[str, Any]:
        """Copy without replacing anything, sent once, one at a time.

        The COPY carries ``Overwrite: F`` and is sent once
        (``send_once``), taking turns with the other guarded copies and moves
        (:meth:`_one_transfer`). Only a 201 says a new copy was made: any other
        2xx (a 204 means something was replaced, a 207 that part of a folder
        was copied), a 5xx or no answer is returned as ``unclear``.
        """

        async def send(going_out: Callable[[], None]) -> Dict[str, Any]:
            result = await self._transfer_resource(
                "COPY",
                source_path,
                destination_path,
                send_once=True,
                on_send=going_out,
            )
            status = result.get("status_code")
            if result.get("unclear") or status is None or not 200 <= status < 300:
                return result
            if status != 201:
                logger.warning("Guarded COPY: Nextcloud answered %s", status)
                return {
                    "status_code": status,
                    "unclear": True,
                    "message": f"Nextcloud answered the COPY with {status}",
                }
            return result

        return await self._one_transfer(destination_path, send)

    async def guarded_move(
        self, source_path: str, destination_path: str
    ) -> Dict[str, Any]:
        """:meth:`_guarded_move_now`, taking turns (:meth:`_one_transfer`)."""
        return await self._one_transfer(
            destination_path,
            lambda going_out: self._guarded_move_now(
                source_path, destination_path, going_out
            ),
        )

    async def _guarded_move_now(
        self,
        source_path: str,
        destination_path: str,
        going_out: Callable[[], None] = lambda: None,
    ) -> Dict[str, Any]:
        """Move only where nobody loses the file and nothing is replaced.

        Refuses with :class:`MoveRefusedError`, before anything changes, when:

        * either path is empty, or the source does not exist or cannot be read;
        * the source is the root of a share or a collective;
        * the source or the destination folder is in a collective;
        * either side is on external, federated or group-folder storage;
        * something already exists at the destination (also checked by the
          server: the MOVE carries ``Overwrite: F``);
        * the source is inside a folder someone shared, and the destination is
          in this account's own files, or in a folder another person shared;
        * the server's description of the source, the destination or its folder
          is unclear (:class:`DavDescriptionError`), either owner of a move
          between shares is empty, a side described as this account's own
          files names another owner, or a side described as shared names this
          account (or nobody) as owner;
        * the destination folder is a file;
        * the source changed between the first look and a second one right
          before the MOVE (file id, ETag, mount, owner, permissions; a
          folder's ETag changes when anything inside it changes), or the
          destination folder did (the same without its ETag);
        * Nextcloud refuses the conditional MOVE with 412: a file is sent with
          ``If-Match`` on the ETag of the first look, so a file replaced since
          (also by another one at the same path) is not moved.

        Folders cannot carry the condition (Sabre compares ETags on files only;
        Nextcloud 34 answers 412 to any If-Match on a folder), so for a folder
        the gap between the second look and the MOVE stays open. So does a
        file overwritten within the same second as its previous write:
        Nextcloud may keep its ETag then.

        The MOVE is sent once. Anything but 201, an error or no answer is
        reported as unclear (``unclear``: True), never as success or as
        "nothing moved": a 204 would mean the destination existed despite
        ``Overwrite: F``, a 207 that part of a folder moved.

        Allowed: renaming in place, moving within one share or between folders
        shared by the same owner, own files into a share, own to own, for files
        and folders alike.
        """
        await self._ensure_principal_id()
        source = _clean_dav_path(source_path)
        destination = _clean_dav_path(destination_path)
        if not source or not destination:
            raise MoveRefusedError("an empty path names the whole home folder.")
        parent = destination.rpartition("/")[0]

        me = self._principal_or_username()

        async def lookup(path: str, what: str) -> Dict[str, Any] | None:
            try:
                return await self._mount_props(path)
            except DavDescriptionError as e:
                raise MoveRefusedError(
                    f"the server did not clearly describe the {what} {path!r} ({e})."
                ) from e
            except (HTTPError, ValueError) as e:
                raise MoveRefusedError(f"the {what} {path!r} cannot be read.") from e

        async def props(path: str, what: str) -> Dict[str, Any]:
            found = await lookup(path, what)
            if found is None:
                raise MoveRefusedError(f"the {what} {path!r} does not exist.")
            return found

        def owner_check(found: Dict[str, Any], path: str, what: str) -> None:
            # An empty mount type means "this account's own files" only when
            # the owner says so too, and "shared" only with another owner;
            # anything else is a description to distrust.
            if found["mount_type"] == "" and found["owner"] != me:
                raise MoveRefusedError(
                    f"the {what} {path!r} is described as this account's own "
                    f"files but belongs to {found['owner'] or 'nobody named'}."
                )
            if found["mount_type"] == "shared" and found["owner"] in ("", me):
                raise MoveRefusedError(
                    f"the {what} {path!r} is described as shared but its owner "
                    f"is {'this account' if found['owner'] else 'not named'}."
                )

        def plain(found: Dict[str, Any]) -> bool:
            return (
                found["mount_type"] in ("", "shared")
                and "M" not in found["permissions"]
            )

        def changed(path: str, what: str) -> MoveRefusedError:
            return MoveRefusedError(
                f"the {what} {path!r} changed while it was being checked. Look "
                "at it again."
            )

        src = await props(source, "source")
        if src["mount_root"]:
            raise MoveRefusedError(
                f"{source!r} is the root of a share or a collective, not a file in it."
            )
        if src["mount_type"] == "collective":
            raise MoveRefusedError(
                f"{source!r} is in a collective: moving it out takes the page away "
                "from the other members. Use the Collectives tools."
            )
        if not plain(src):
            raise MoveRefusedError(
                f"{source!r} is on external, federated or group-folder storage."
            )
        owner_check(src, source, "source")
        existing = await lookup(destination, "destination")
        if existing is not None:
            raise MoveRefusedError(
                f"something already exists at {destination!r}. Choose a free "
                "destination."
            )
        dst = await props(parent, "destination folder")
        if not dst["folder"]:
            raise MoveRefusedError(f"the destination folder {parent!r} is a file.")
        if dst["mount_type"] == "collective":
            raise MoveRefusedError(
                f"{destination!r} would be in a collective. Use the Collectives tools."
            )
        if not plain(dst):
            raise MoveRefusedError(
                f"{destination!r} would be on external, federated or group-folder "
                "storage."
            )
        owner_check(dst, parent, "destination folder")
        if src["mount_type"] == "shared":
            owner = src["owner"]
            if not owner or not dst["owner"]:
                raise MoveRefusedError(
                    f"the owner of {source!r} or of the destination folder is unknown."
                )
            if dst["mount_type"] != "shared":
                raise MoveRefusedError(
                    f"{source!r} belongs to {owner} and {destination!r} is in this "
                    f"account's own files: {owner} and everyone in the share would "
                    "lose it, with nothing in a trash bin."
                )
            if dst["owner"] != owner:
                raise MoveRefusedError(
                    f"{source!r} belongs to {owner} and the destination folder to "
                    f"{dst['owner']}: {owner} would lose it, with nothing in a "
                    "trash bin."
                )

        # Look again right before the MOVE, the source last.
        again = await lookup(parent, "destination folder")
        if again is None or self._identity(again, contents=False) != self._identity(
            dst, contents=False
        ):
            raise changed(parent, "destination folder")
        if await lookup(destination, "destination") is not None:
            raise MoveRefusedError(
                f"something already exists at {destination!r}. Choose a free "
                "destination."
            )
        again = await lookup(source, "source")
        if again is None or self._identity(again) != self._identity(src):
            raise changed(source, "source")

        headers = {
            "Destination": self._dav_header_uri(self._webdav_path(destination)),
            "Overwrite": "F",
        }
        if not src["folder"]:
            headers["If-Match"] = src["etag"]
        paths = {"source_path": source, "destination_path": destination}
        try:
            going_out()
            response = await self._send_guarded("MOVE", source, headers)
        except _NOT_SENT as e:
            raise MoveRefusedError(
                f"Nextcloud could not be reached ({type(e).__name__}), so the "
                "move was not sent."
            ) from e
        except HTTPStatusError as e:
            if e.response.status_code == 412:
                # Sabre checks both conditions before it moves anything.
                await self._refuse_precondition_failed(source, destination)
            return {
                **paths,
                **self._unclear_move(source, destination, e.response.status_code),
            }
        except Exception:  # noqa: BLE001 -- the MOVE may have been applied
            return {**paths, **self._unclear_move(source, destination, None)}
        if response.status_code != 201:
            return {
                **paths,
                **self._unclear_move(source, destination, response.status_code),
            }
        return {"status_code": 201, **paths}

    async def _refuse_precondition_failed(self, source: str, destination: str) -> None:
        """Explain a 412 to the guarded MOVE; nothing was moved. Always raises."""
        try:
            occupied: bool | None = await self._mount_props(destination) is not None
        except Exception:  # noqa: BLE001 -- only the explanation is at stake
            occupied = None
        if occupied:
            raise MoveRefusedError(
                f"something already exists at {destination!r}. Choose a free "
                "destination."
            )
        if occupied is False:
            raise MoveRefusedError(
                f"the source {source!r} changed after it was checked. Look at it again."
            )
        raise MoveRefusedError(
            f"Nextcloud refused the move of {source!r}: either something now "
            f"exists at {destination!r} or the source changed after it was "
            "checked."
        )

    @staticmethod
    def _unclear_move(
        source: str, destination: str, status: int | None
    ) -> Dict[str, Any]:
        """The result of a MOVE that was sent but not clearly answered.

        A 204 means the destination existed despite ``Overwrite: F``; a 207
        that part of a folder may have moved; an error or no answer after
        sending leaves open whether anything moved. None of it may read as a
        success, nor as "nothing was moved". The log line names no path.
        """
        answer = f"answered {status}" if status is not None else "did not answer"
        logger.warning("Guarded MOVE: Nextcloud %s; unclear what was moved", answer)
        return {
            "status_code": status,
            "unclear": True,
            "message": (
                f"Nextcloud {answer} to the move, so it is unclear what was "
                f"moved. Check both {source!r} and {destination!r}, and tell "
                "the user."
            ),
        }

    async def _trashbin_available(self) -> bool:
        """Whether this user has a files trash bin (the app is on for them)."""
        try:
            await self._make_request(
                "PROPFIND",
                f"{self._trashbin_base()}/trash",
                headers={"Depth": "0"},
            )
        except HTTPStatusError as e:
            if e.response.status_code in (403, 404, 405, 501):
                return False
            raise
        return True

    _TRASH_LOCATION = "{http://nextcloud.org/ns}trashbin-original-location"
    _TRASH_FILENAME = "{http://nextcloud.org/ns}trashbin-filename"
    _TRASH_TIME = "{http://nextcloud.org/ns}trashbin-deletion-time"
    _TRASH_SIZE = "{DAV:}getcontentlength"

    async def _trash_snapshot(self) -> "_TrashListing":
        """Every entry in this account's trash bin, and the server's second.

        The delete is confirmed by comparing two of these, so the listing is
        read strictly, as Nextcloud 34 sends it: a clear 207 multistatus
        (:func:`_strict_dav_answer`) describing the trash bin itself exactly
        once, with the four requested properties in one 404 block, and each
        entry once, directly inside it. An entry has its file name, original
        location and deletion time in one 200 block, and its size there too
        (a file) or alone in an empty 404 block (a folder). Each entry must
        agree with itself: its id is the name Nextcloud gives it
        (:func:`_nc_trash_filename` of the file name and deletion time), and
        its location ends in that file name. Raises
        :class:`DavDescriptionError` otherwise.
        """
        response = await self._make_request(
            "PROPFIND",
            f"{self._trashbin_base()}/trash",
            content=self._propfind_body(self._TRASH_PROPS),
            headers={"Depth": "1", "Content-Type": "application/xml"},
        )
        root, requested = _strict_multistatus(response)
        second = _server_second(response)
        everything = {qualified for _, qualified in self._TRASH_PROPS}
        selves = 0
        entries: Dict[str, _TrashRow] = {}
        for answer in root.findall("{DAV:}response"):
            path, values, listed = _strict_dav_answer(answer)
            if listed != everything:
                raise DavDescriptionError(
                    "the trash listing does not answer exactly the properties asked for"
                )
            if path == requested:
                if values:
                    raise DavDescriptionError(
                        "the trash listing describes the trash bin itself as an entry"
                    )
                selves += 1
                continue
            folder, _, entry_id = path.rpartition("/")
            if folder != requested or not _NC_TRASH_ID.fullmatch(entry_id):
                raise DavDescriptionError(
                    "the trash listing names something that is no entry of the "
                    "trash bin"
                )
            if entry_id in entries:
                raise _DuplicateTrashIdError("the trash listing names an entry twice")
            entries[entry_id] = self._trash_row(entry_id, values)
        if selves != 1:
            raise DavDescriptionError(
                "the trash listing does not describe the trash bin itself exactly once"
            )
        return _TrashListing(entries, second)

    @classmethod
    def _trash_row(cls, entry_id: str, values: dict[str, ET.Element]) -> "_TrashRow":
        """One entry of the trash listing, refused unless it agrees with itself."""
        if not {cls._TRASH_FILENAME, cls._TRASH_LOCATION, cls._TRASH_TIME} <= set(
            values
        ):
            raise DavDescriptionError(
                "the trash listing leaves out an entry's name, original location "
                "or deletion time"
            )
        filename = _dav_text(values[cls._TRASH_FILENAME])
        location = _dav_text(values[cls._TRASH_LOCATION])
        deleted = _dav_text(values[cls._TRASH_TIME]) or ""
        size = values.get(cls._TRASH_SIZE)
        # A file name cannot be empty or hold a "/": the id is the file name
        # plus ".d<time>" and names exactly one entry of the bin.
        if (
            filename is None
            or location is None
            or not _NC_TRASH_TIME.fullmatch(deleted)
            or (size is not None and not _NC_SIZE.fullmatch(_dav_text(size) or ""))
        ):
            raise DavDescriptionError(
                "the trash listing sends a value that is not plain or not of the "
                "form Nextcloud writes"
            )
        # Collectives sends an empty location for a page whose row it cannot
        # find: its name was shortened past 250 bytes, or the row is gone
        # (PageTrashBackend::getTrashForFolders, measured on 34.0.4). Any
        # member of a shared collective can leave one in every member's bin.
        # Kept as "location not known": its id must still be Nextcloud's
        # name for it, and it still counts for same-name seconds and for
        # entries that change, but it never stands for a deleted path. The
        # own-files trash never sends it empty: without its row it falls
        # back to the bare name (LegacyTrashBackend::mapTrashItem).
        if (
            location != "" and location.rsplit("/", 1)[-1] != filename
        ) or _nc_trash_filename(filename, int(deleted)) != entry_id:
            raise DavDescriptionError(
                "the trash listing has an entry that does not agree with itself"
            )
        return _TrashRow(
            filename,
            location or None,
            int(deleted),
            folder=size is None,
            size=None if size is None else _dav_text(size),
        )

    async def _collective_root(self, path: str) -> str:
        """The folder of the collective that ``path`` (a cleaned path) is in.

        Nextcloud records a page's trash location relative to that folder
        (Nextcloud 34, Collectives 4.7: ``Sub/Page.md`` for
        ``.Collectives/<name>/Sub/Page.md``). Walks up until a folder of mount
        type collective is a mount root; raises :class:`DavDescriptionError`
        if the walk leaves the collective first.
        """
        parts = path.split("/")
        for depth in range(len(parts) - 1, 0, -1):
            folder = "/".join(parts[:depth])
            found = await self._mount_props(folder)
            if found is None or found["mount_type"] != "collective":
                break
            if found["mount_root"]:
                return folder
        raise DavDescriptionError("the collective around it could not be found")

    async def move_to_trash(
        self, path: str, *, allow_collective: bool = True
    ) -> Dict[str, Any]:
        """Delete ``path`` only where Nextcloud puts it into a trash bin.

        Refuses with :class:`FileTrashUnavailableError`, before anything is
        deleted, when the path is empty, the user has no trash bin, the path is
        the root of a share or a collective (a DELETE there only removes it
        from the user's files), it sits on storage whose trash the client
        cannot check (external, federated, group folders), the user may not
        delete it, it is a Collectives page and ``allow_collective`` is False,
        or an answer is unclear: missing or ambiguous properties, a file in the
        user's own files with another owner, a shared file without a foreign
        owner, a page whose collective cannot be found, or a trash listing that
        cannot be read strictly.

        Right before the DELETE the path is read again; if its file id, ETag,
        mount, owner or permissions changed, it is refused (a folder's ETag
        changes when anything inside it changes).
        The DELETE is sent once, never resent, and for a file carries
        ``If-Match`` on the ETag of the first look, so a file replaced in the
        meantime is not deleted: Nextcloud answers 412, which is refused too
        (nothing deleted). Folders cannot carry the condition, and a file
        overwritten within the same second may keep its ETag, so those gaps
        stay open. A 404 to the DELETE itself is not "nothing there" (only a
        look may say that): it counts as an unclear answer. Only a 204 says
        the DELETE is done and only a 4xx that it was not carried out: after
        any other answer (a 202 too), an error or no answer, it may still
        land, so later deletes of the same trash name are held back
        (:meth:`_settle_pending`).

        Nextcloud names a trash entry by its file name and the server's
        second, and a second delete of the same name in the same second can
        replace the first one's copy in the trash bin. So this client's trash
        deletes run one at a time (a call waits at most
        ``_TRASH_LOCK_WAIT`` seconds for the one before it), and a DELETE is
        only sent in a later server second than this client's previous trash
        delete and than any entry of the same trash name in this account's
        trash bin. Otherwise it waits for the next server second (at most
        ``_TRASH_MAX_WAIT`` seconds) and checks everything again, at most
        ``_TRASH_ATTEMPTS`` times. Other clients deleting at the same moment,
        and entries in an owner's trash bin this account cannot see, are not
        covered beyond that.

        Nextcloud can still delete permanently in cases no client can see in
        advance (an admin-set ``trashbin_size`` smaller than the file, a failed
        trash database write, an encryption error). So the trash is read again
        afterwards. Recovery counts as confirmed only when exactly one new
        entry has this path as its original location (as Nextcloud records it:
        the path in this account's files, or within the collective for a
        page), this file name and a deletion time between the last look and
        the listing, and no entry that was there before changed. Every other
        outcome after the DELETE was sent -- no such entry, several, an
        unreadable or contradictory listing, a DELETE answer other than 204
        (what Nextcloud 34 answers), an error or no answer -- is reported as
        not confirmed, never as "nothing was deleted".

        Returns a dict with ``status_code`` (the answer to the DELETE; None
        when none was sent or none came), ``where`` (``own`` | ``owner`` |
        ``collective``), ``owner``, ``recovery`` (``absent`` | ``confirmed`` |
        ``none`` | ``ambiguous`` | ``unreadable`` | ``unclear_delete``),
        ``detail``, and ``entry_ids``: the one matching entry when confirmed,
        else empty. ``absent`` means a look found nothing at the path, so no
        DELETE was sent and nothing was deleted.
        """
        await self._ensure_principal_id()
        # Nextcloud stores and serves a name only in NFC (an NFD upload lands
        # under its NFC name; a name on disk in NFD only is not indexed), so
        # the notes, the requests and every comparison carry that one form.
        target = unicodedata.normalize("NFC", _clean_dav_path(path))
        if not target:
            raise FileTrashUnavailableError("an empty path names the whole home folder")
        state = await _take_trash_turn()
        try:
            return await self._move_to_trash_one_at_a_time(
                path, target, allow_collective, state
            )
        finally:
            state.lock.release()

    async def _move_to_trash_one_at_a_time(
        self, path: str, target: str, allow_collective: bool, state: "_TrashState"
    ) -> Dict[str, Any]:
        """:meth:`move_to_trash` while holding the trash lock.

        The steps, and what a change of the world or a late, wrong or missing
        answer does at each: an earlier send of the same trash name without a
        clear answer refuses while it could still land
        (:meth:`_settle_pending`), first and again as the last look before the
        DELETE. The first look fixes what is
        deleted (identity and expected trash location) for the whole call:
        every later look must show the same, or nothing is sent. A wait for a
        later server second repeats every check. The DELETE is sent once. An
        answer that leaves it open marks it pending. A read of the trash bin
        after it, which starts after the DELETE ended, gives the second no
        later trash entry of this process may reach (the DELETE's own Date is
        the start of the request, before Nextcloud takes the entry's second).
        """
        name = unicodedata.normalize("NFC", target.rsplit("/", 1)[-1])
        if await self._settle_pending(state, name):
            # An earlier one may have landed: the next read of the bin sets
            # the floor.
            state.time_unclear = True
        first: tuple | None = None
        for _attempt in range(_TRASH_ATTEMPTS):
            ready = await self._trash_preflight(path, target, allow_collective)
            if ready is None and first is None:
                return self._nothing_there()
            if ready is not None:
                found, expected_key, before, look_second = ready
                seen = (self._identity(found), expected_key)
                if first is None:
                    first = seen
            if ready is None or seen != first:
                # Another file, another folder, or this one edited during a
                # wait: not what was checked first.
                raise FileTrashUnavailableError(
                    f"{path!r} changed while it was being checked. Look at it again"
                )
            if state.time_unclear:
                # The last operation ended before this listing started.
                state.floor = max(state.floor, before.second)
                state.time_unclear = False
            # The newest second a DELETE now could collide with: this
            # process's last operation, and every entry that the same file
            # name would get at its deletion time.
            floor = max(
                [state.floor]
                + [
                    row.deleted_at
                    for entry_id, row in before.entries.items()
                    if _nc_trash_filename(name, row.deleted_at) == entry_id
                ]
            )
            if look_second > floor:
                # The last reads before the DELETE: every earlier one of this
                # name must still be unable to land, and the target, read
                # last, must still be what the first look found.
                await self._settle_pending(state, name, target, found)
                break
            wait = floor - look_second + 1
            if wait > _TRASH_MAX_WAIT:
                raise FileTrashUnavailableError(
                    "an entry of the same name in the trash bin is dated ahead of "
                    "the server's clock, so a delete now could replace it. Nothing "
                    "was deleted"
                )
            logger.info("Trash delete: waiting %s s for a later server second", wait)
            await _sleep(wait)
        else:
            raise FileTrashUnavailableError(
                "the trash bin kept getting entries of the same name in the "
                "current second, so a delete could replace one of them. Nothing "
                "was deleted. Try again in a moment"
            )

        owner = found["owner"]
        where = {"collective": "collective", "shared": "owner"}.get(
            found["mount_type"], "own"
        )
        result: Dict[str, Any] = {
            "status_code": None,
            "where": where,
            "owner": owner or None,
            "entry_ids": [],
        }

        def unconfirmed(recovery: str, detail: str, **extra: Any) -> Dict[str, Any]:
            # No path, no file name, no raw exception: this lands in the
            # server's log.
            if recovery == "unclear_delete":
                logger.warning(
                    "Trash delete (%s trash): unclear whether anything was "
                    "deleted (HTTP %s)",
                    where,
                    result["status_code"],
                )
            else:
                logger.warning(
                    "Trash delete (%s trash): deleted, recovery not confirmed (%s)",
                    where,
                    recovery,
                )
            return {**result, "recovery": recovery, "detail": detail, **extra}

        # From here on the DELETE may have happened: nothing below may read as
        # "nothing was deleted". Sent once, with the file's ETag as condition
        # (a folder cannot carry one: Sabre matches If-Match only on files).
        # Never sends X-NC-Skip-Trashbin.
        headers = {} if found["folder"] else {"If-Match": found["etag"]}
        pending = _Pending(target, found["etag"], conditional=bool(headers))
        answer: Response | None = None
        after_second: int | None = None
        confirmed_at = 0
        try:
            try:
                answer = await self._send_marked(
                    state,
                    pending,
                    lambda: self._send_guarded("DELETE", target, headers),
                )
            except FileTrashUnavailableError:
                raise
            except Exception as e:  # noqa: BLE001 -- the DELETE may still be carried out
                return unconfirmed(
                    "unclear_delete",
                    f"Nextcloud did not answer the delete ({type(e).__name__}). It "
                    "may still be carried out, so until that is clear this "
                    "connector deletes nothing of that name",
                )
            result["status_code"] = answer.status_code
            if answer.status_code == 412 and headers:
                # Sabre checks If-Match before it deletes anything.
                raise FileTrashUnavailableError(
                    f"{path!r} changed after it was checked (Nextcloud refused "
                    "the conditional delete). Look at it again"
                )
            if answer.status_code != 204:
                # A 412 to a folder (sent without a condition) says nothing.
                return unconfirmed(
                    "unclear_delete",
                    f"Nextcloud answered {answer.status_code} to the delete"
                    + (
                        ". It may still be carried out, so until that is clear "
                        "this connector deletes nothing of that name"
                        if _outstanding(answer.status_code)
                        else ""
                    ),
                )
            try:
                after = await self._trash_snapshot()
            except Exception as e:  # noqa: BLE001 -- deleted; only the check failed
                return unconfirmed(
                    "unreadable",
                    f"the trash bin could not be read afterwards ({_reason(e)})",
                )
            after_second = after.second
            if any(
                entry_id in after.entries and after.entries[entry_id] != row
                for entry_id, row in before.entries.items()
            ):
                return unconfirmed(
                    "unreadable",
                    "an entry that was already in the trash bin changed during the "
                    "delete",
                )
            if any(entry_id not in after.entries for entry_id in before.entries):
                # Nextcloud's expiry (cron) or a person restoring or deleting
                # an entry: nothing says this file is lost, nothing confirms it.
                return unconfirmed(
                    "unreadable",
                    "the trash bin changed meanwhile: an entry that was already in "
                    "it is gone (expired, restored or deleted by someone)",
                    bin_changed=True,
                )
            matches = [
                entry_id
                for entry_id, row in after.entries.items()
                if entry_id not in before.entries
                and row.location is not None
                and _trash_location_key(row.location) == expected_key
            ]
            # A new entry for this path, as it agrees with itself, has this
            # name; it must be of the same kind (a folder has no size), and
            # its deletion time must fall between the last look and the
            # listing (one more second for Nextcloud's nudge on a lock).
            if any(
                after.entries[entry_id].folder != found["folder"]
                or not look_second
                <= after.entries[entry_id].deleted_at
                <= after.second + 1
                for entry_id in matches
            ):
                return unconfirmed(
                    "unreadable",
                    "a new entry for this path in the trash bin does not agree with "
                    "the delete (its kind or deletion time)",
                )
            if len(matches) == 1:
                confirmed_at = after.entries[matches[0]].deleted_at
                return {
                    **result,
                    "recovery": "confirmed",
                    "detail": "",
                    "entry_ids": matches,
                }
            if matches:
                return unconfirmed(
                    "ambiguous",
                    f"{len(matches)} new entries in the trash bin have this path as "
                    "their original location",
                )
            return unconfirmed(
                "none",
                "no new entry in the trash bin has this path as its original location",
            )
        finally:
            self._after_send(state, answer, after_second, confirmed_at)

    async def _send_marked(
        self,
        state: "_TrashState",
        pending: "_Pending",
        send: Any,
    ) -> Response:
        """Send once and return the answer, any HTTP status included.

        Called right after the last look at the earlier deletes of the same
        trash name (:meth:`_settle_pending`). With no answer the request may
        still be carried out by Nextcloud, at any time, and it is unknown
        whether it went out: ``pending`` is kept in ``state`` beside them, and
        the error, or a cancellation, goes on. Only a 204 says it was carried
        out right after that look, and only then are they dropped. A 4xx says
        it was not carried out: an abandoned attempt, which keeps them and
        adds nothing. An answer that leaves it open (:func:`_outstanding`: a
        202, or a gateway in front of Nextcloud answering 502, 503 or 504
        while Nextcloud may still be working on it) keeps them and adds
        ``pending`` beside them. A request that certainly never reached the
        server is a refusal and changes nothing.
        """
        try:
            answer = await send()
        except HTTPStatusError as e:
            answer = e.response
        except _NOT_SENT as e:
            raise FileTrashUnavailableError(
                f"Nextcloud could not be reached ({type(e).__name__}), so nothing "
                "was sent and nothing changed"
            ) from e
        except BaseException:
            self._mark_pending(state, pending)
            raise
        if answer.status_code == 204:
            mine = state.pending.get(self.username, {})
            mine.pop(_trash_key(pending.path), None)
            if not mine:
                state.pending.pop(self.username, None)
        elif _outstanding(answer.status_code):
            self._mark_pending(state, pending)
        return answer

    def _mark_pending(self, state: "_TrashState", pending: "_Pending") -> None:
        """Keep ``pending`` beside this user's other unclear deletes."""
        mine = state.pending.setdefault(self.username, {})
        mine.setdefault(_trash_key(pending.path), []).append(pending)

    @staticmethod
    def _after_send(
        state: "_TrashState",
        answer: Response | None,
        fresh_second: int | None,
        proven_second: int = 0,
    ) -> None:
        """Move the floor past an operation that may have made a trash entry.

        ``fresh_second``: the Date of a read that started after the answer
        came, so no later than Nextcloud's second for the entry, unless it
        nudged it on a lock (then the entry is in the bin with its time, and
        the next look at the bin sees it). Without one the next operation
        takes the second of its first read. ``proven_second``: an entry's own
        time, read from the bin.
        """
        state.floor = max(state.floor, proven_second)
        if answer is None:
            return
        if fresh_second is None:
            state.time_unclear = True
        else:
            state.floor = max(state.floor, fresh_second)

    async def _settle_pending(
        self,
        state: "_TrashState",
        name: str,
        target: str | None = None,
        first: Dict[str, Any] | None = None,
    ) -> bool:
        """Refuse while an earlier send of this process may still be carried out
        and could take the trash name that a delete of ``name`` would get.

        Only the same trash name can collide: Nextcloud files an entry as
        ``<name>.d<second>``, shortened past 250 bytes, so a delete of another
        name goes ahead.

        Each earlier send of that name could still land while its path holds
        what it was sent for: for a file sent with its ETag as condition, the
        same ETag (the file id does not count: Sabre compares the ETag only;
        another ETag or no file makes a late arrival fail with 412 or 404);
        for a folder, sent without a condition, any folder. The notes are
        grouped by path (in NFC: one file under two spellings is one path),
        each path is read once, and that one answer is compared with every
        note of that path: any match refuses.

        With ``target`` (the path about to be deleted) and ``first`` (what
        the first look found there) these are the last reads before the
        DELETE: the other paths first, then the target itself, which must
        still be what the first look found (file id, ETag, mount, owner,
        permissions, kind) and must match none of its own notes. Nothing is
        read after it. When no note names another path, the read right before
        this call (the second look of :meth:`_trash_preflight`, already
        compared with the first) is the target's last read, and its notes are
        compared with ``first``.

        Raises :class:`FileTrashUnavailableError` if one could still land, the
        target changed, or a read fails; nothing is sent then and every note
        stays. This only lets the delete go on: the notes stay until a DELETE
        of the name goes out right after such reads and is answered 204
        (:meth:`_send_marked`), since what was gone or changed may come back.
        One that comes back after the last read can still let the old request
        through. Returns whether there were notes.
        """
        notes = state.pending.get(self.username, {}).get(_trash_key(name), [])
        # Grouped by the path's NFC form: one file under two spellings is one
        # group, read once.
        by_path: Dict[str, list[_Pending]] = {}
        for pending in notes:
            key = unicodedata.normalize("NFC", pending.path)
            by_path.setdefault(key, []).append(pending)

        def held(pending: "_Pending", unclear: str = "") -> FileTrashUnavailableError:
            return FileTrashUnavailableError(
                f"an earlier delete of the same name by this connector got no "
                f"answer or an unclear one, and Nextcloud may still carry it "
                f"out{unclear}, so "
                f"nothing of that name is deleted while it could. That ends once "
                f"{pending.path!r} is gone"
                + (" or has another version" if pending.conditional else "")
                + ". A person can look at it and at Deleted files in the Nextcloud "
                "Files app. A restart of the connector also clears this, so look "
                "at the trash bin before restarting"
            )

        def check(group: list[_Pending], found: Dict[str, Any] | None) -> None:
            for pending in group:
                if pending.matches(found):
                    raise held(pending)

        others = [path for path in by_path if path != target]
        for path in others:
            try:
                found, _ = await self._mount_look(path)
            except (DavDescriptionError, HTTPError) as e:
                raise held(
                    by_path[path][0], f" (the look at it failed: {_reason(e)})"
                ) from e
            check(by_path[path], found)
        if target is None or first is None:
            return bool(notes)
        last = first
        if others:
            try:
                last, _ = await self._mount_look(target)
            except (DavDescriptionError, HTTPError) as e:
                raise FileTrashUnavailableError(
                    f"{target!r} could not be read clearly again right before "
                    f"the delete ({_reason(e)})"
                ) from e
            if last is None or self._identity(last) != self._identity(first):
                raise FileTrashUnavailableError(
                    f"{target!r} changed while it was being checked. Look at it again"
                )
        check(by_path.get(target, []), last)
        return bool(notes)

    async def _trash_preflight(
        self, path: str, target: str, allow_collective: bool
    ) -> "tuple[Dict[str, Any], str, _TrashListing, int] | None":
        """Every check before a trash DELETE; None if a look finds nothing.

        Returns the first look, the expected trash location key, the trash
        listing before the delete, and the server's second of the second look.
        Raises :class:`FileTrashUnavailableError` for every refusal.
        """
        try:
            found = await self._mount_props(target)
        except DavDescriptionError as e:
            raise FileTrashUnavailableError(
                f"the server did not clearly describe {path!r} ({e}), so it is "
                "unclear where a delete would put it"
            ) from e
        if found is None:
            return None
        mount_type = found["mount_type"]
        permissions = found["permissions"]
        owner = found["owner"]

        if not await self._trashbin_available():
            raise FileTrashUnavailableError(
                "this account has no files trash bin, so the delete would be permanent"
            )
        if found["mount_root"]:
            raise FileTrashUnavailableError(
                f"{path!r} is the root of a share or a collective: deleting it "
                "only removes it from this account's files and puts nothing in "
                "a trash bin"
            )
        if mount_type not in _TRASHABLE_MOUNT_TYPES or (
            "M" in permissions and mount_type != "collective"
        ):
            raise FileTrashUnavailableError(
                f"{path!r} is on storage of type {mount_type or 'mounted'!r}, "
                "whose trash bin cannot be checked from here"
            )
        if mount_type == "collective" and not allow_collective:
            raise FileTrashUnavailableError(
                f"{path!r} is a page in a collective, and pages have their own "
                "trash. Use the Collectives tools"
            )
        if "D" not in permissions:
            raise FileTrashUnavailableError(f"this account may not delete {path!r}")
        me = self._principal_or_username()
        if mount_type == "" and owner != me:
            raise FileTrashUnavailableError(
                f"{path!r} is described as this account's own file but belongs to "
                f"{owner or 'nobody named'}, so it is unclear whose trash bin it "
                "would land in"
            )
        if mount_type == "shared" and (not owner or owner == me):
            raise FileTrashUnavailableError(
                f"{path!r} is described as shared but its owner is "
                f"{'this account' if owner else 'not named'}, so it is unclear "
                "whose trash bin it would land in"
            )

        expected = target
        if mount_type == "collective":
            try:
                collective = await self._collective_root(target)
            except (DavDescriptionError, HTTPError) as e:
                raise FileTrashUnavailableError(
                    f"the collective around {path!r} could not be read clearly "
                    f"({_reason(e)}), so its trash entry could not be recognised"
                ) from e
            expected = target[len(collective) + 1 :]
        try:
            before = await self._trash_snapshot()
        except (DavDescriptionError, HTTPError) as e:
            raise FileTrashUnavailableError(
                f"this account's trash bin could not be read clearly before the "
                f"delete ({_reason(e)}), so a new entry could not be recognised "
                f"afterwards. {_trash_help(e)}"
            ) from e

        # Look again right before the DELETE. Only a look may say "nothing
        # there"; a 404 to the DELETE itself does not. Its Date is the
        # server's second the DELETE cannot come before.
        try:
            again, answer = await self._mount_look(target)
            look_second = _server_second(answer)
        except (DavDescriptionError, HTTPError) as e:
            raise FileTrashUnavailableError(
                f"{path!r} could not be read clearly again right before the "
                f"delete ({_reason(e)})"
            ) from e
        if again is None:
            return None
        if self._identity(again) != self._identity(found):
            raise FileTrashUnavailableError(
                f"{path!r} changed while it was being checked. Look at it again"
            )
        return found, _trash_location_key(expected), before, look_second

    @staticmethod
    def _nothing_there() -> Dict[str, Any]:
        """A look found nothing at the path: no DELETE was sent."""
        return {"status_code": None, "recovery": "absent", "entry_ids": []}

    async def trash_entry(self, entry_id: str) -> Dict[str, Any] | None:
        """The trash entry ``entry_id`` as a restore needs it; None if absent.

        Read as strictly as before a delete (:meth:`_trash_snapshot`): one
        entry missing, malformed or contradicting itself, or an id named twice,
        and nothing is offered for a restore. Raises
        :class:`FileTrashUnavailableError` then. Returns ``id`` and
        ``original_location`` (None where Nextcloud does not know it).
        """
        await self._ensure_principal_id()
        try:
            listing = await self._trash_snapshot()
        except _DuplicateTrashIdError as e:
            raise FileTrashUnavailableError(
                "more than one trash entry has one id, so it is unclear which "
                "one a restore would bring back"
            ) from e
        except (DavDescriptionError, HTTPError) as e:
            raise FileTrashUnavailableError(
                f"the trash bin could not be read clearly ({_reason(e)}), so it "
                "is unclear what a restore would bring back"
            ) from e
        row = listing.entries.get(entry_id)
        if row is None:
            return None
        return {"id": entry_id, "original_location": row.location}

    async def restore_from_trash(self, entry_id: str) -> Dict[str, Any]:
        """Restore a trashed entry to the location it was deleted from."""
        await self._ensure_principal_id()
        source = f"{self._trashbin_base()}/trash/{quote(entry_id, safe='')}"
        destination = f"{self._trashbin_base()}/restore/{quote(entry_id, safe='')}"
        # No Overwrite header: "restore" is a virtual collection, and with
        # "Overwrite: F" Sabre reports HTTP 412 "destination node already
        # exists" even when nothing sits at the original location. Nextcloud's
        # own web UI does not send the header either.
        await self._make_request(
            "MOVE",
            source,
            headers={
                "Destination": self._dav_header_uri(destination),
            },
        )
        return {"restored": entry_id}

    async def list_versions(
        self,
        path: str,
        *,
        file_id: Optional[str | int] = None,
        current_modified: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List the versions of a file, newest first.

        Nextcloud includes the *current* revision in this listing (keyed by
        the live file's mtime), but its content cannot be fetched from the
        versions endpoint -- only historical revisions can. Pass the live
        file's ``getlastmodified`` as ``current_modified`` to have that entry
        marked ``is_current=True``; the match is the one Nextcloud's own web
        UI makes (version mtime == file mtime, at second precision). Without
        it ``is_current`` is ``None`` (unknown).

        Nextcloud returns the entries in database order (no ``ORDER BY``), so
        they are sorted here by ``modified``, newest first.

        ``file_id`` lets a caller that already resolved the path (e.g. the
        MCP tool layer, which does so for the excluded-tag guard) skip a
        second ``get_fileid`` round-trip. Resolved internally when omitted,
        so the method still works standalone.
        """
        await self._ensure_principal_id()
        if file_id is None:
            file_id = await self.get_fileid(path)
        if not file_id:
            raise ValueError(f"No file id for path: {path}")

        response = await self._make_request(
            "PROPFIND",
            f"{self._versions_base()}/versions/{file_id}",
            content=self._propfind_body(self._VERSION_PROPS),
            headers={
                "Depth": "1",
                "Content-Type": "application/xml",
            },
        )

        root = ET.fromstring(response.content)
        versions: List[Dict[str, Any]] = []
        for response_elem in root.findall(".//{DAV:}response"):
            href_elem = response_elem.find("{DAV:}href")
            if href_elem is None or not href_elem.text:
                continue
            version_id = unquote(href_elem.text.rstrip("/").split("/")[-1])
            # The collection itself is named after the file id.
            if not version_id or version_id == str(file_id):
                continue
            entry = self._read_props(response_elem, self._VERSION_PROPS)
            entry["version_id"] = version_id
            entry["revision_etag"] = normalize_etag(entry.get("revision_etag"))
            versions.append(entry)

        current = _http_date(current_modified)
        for entry in versions:
            entry["is_current"] = (
                None
                if current is None
                else _http_date(entry.get("modified")) == current
            )
        versions.sort(
            key=lambda v: _http_date(v.get("modified")) or _EPOCH, reverse=True
        )
        return {"path": path, "file_id": file_id, "versions": versions}

    async def stream_version_to_file(
        self,
        file_id: str | int,
        version_id: str,
        dest: Path,
        *,
        max_bytes: int | None = None,
    ) -> Tuple[int, str, Optional[str]]:
        """Stream one stored version of a file to ``dest``.

        Same contract as :meth:`stream_to_file`, except that the returned etag
        is the version's revision id, not the live file's ETag. Raises
        ``HTTPStatusError`` (404) for a revision with no stored content --
        including the *current* revision, which Nextcloud lists but serves only
        from the files endpoint.
        """
        await self._ensure_principal_id()
        dav_path = (
            f"{self._versions_base()}/versions/{file_id}/{quote(version_id, safe='')}"
        )
        return await self._stream_dav_to_file(
            dav_path,
            f"version {version_id} of file {file_id}",
            dest,
            max_bytes=max_bytes,
        )

    async def restore_version(
        self, path: str, version_id: str, *, file_id: Optional[str | int] = None
    ) -> Dict[str, Any]:
        """Roll a file back to an earlier version.

        The current content is not lost: Nextcloud stores it as a version in
        turn, so the rollback itself can be undone.

        ``file_id``: see :meth:`list_versions`.
        """
        await self._ensure_principal_id()
        if file_id is None:
            file_id = await self.get_fileid(path)
        if not file_id:
            raise ValueError(f"No file id for path: {path}")

        source = (
            f"{self._versions_base()}/versions/{file_id}/{quote(version_id, safe='')}"
        )
        destination = f"{self._versions_base()}/restore/target"
        await self._make_request(
            "MOVE",
            source,
            headers={
                "Destination": self._dav_header_uri(destination),
            },
        )
        return {"path": path, "restored_version": version_id}

    async def set_version_label(
        self,
        path: str,
        version_id: str,
        label: str,
        *,
        file_id: Optional[str | int] = None,
    ) -> Dict[str, Any]:
        """Name a version, rename it, or (with ``label=""``) clear its name.

        A ``PROPPATCH`` of ``nc:version-label`` on the version resource, as
        Nextcloud's web UI sends it. The element is always written with an
        explicit closing tag: Sabre parses a self-closing ``<nc:version-label/>``
        as ``null``, which Nextcloud's ``string``-typed handler rejects with a
        TypeError, so clearing must send an empty *string* instead.

        Raises :class:`VersionLabelRejected` when the server answers the
        multistatus with a non-2xx status for the property -- e.g. a storage
        backend that cannot store version metadata -- or with a body that is
        not a multistatus. Raises ``ValueError``, before any request, for a
        label holding characters XML 1.0 cannot carry (see
        :func:`xml_text_problem`).

        ``file_id``: see :meth:`list_versions`.
        """
        problem = xml_text_problem(label)
        if problem:
            raise ValueError(f"Invalid version label: {problem}")
        await self._ensure_principal_id()
        if file_id is None:
            file_id = await self.get_fileid(path)
        if not file_id:
            raise ValueError(f"No file id for path: {path}")

        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<d:propertyupdate xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns">'
            "<d:set><d:prop>"
            f"<nc:version-label>{xml_escape(label)}</nc:version-label>"
            "</d:prop></d:set>"
            "</d:propertyupdate>"
        )
        response = await self._make_request(
            "PROPPATCH",
            f"{self._versions_base()}/versions/{file_id}/{quote(version_id, safe='')}",
            content=body,
            headers={"Content-Type": _XML_CONTENT_TYPE},
        )

        # A PROPPATCH succeeds at the HTTP level (207) even when the property
        # update itself was refused; the verdict is in the propstat status.
        # An empty 2xx body is RFC 8144's minimal success (204), with no
        # propstat to read; _make_request has already raised on a non-2xx.
        if not response.content.strip():
            return {"path": path, "version_id": version_id, "label": label}
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError as e:
            # Fail closed: the label may or may not have been applied, and only
            # a listing can tell. Log the status so the ambiguity is debuggable.
            logger.warning(
                "Unparseable PROPPATCH response (HTTP %s) for version %s of %s",
                response.status_code,
                version_id,
                path,
            )
            raise VersionLabelRejected(
                f"Nextcloud answered the label update of version {version_id!r} "
                f"of {path!r} with a body that is not a DAV multistatus: {e}"
            ) from e
        # Success must be affirmed: a multistatus with no readable status line
        # says nothing about whether the write landed, so it is not a success.
        confirmed = False
        for propstat in root.iter("{DAV:}propstat"):
            status = (propstat.findtext("{DAV:}status") or "").split()
            if len(status) < 2:
                continue
            if not status[1].startswith("2"):
                raise VersionLabelRejected(
                    f"Nextcloud refused to set the label of version {version_id!r} "
                    f"of {path!r}: {' '.join(status[1:])}"
                )
            confirmed = True
        if not confirmed:
            raise VersionLabelRejected(
                f"Nextcloud's answer to the label update of version {version_id!r} "
                f"of {path!r} carried no property status, so success is unconfirmed"
            )
        return {"path": path, "version_id": version_id, "label": label}

    # -- File tags (systemtags) ---------------------------------------------
    #
    # The client already covered tags (create/assign/remove/search); only two
    # read paths were missing: list every tag, and list the tags of one file.

    _TAG_PROPFIND = """<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:prop>
    <oc:id/>
    <oc:display-name/>
    <oc:user-visible/>
    <oc:user-assignable/>
  </d:prop>
</d:propfind>"""

    async def list_tags(self) -> List[Dict[str, Any]]:
        """Every system tag defined on this instance."""
        response = await self._make_request(
            "PROPFIND",
            "/remote.php/dav/systemtags/",
            headers={
                "Depth": "1",
                "Content-Type": _XML_CONTENT_TYPE,
            },
            content=self._TAG_PROPFIND,
        )

        return self._tags_from_multistatus(ET.fromstring(response.content))

    @staticmethod
    def _tags_from_multistatus(root: Any) -> List[Dict[str, Any]]:
        """Extract tags from a systemtags PROPFIND response.

        The collection itself comes back as a response element and is skipped.
        An entry without an id or display name cannot be used for anything, so
        it is dropped rather than surfaced with placeholder values.
        """
        tags: List[Dict[str, Any]] = []
        for response_elem in root.findall("{DAV:}response"):
            href = response_elem.find("{DAV:}href")
            if href is None or href.text == "/remote.php/dav/systemtags/":
                continue
            name_elem = response_elem.find(".//{http://owncloud.org/ns}display-name")
            id_elem = response_elem.find(".//{http://owncloud.org/ns}id")
            # An entry without a usable id or name cannot be acted on, and an
            # empty display name would also make the sort key ambiguous.
            if id_elem is None or not id_elem.text:
                continue
            if name_elem is None or not (name_elem.text or "").strip():
                continue
            assignable = response_elem.find(
                ".//{http://owncloud.org/ns}user-assignable"
            )
            tags.append(
                {
                    "id": int(id_elem.text),
                    "name": name_elem.text or "",
                    "assignable": (assignable is None or assignable.text != "false"),
                }
            )
        return sorted(tags, key=lambda t: t["name"].lower())

    async def get_file_tags(self, path: str) -> Dict[str, Any]:
        """The tags assigned to one file.

        Nextcloud only reports tag *ids* on the file, so the names are looked
        up from the full list. That is one extra call, but ids alone are of
        little use to the caller -- and unguessable for a language model.
        """
        file_id = await self.get_fileid(path)
        if not file_id:
            raise ValueError(f"No file id for path: {path}")

        response = await self._make_request(
            "PROPFIND",
            f"/remote.php/dav/systemtags-relations/files/{file_id}",
            headers={
                "Depth": "1",
                "Content-Type": _XML_CONTENT_TYPE,
            },
            content=self._TAG_PROPFIND,
        )

        root = ET.fromstring(response.content)
        ids: List[int] = []
        for id_elem in root.findall(".//{http://owncloud.org/ns}id"):
            if id_elem.text and id_elem.text.isdigit():
                ids.append(int(id_elem.text))

        names = {t["id"]: t["name"] for t in await self.list_tags()}
        return {
            "path": path,
            "file_id": file_id,
            "tags": [
                {"id": i, "name": names.get(i, f"(unknown tag {i})")}
                for i in sorted(set(ids))
            ],
        }
