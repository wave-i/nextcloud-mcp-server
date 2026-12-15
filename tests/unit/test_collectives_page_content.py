"""Writing Collectives page content through the Collectives tools.

Uses invented payloads and a mocked client; the WebDAV round trip against a
real Collectives install is covered in tests/server/test_collectives_mcp.py.
"""

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.models.collectives import PageInfo, page_file_path
from nextcloud_mcp_server.models.webdav import FileEdit
from nextcloud_mcp_server.server.collectives import configure_collectives_tools

pytestmark = pytest.mark.unit

CURRENT = b"# Steps\n\n- one\n"
CURRENT_HASH = hashlib.sha256(CURRENT).hexdigest()


def _page(**extra) -> dict:
    page = {
        "id": 12,
        "title": "Release checklist",
        "fileName": "Release checklist.md",
        "filePath": "",
        "collectivePath": "Collectives/Example",
        "parentId": 1,
        "timestamp": 1700000000,
        "size": 42,
    }
    page.update(extra)
    return page


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path."""
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture(autouse=True)
def no_pretty_urls(mocker):
    mocker.patch(
        "nextcloud_mcp_server.links._pretty_urls_for", AsyncMock(return_value=None)
    )


@pytest.fixture
def exclude_collective(mocker, client):
    """EXCLUDED_TAGS set, its one tag on the collective folder."""
    mocker.patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_settings",
        return_value=SimpleNamespace(excluded_tags="no-ai", allowed_tags=""),
    )
    client.webdav.get_tag_by_name.return_value = {"id": 7}
    client.webdav.get_files_by_tag.return_value = [
        {"path": "Collectives/Example", "is_directory": True}
    ]


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer(name="test-collectives-content")
    configure_collectives_tools(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}


@pytest.fixture
def client(mocker):
    client = SimpleNamespace(collectives=AsyncMock(), webdav=AsyncMock())
    client.collectives.get_page.return_value = _page()
    client.webdav.read_file.return_value = (b"# Steps\n\n- one\n", None, "e1")
    client.webdav.write_file.return_value = {"status_code": 204, "etag": "e2"}
    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_client",
        AsyncMock(return_value=client),
    )
    return client


@pytest.fixture
def ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


@pytest.mark.parametrize(
    ("file_path", "file_name", "expected"),
    [
        ("", "Release checklist.md", "Collectives/Example/Release checklist.md"),
        ("Parent", "Readme.md", "Collectives/Example/Parent/Readme.md"),
        ("/Parent/Child/", "Readme.md", "Collectives/Example/Parent/Child/Readme.md"),
    ],
)
def test_page_file_path(file_path, file_name, expected):
    page = PageInfo(**_page(filePath=file_path, fileName=file_name))
    assert page_file_path(page) == expected


def test_page_path_without_collective_path_is_none():
    assert page_file_path(PageInfo(**_page(collectivePath=None))) is None


async def test_get_page_returns_etag(tools, client, ctx):
    result = await tools["collectives_get_page"](ctx=ctx, collective_id=4, page_id=12)
    assert result.etag == "e1"
    assert result.content == "# Steps\n\n- one\n"
    assert result.content_hash == CURRENT_HASH


async def test_get_page_drops_the_etag_of_unreadable_content(tools, client, ctx):
    """An etag without the content it identifies would invite a blind write."""
    client.webdav.read_file.return_value = (b"\xff\xfe", None, "e1")
    result = await tools["collectives_get_page"](ctx=ctx, collective_id=4, page_id=12)
    assert (result.content, result.etag, result.content_hash) == (None, None, None)


async def test_create_page_with_content_writes_it(tools, client, ctx):
    client.collectives.create_page.return_value = _page()

    result = await tools["collectives_create_page"](
        ctx=ctx, collective_id=4, parent_id=1, title="Release checklist", content="Hi"
    )

    client.webdav.write_file.assert_awaited_once_with(
        "Collectives/Example/Release checklist.md",
        b"Hi",
        "text/markdown",
        if_match="*",
    )
    assert result.etag == "e2"


async def test_create_page_without_content_writes_nothing(tools, client, ctx):
    client.collectives.create_page.return_value = _page()

    result = await tools["collectives_create_page"](
        ctx=ctx, collective_id=4, parent_id=1, title="Release checklist"
    )

    client.webdav.write_file.assert_not_awaited()
    assert result.etag is None


async def test_create_page_names_the_page_when_content_write_fails(tools, client, ctx):
    """The page already exists, so the error must say so to prevent a duplicate."""
    client.collectives.create_page.return_value = _page()
    client.webdav.write_file.return_value = {"status_code": 423, "message": "Locked"}

    with pytest.raises(ToolError, match="Page 12 was created") as exc:
        await tools["collectives_create_page"](
            ctx=ctx,
            collective_id=4,
            parent_id=1,
            title="Release checklist",
            content="x",
        )
    assert "collectives_update_page_content" in str(exc.value)
    assert ".." not in str(exc.value)


async def test_create_page_412_on_force_write_says_file_is_gone(tools, client, ctx):
    """With if_match='*' a 412 means the file vanished, not a concurrent edit."""
    client.collectives.create_page.return_value = _page()
    client.webdav.write_file.return_value = {"status_code": 412, "message": "x"}

    with pytest.raises(ToolError, match="no longer exists") as exc:
        await tools["collectives_create_page"](
            ctx=ctx,
            collective_id=4,
            parent_id=1,
            title="Release checklist",
            content="x",
        )
    assert "changed by someone else" not in str(exc.value)


async def test_create_page_refuses_oversize_content_before_creating(
    tools, client, ctx, mocker
):
    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_settings",
        return_value=SimpleNamespace(webdav_write_max_mb=1),
    )

    with pytest.raises(ToolError, match="WEBDAV_WRITE_MAX_MB"):
        await tools["collectives_create_page"](
            ctx=ctx,
            collective_id=4,
            parent_id=1,
            title="Release checklist",
            content="x" * (1024 * 1024 + 1),
        )
    client.collectives.create_page.assert_not_awaited()


async def test_update_edits_reports_unreadable_page_file(tools, client, ctx):
    """A page whose file vanished gives a ToolError, not a raw HTTP error."""
    response = httpx2.Response(404, request=httpx2.Request("GET", "http://nc/x"))
    client.webdav.read_file.side_effect = httpx2.HTTPStatusError(
        "not found", request=response.request, response=response
    )

    with pytest.raises(ToolError, match="HTTP 404"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            edits=[FileEdit(old_string="- one", new_string="- two")],
        )
    client.webdav.write_file.assert_not_awaited()


async def test_update_replaces_content_guarded_by_etag(tools, client, ctx):
    result = await tools["collectives_update_page_content"](
        ctx=ctx,
        collective_id=4,
        page_id=12,
        content="New",
        etag="e1",
        content_hash=CURRENT_HASH,
    )

    client.webdav.write_file.assert_awaited_once_with(
        "Collectives/Example/Release checklist.md",
        b"New",
        "text/markdown",
        if_match="e1",
    )
    assert (result.etag, result.size, result.replacements) == ("e2", 3, None)
    assert result.content_hash == hashlib.sha256(b"New").hexdigest()


async def test_update_applies_edits_against_current_etag(tools, client, ctx):
    result = await tools["collectives_update_page_content"](
        ctx=ctx,
        collective_id=4,
        page_id=12,
        edits=[FileEdit(old_string="- one", new_string="- one\n- two")],
    )

    client.webdav.write_file.assert_awaited_once_with(
        "Collectives/Example/Release checklist.md",
        b"# Steps\n\n- one\n- two\n",
        "text/markdown",
        if_match="e1",
    )
    assert result.replacements == 1


async def test_update_refuses_stale_etag_before_writing(tools, client, ctx):
    with pytest.raises(ToolError, match="changed since you read it"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            edits=[FileEdit(old_string="- one", new_string="- two")],
            etag="old",
        )
    client.webdav.write_file.assert_not_awaited()


async def test_update_reports_unmatched_edit(tools, client, ctx):
    with pytest.raises(ToolError, match="Nothing was changed"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            edits=[FileEdit(old_string="absent", new_string="x")],
        )
    client.webdav.write_file.assert_not_awaited()


async def test_update_reports_concurrent_change(tools, client, ctx):
    client.webdav.write_file.return_value = {"status_code": 412, "message": "x"}

    with pytest.raises(ToolError, match="changed by someone else"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            content="New",
            etag="e1",
            content_hash=CURRENT_HASH,
        )


@pytest.mark.parametrize(
    "args",
    [{}, {"content": "x", "edits": [FileEdit(old_string="a", new_string="b")]}],
)
async def test_update_needs_exactly_one_of_content_or_edits(tools, client, ctx, args):
    with pytest.raises(ToolError, match="exactly one"):
        await tools["collectives_update_page_content"](
            ctx=ctx, collective_id=4, page_id=12, **args
        )
    client.collectives.get_page.assert_not_awaited()


@pytest.mark.parametrize("etag", ["", "  "])
async def test_update_refuses_blank_etag(tools, client, ctx, etag):
    """A blank etag must not fall through to the unguarded overwrite."""
    with pytest.raises(ToolError, match="etag is empty"):
        await tools["collectives_update_page_content"](
            ctx=ctx, collective_id=4, page_id=12, content="New", etag=etag
        )
    client.webdav.write_file.assert_not_awaited()


async def test_update_respects_excluded_tags(tools, client, ctx, exclude_collective):
    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            content="New",
            etag="e1",
            content_hash=CURRENT_HASH,
        )
    client.webdav.write_file.assert_not_awaited()


async def test_update_edits_check_excluded_tags_before_reading(
    tools, client, ctx, exclude_collective
):
    with pytest.raises(ToolError, match="excluded tag"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            edits=[FileEdit(old_string="- one", new_string="- two")],
        )
    client.webdav.read_file.assert_not_awaited()


async def test_update_refuses_content_over_write_limit(tools, client, ctx, mocker):
    mocker.patch(
        "nextcloud_mcp_server.server.collectives.get_settings",
        return_value=SimpleNamespace(webdav_write_max_mb=1),
    )

    with pytest.raises(ToolError, match="WEBDAV_WRITE_MAX_MB"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            content="x" * (1024 * 1024 + 1),
            etag="e1",
            content_hash=CURRENT_HASH,
        )
    client.webdav.write_file.assert_not_awaited()


# --- No forced overwrite, and the content hash (nextcloud/server#63994) ------
#
# Nextcloud keeps a file's etag when it is written twice within one second, so
# If-Match alone can accept a replacement based on content the caller never
# saw. Replacing the whole page therefore needs etag and content_hash, and the
# current content is compared before the write.


async def _replace(tools, ctx, **overrides):
    kwargs = {
        "collective_id": 4,
        "page_id": 12,
        "content": "New",
        "etag": "e1",
        "content_hash": CURRENT_HASH,
    }
    kwargs.update(overrides)
    return await tools["collectives_update_page_content"](ctx=ctx, **kwargs)


@pytest.mark.parametrize(
    "missing",
    [{"etag": None}, {"content_hash": None}, {"etag": None, "content_hash": None}],
)
async def test_replacing_without_etag_and_hash_is_refused(tools, client, ctx, missing):
    with pytest.raises(ToolError, match="needs the etag and content_hash"):
        await _replace(tools, ctx, **missing)
    client.collectives.get_page.assert_not_awaited()
    client.webdav.write_file.assert_not_awaited()


@pytest.mark.parametrize("bad", ["abc", "z" * 64, CURRENT_HASH + "0"])
async def test_malformed_content_hash_is_refused(tools, client, ctx, bad):
    with pytest.raises(ToolError, match="64-character"):
        await _replace(tools, ctx, content_hash=bad)
    client.webdav.write_file.assert_not_awaited()


async def test_content_hash_is_case_and_space_tolerant(tools, client, ctx):
    await _replace(tools, ctx, content_hash=f" {CURRENT_HASH.upper()} ")
    client.webdav.write_file.assert_awaited_once()


async def test_changed_content_is_refused_under_an_unchanged_etag(tools, client, ctx):
    """The same-second case: same etag, different content."""
    client.webdav.read_file.return_value = (CURRENT + b"- two\n", None, "e1")

    with pytest.raises(ToolError, match="changed by someone else"):
        await _replace(tools, ctx)
    client.webdav.write_file.assert_not_awaited()


async def test_edits_check_a_given_content_hash(tools, client, ctx):
    with pytest.raises(ToolError, match="changed since you read it"):
        await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            edits=[FileEdit(old_string="- one", new_string="- two")],
            content_hash=hashlib.sha256(b"older").hexdigest(),
        )
    client.webdav.write_file.assert_not_awaited()


async def test_edits_return_the_hash_of_what_was_written(tools, client, ctx):
    result = await tools["collectives_update_page_content"](
        ctx=ctx,
        collective_id=4,
        page_id=12,
        edits=[FileEdit(old_string="- one", new_string="- two")],
    )
    assert result.content_hash == hashlib.sha256(b"# Steps\n\n- two\n").hexdigest()


# --- Releasing the Text editor's lock (COLLECTIVES_RELEASE_EDITOR_LOCK) ------
#
# Text locks a page whenever an editor view is open, preview included, and
# leaks the lock when a tab dies (nextcloud/text#9042). With the setting on,
# the content is re-read and hash-checked before the lock is touched, only
# that lock is released, the content is checked once more, and the write is
# conditional on the etag read after the release. A person's lock and every
# content conflict are still refused.

TEXT_LOCK = {"file_id": 12, "owner_type": 1, "editor": "text"}


@pytest.fixture
def release_enabled(mocker):
    return mocker.patch(
        "nextcloud_mcp_server.server.collectives.cfg_bool", return_value=True
    )


@pytest.fixture
def editor_locked(client):
    client.webdav.write_file.side_effect = [
        {"status_code": 423, "message": "File is locked"},
        {"status_code": 204, "etag": "e3"},
    ]
    client.webdav.get_lock = AsyncMock(return_value=TEXT_LOCK)
    client.webdav.release_lock = AsyncMock(return_value=True)
    client.webdav.read_file.side_effect = [
        (CURRENT, None, "e1"),  # the tool's own read
        (CURRENT, None, "e-locked"),  # check before the release
        (CURRENT, None, "e-after-release"),
    ]
    return client


async def test_editor_lock_is_refused_when_release_is_off(
    tools, editor_locked, ctx, mocker
):
    mocker.patch("nextcloud_mcp_server.server.collectives.cfg_bool", return_value=False)
    with pytest.raises(ToolError, match="locked"):
        await _replace(tools, ctx)
    editor_locked.webdav.get_lock.assert_not_awaited()
    editor_locked.webdav.release_lock.assert_not_awaited()


@pytest.mark.parametrize("mode", ["content", "edits"])
async def test_editor_lock_is_released_and_the_page_written(
    tools, editor_locked, ctx, release_enabled, mode
):
    if mode == "content":
        result = await _replace(tools, ctx)
        written = b"New"
    else:
        result = await tools["collectives_update_page_content"](
            ctx=ctx,
            collective_id=4,
            page_id=12,
            edits=[FileEdit(old_string="- one", new_string="- two")],
        )
        written = b"# Steps\n\n- two\n"

    editor_locked.webdav.release_lock.assert_awaited_once_with(12)
    retry = editor_locked.webdav.write_file.await_args_list[1]
    assert retry.args[1] == written
    assert retry.kwargs["if_match"] == "e-after-release"
    assert result.etag == "e3"


@pytest.mark.parametrize(
    "lock",
    [
        {"file_id": 12, "owner_type": 0, "editor": None},
        {"file_id": 12, "owner_type": 1, "editor": "richdocuments"},
        {"file_id": 12, "owner_type": 2, "editor": None},
    ],
    ids=["person", "other-app", "token"],
)
async def test_only_the_text_editors_lock_is_released(
    tools, editor_locked, ctx, release_enabled, lock
):
    editor_locked.webdav.get_lock.return_value = lock
    with pytest.raises(ToolError, match="locked by a person or another app"):
        await _replace(tools, ctx)
    editor_locked.webdav.release_lock.assert_not_awaited()
    assert editor_locked.webdav.write_file.await_count == 1


async def test_refused_release_writes_nothing(
    tools, editor_locked, ctx, release_enabled
):
    editor_locked.webdav.release_lock.return_value = False
    with pytest.raises(ToolError, match="may not release"):
        await _replace(tools, ctx)
    assert editor_locked.webdav.write_file.await_count == 1


async def test_content_changed_in_the_editor_leaves_the_lock_alone(
    tools, editor_locked, ctx, release_enabled
):
    """Someone's typing reached the file: refused before the lock is touched."""
    editor_locked.webdav.read_file.side_effect = [
        (CURRENT, None, "e1"),
        (CURRENT + b"typed\n", None, "e-typed"),
    ]
    with pytest.raises(ToolError, match="changed by someone else"):
        await _replace(tools, ctx)
    editor_locked.webdav.get_lock.assert_not_awaited()
    editor_locked.webdav.release_lock.assert_not_awaited()
    assert editor_locked.webdav.write_file.await_count == 1


async def test_content_changed_during_the_release_is_still_a_conflict(
    tools, editor_locked, ctx, release_enabled
):
    editor_locked.webdav.read_file.side_effect = [
        (CURRENT, None, "e1"),
        (CURRENT, None, "e-locked"),
        (CURRENT + b"typed\n", None, "e-typed"),
    ]
    with pytest.raises(ToolError, match="changed by someone else"):
        await _replace(tools, ctx)
    editor_locked.webdav.release_lock.assert_awaited_once_with(12)
    assert editor_locked.webdav.write_file.await_count == 1


async def test_missing_file_id_falls_back_to_the_page_id(
    tools, editor_locked, ctx, release_enabled
):
    """A Collectives page id is its file id."""
    editor_locked.webdav.get_lock.return_value = {**TEXT_LOCK, "file_id": None}
    await _replace(tools, ctx)
    editor_locked.webdav.release_lock.assert_awaited_once_with(12)


async def test_editor_relocking_gives_up_after_one_more_round(
    tools, editor_locked, ctx, release_enabled
):
    editor_locked.webdav.write_file.side_effect = [
        {"status_code": 423, "message": "File is locked"}
    ] * 3
    editor_locked.webdav.read_file.side_effect = [(CURRENT, None, "e1")] * 5
    with pytest.raises(ToolError, match="locked"):
        await _replace(tools, ctx)
    assert editor_locked.webdav.release_lock.await_count == 2
    assert editor_locked.webdav.write_file.await_count == 3


async def test_etag_changed_by_a_lock_is_written_after_the_content_check(
    tools, editor_locked, ctx, release_enabled
):
    """Opening the page in the editor after it was read changes the etag: the
    first write fails If-Match (412) although the content is unchanged."""
    editor_locked.webdav.write_file.side_effect = [
        {"status_code": 412, "message": "x"},
        {"status_code": 204, "etag": "e3"},
    ]
    result = await _replace(tools, ctx)
    editor_locked.webdav.release_lock.assert_awaited_once_with(12)
    assert result.etag == "e3"


async def test_412_without_an_editor_lock_is_a_conflict(
    tools, editor_locked, ctx, release_enabled
):
    """A stale etag stays a conflict when no editor lock explains it."""
    editor_locked.webdav.get_lock.return_value = None
    editor_locked.webdav.write_file.side_effect = [{"status_code": 412, "message": "x"}]
    with pytest.raises(ToolError, match="changed by someone else"):
        await _replace(tools, ctx)
    editor_locked.webdav.release_lock.assert_not_awaited()
    assert editor_locked.webdav.write_file.await_count == 1


async def test_412_without_the_setting_is_a_conflict(tools, editor_locked, ctx, mocker):
    mocker.patch("nextcloud_mcp_server.server.collectives.cfg_bool", return_value=False)
    editor_locked.webdav.write_file.side_effect = [{"status_code": 412, "message": "x"}]
    with pytest.raises(ToolError, match="changed by someone else"):
        await _replace(tools, ctx)
    editor_locked.webdav.get_lock.assert_not_awaited()


async def test_create_page_never_releases_a_lock(tools, client, ctx, release_enabled):
    """Creating has no earlier content to check against, so a lock stays."""
    client.collectives.create_page.return_value = _page()
    client.webdav.write_file.return_value = {"status_code": 423, "message": "locked"}
    client.webdav.get_lock = AsyncMock()

    with pytest.raises(ToolError):
        await tools["collectives_create_page"](
            ctx=ctx,
            collective_id=4,
            parent_id=1,
            title="Release checklist",
            content="Hi",
        )
    client.webdav.get_lock.assert_not_awaited()
