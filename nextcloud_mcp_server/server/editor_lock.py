"""Writing a file that the Nextcloud Text editor holds locked.

Text takes a files_lock app lock whenever an editor view of a file is open,
preview included, and only releases it on a clean close, so a closed tab can
leave it behind for good (nextcloud/text#9042). With
``COLLECTIVES_RELEASE_EDITOR_LOCK`` set, the tools that write Markdown pages
release that lock, and only that lock: a lock a person set, another app's lock
(e.g. Collabora) or a token lock stays respected.

Releasing a lock changes the file's etag, and so does taking one, so the
caller's etag can no longer match. The current content must still be exactly
what the change was computed on (by content hash), checked before the lock is
released and again after, and the write is conditional on the fresh etag.
"""

import hashlib
import logging
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

logger = logging.getLogger(__name__)

# files_lock ``ILock::TYPE_APP`` and the app id the Text editor locks under.
LOCK_TYPE_APP = 1
TEXT_EDITOR_APP = "text"


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def write_through_editor_lock(
    webdav: Any,
    path: str,
    content: bytes,
    content_type: str,
    expected_hash: str,
    *,
    conflict: str,
    locked: str,
    refused_status: int,
    file_id: int | None = None,
) -> dict[str, Any]:
    """Release the Text editor's lock on ``path`` and write ``content``.

    ``expected_hash`` is the hash of the content the change was computed on.
    ``refused_status`` is the status of the caller's own write: 423, or 412
    when taking the lock changed the etag. A 412 with no editor lock on the
    file is an ordinary conflict, so the caller's etag keeps its meaning.
    Raises ``ToolError(conflict)`` when the file changed, ``ToolError(locked)``
    when someone or something other than the Text editor holds the lock (or
    the editor takes it again twice), and a refusal when this user may not
    release the lock. Returns ``write_file``'s result on success.
    """
    for _attempt in range(2):
        # Check the content before touching the lock: a 412 is often a real
        # save by someone typing in the editor, and their lock must not be
        # released only to refuse the write afterwards.
        current, _, fresh_etag = await webdav.read_file(path)
        if content_hash(current) != expected_hash:
            raise ToolError(conflict)

        lock = await webdav.get_lock(path)
        if lock is None and refused_status == 412:
            raise ToolError(conflict)
        if lock is not None:
            if (lock["owner_type"], lock["editor"]) != (
                LOCK_TYPE_APP,
                TEXT_EDITOR_APP,
            ):
                raise ToolError(locked)
            target = lock["file_id"] or file_id
            if target is None:
                raise ToolError(
                    f"Nextcloud did not report the file id of {path!r}, so the "
                    "editor's lock cannot be released. Nothing was written."
                )
            # files_lock's unlock call names no owner, so a person who locks
            # the file between get_lock and here would be unlocked too. Text
            # holds the lock in that window and files_lock refuses a second
            # lock, so this needs Text's lock to vanish in those milliseconds.
            if not await webdav.release_lock(target):
                raise ToolError(
                    f"{path!r} is open in the Nextcloud editor and this user may "
                    "not release the editor's lock. Nothing was written. Close it "
                    "in Nextcloud and try again."
                )
            logger.info("Released the Text editor lock on %s", path)
            # Releasing changes the etag: read again, and check again.
            current, _, fresh_etag = await webdav.read_file(path)
            if content_hash(current) != expected_hash:
                raise ToolError(conflict)

        result = await webdav.write_file(
            path, content, content_type, if_match=fresh_etag
        )
        if result.get("status_code") == 412:
            raise ToolError(conflict)
        if result.get("status_code") != 423:
            return result
        # An open editor takes its lock again right after a release. One more
        # round, then give up.
    raise ToolError(locked)
