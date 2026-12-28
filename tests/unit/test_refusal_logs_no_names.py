"""A refused tool call names the file for the model, never in the server log.

The MCP SDK logs the text of every refused tool call at INFO ("Tool %r
failed: %r"), and refusals name the user's paths, pages and titles. The
server's logging setup holds that logger at WARNING. Here the real setup is
applied (``get_uvicorn_logging_config`` through ``dictConfig``, as ``cli.run``
does) and tools are called over a real ``Client`` round trip: the made-up name
must be in the answer, in no log line, and the one "tool call <name> <outcome>"
line per call must still come.
"""

from __future__ import annotations

import logging
import logging.config
from typing import Any

import pytest
from mcp.client import Client
from nextcloud_client.webdav import FileTrashUnavailableError, MoveRefusedError

from nextcloud_mcp_server.config import (
    _DEFAULTS,
    LOGGING_CONFIG,
    _reload_config,
    set_override,
)
from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.observability.logging_config import (
    configure_component_loggers,
    get_uvicorn_logging_config,
)
from nextcloud_mcp_server.observability.metrics import instrument_call_tool_outcomes
from nextcloud_mcp_server.server.webdav import configure_webdav_tools
from tests.unit._nc34_answers import server_clock  # noqa: F401

pytestmark = pytest.mark.unit

NAME = "Geheime Übergabe"  # made up; must never show up in a log line
SWITCHES = ("MCP_DISABLE_DESTRUCTIVE_TOOLS", "MCP_ALLOW_FILE_TRASH")


@pytest.fixture
def real_logging():
    """Apply the server's own logging config; put everything back afterwards."""
    config = get_uvicorn_logging_config(log_format="text", log_level="INFO")
    names = {"", *config["loggers"], *LOGGING_CONFIG["loggers"], "mcp"}
    saved = {
        name: (
            logging.getLogger(name).level,
            list(logging.getLogger(name).handlers),
            logging.getLogger(name).propagate,
        )
        for name in names
    }

    def apply() -> None:
        logging.config.dictConfig(config)  # what cli.run applies before uvicorn

    yield apply
    for name, (level, handlers, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.handlers[:] = handlers
        logger.propagate = propagate


@pytest.fixture
def switch_on():
    for key in SWITCHES:
        set_override(key, True)
    _reload_config()
    yield
    for key in SWITCHES:
        set_override(key, _DEFAULTS[key.lower()])
    _reload_config()


def _server(mocker, webdav: Any) -> NextcloudMCPServer:
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_client",
        mocker.AsyncMock(return_value=mocker.MagicMock(webdav=webdav)),
    )
    mocker.patch(
        "nextcloud_mcp_server.server.webdav.get_excluded_file_paths",
        mocker.AsyncMock(return_value=set()),
    )
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=mocker.MagicMock(enable_login_flow=False),
    )
    mcp = NextcloudMCPServer("refusal-log-test")
    configure_webdav_tools(mcp)
    instrument_call_tool_outcomes(mcp)
    return mcp


async def _call(mcp, tool: str, arguments: dict[str, Any]) -> str:
    async with Client(mcp) as client:
        result = await client.call_tool(tool, arguments)
    return str(result.content) + str(result.structured_content or "")


async def test_the_server_logger_is_held_at_warning(real_logging):
    real_logging()

    sdk = logging.getLogger("mcp.server.mcpserver.server")

    assert sdk.getEffectiveLevel() == logging.WARNING
    assert not sdk.isEnabledFor(logging.INFO)
    assert sdk.isEnabledFor(logging.ERROR)  # unexpected exceptions still log


@pytest.mark.parametrize(
    "configure",
    [
        lambda: configure_component_loggers("INFO"),
        lambda: logging.config.dictConfig(LOGGING_CONFIG),
    ],
    ids=["component-loggers", "config-module-dict"],
)
async def test_the_other_setups_hold_it_at_warning_too(real_logging, configure):
    logging.getLogger("mcp.server.mcpserver.server").setLevel(logging.NOTSET)
    configure()

    assert (
        logging.getLogger("mcp.server.mcpserver.server").getEffectiveLevel()
        == logging.WARNING
    )


async def test_a_refused_trash_names_the_file_only_in_the_answer(
    mocker, capsys, real_logging, switch_on
):
    webdav = mocker.MagicMock()
    webdav.move_to_trash = mocker.AsyncMock(
        side_effect=FileTrashUnavailableError(
            f"{NAME + '/plan.md'!r} is the root of a share or a collective"
        )
    )
    mcp = _server(mocker, webdav)
    real_logging()

    answer = await _call(mcp, "nc_webdav_move_to_trash", {"path": f"{NAME}/plan.md"})

    log = capsys.readouterr().out
    assert NAME in answer
    assert NAME not in log, log
    assert "tool call nc_webdav_move_to_trash tool_error" in log, log


async def test_a_refused_move_names_the_file_only_in_the_answer(
    mocker, capsys, real_logging, switch_on
):
    webdav = mocker.MagicMock()
    webdav.guarded_move = mocker.AsyncMock(
        side_effect=MoveRefusedError(
            f"something already exists at {NAME + '/b.md'!r}. Choose a free "
            "destination."
        )
    )
    mcp = _server(mocker, webdav)
    real_logging()

    answer = await _call(
        mcp,
        "nc_webdav_move_resource",
        {"source_path": f"{NAME}/a.md", "destination_path": f"{NAME}/b.md"},
    )

    log = capsys.readouterr().out
    assert NAME in answer
    assert NAME not in log, log
    assert "tool call nc_webdav_move_resource tool_error" in log, log


async def test_a_successful_call_still_logs_its_line(
    mocker, capsys, real_logging, switch_on
):
    webdav = mocker.MagicMock()
    webdav.guarded_move = mocker.AsyncMock(
        return_value={
            "status_code": 201,
            "source_path": f"{NAME}/a.md",
            "destination_path": f"{NAME}/c.md",
        }
    )
    mcp = _server(mocker, webdav)
    real_logging()

    await _call(
        mcp,
        "nc_webdav_move_resource",
        {"source_path": f"{NAME}/a.md", "destination_path": f"{NAME}/c.md"},
    )

    log = capsys.readouterr().out
    assert "tool call nc_webdav_move_resource success" in log, log
    assert NAME not in log, log


# --- the shared transport's retry and failure lines ---------------------------


def _webdav_over(handler) -> Any:
    import httpx2
    from nextcloud_client.webdav import WebDAVClient

    http = httpx2.AsyncClient(
        base_url="http://nc", transport=httpx2.MockTransport(handler)
    )
    return WebDAVClient(http, "dot")


@pytest.mark.parametrize(
    "answer",
    ["409", "503", "423", "429", "timeout"],
)
async def test_the_transport_logs_no_path(mocker, caplog, answer):
    import httpx2

    mocker.patch("nextcloud_client.base.anyio.sleep", mocker.AsyncMock())
    mocker.patch(
        "nextcloud_client.base._monotonic", side_effect=iter(range(0, 10**6, 1))
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        if answer == "timeout":
            raise httpx2.ConnectTimeout("slow", request=request)
        return httpx2.Response(int(answer))

    client = _webdav_over(handler)
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.INFO, logger="httpx2")  # the server holds it at WARNING

    with pytest.raises(Exception):  # noqa: B017 -- any failure; the log is the point
        await client._make_request("PUT", f"/remote.php/dav/files/dot/{NAME}/x.md")

    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    lines = [line for line in lines if not line.startswith("HTTP Request:")]
    assert lines, "the failure should be logged"
    assert not [line for line in lines if NAME in line or "%C3%9C" in line], lines


async def test_failed_principal_discovery_logs_no_url(mocker, caplog):
    import httpx2

    client = _webdav_over(lambda request: httpx2.Response(500))
    mocker.patch("nextcloud_client.base.anyio.sleep", mocker.AsyncMock())
    caplog.set_level(logging.WARNING)

    await client._ensure_principal_id()

    assert "remote.php" not in caplog.text, caplog.text
