"""MCP_HTTP_KEEP_ALIVE_TIMEOUT reaches uvicorn as a whole number of seconds."""

from __future__ import annotations

import click
import pytest

from nextcloud_mcp_server.cli import keep_alive_timeout
from nextcloud_mcp_server.config import _DEFAULTS, _reload_config, set_override

pytestmark = pytest.mark.unit

_KEY = "MCP_HTTP_KEEP_ALIVE_TIMEOUT"


@pytest.fixture
def timeout():
    def _apply(value) -> None:
        set_override(_KEY, value)
        _reload_config()

    yield _apply
    set_override(_KEY, _DEFAULTS[_KEY.lower()])
    _reload_config()


def test_default_is_uvicorns_five_seconds(timeout):
    timeout(_DEFAULTS[_KEY.lower()])

    assert keep_alive_timeout() == 5


@pytest.mark.parametrize(("value", "seconds"), [(75, 75), ("75", 75), (" 30 ", 30)])
def test_whole_seconds_are_accepted(timeout, value, seconds):
    timeout(value)

    assert keep_alive_timeout() == seconds


@pytest.mark.parametrize("value", ["0", "-1", "soon", "7.5"])
def test_other_values_stop_start_up(timeout, value):
    timeout(value)

    with pytest.raises(click.ClickException, match=_KEY):
        keep_alive_timeout()
