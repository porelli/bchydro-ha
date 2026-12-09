"""How the integration identifies itself to BC Hydro (issue #12).

Every version up to 0.4.1 sent "https://github.com/porelli/bchydro-ha", and
since December 8 2026 BC Hydro resets every connection carrying it. The user
agent now names the integration and its version, the usual "product/version"
form, so that BC Hydro can tell releases apart.
"""
import errno
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import aiohttp
import pytest

from custom_components.bchydro.api import (
    BCHydroApiClient,
    BCHydroApiError,
    BCHydroConnectionError,
    BCHydroLoginBlockedError,
)
from custom_components.bchydro.const import USER_AGENT

MANIFEST = Path(__file__).parent.parent / "custom_components" / "bchydro" / "manifest.json"


def test_user_agent_is_name_and_manifest_version() -> None:
    version = json.loads(MANIFEST.read_text())["version"]
    assert USER_AGENT == f"bchydro-ha/{version}"


def _session_failing_with(error: Exception) -> MagicMock:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post.return_value.__aenter__.side_effect = error
    session.get.return_value.__aenter__.side_effect = error
    return session


async def test_login_sends_the_user_agent() -> None:
    session = _session_failing_with(aiohttp.ClientError("stop here"))
    client = BCHydroApiClient("a@example.com", "pw", session=session)

    with pytest.raises(BCHydroConnectionError):
        await client.authenticate()

    assert session.post.call_args.kwargs["headers"]["User-Agent"] == USER_AGENT


@pytest.mark.parametrize("login", ["password", "cookies"])
async def test_own_sessions_send_the_user_agent_on_every_request(login: str) -> None:
    session = _session_failing_with(aiohttp.ClientError("stop here"))
    client = BCHydroApiClient("a@example.com", "pw")
    with patch(
        "custom_components.bchydro.api.aiohttp.ClientSession", return_value=session
    ) as session_class, pytest.raises((BCHydroApiError, aiohttp.ClientError)):
        # (the cookie login lets aiohttp's own error through; its callers handle it)
        if login == "password":
            await client.authenticate()
        else:
            await client.authenticate_with_cookies({"JSESSIONID": "x"})

    assert session_class.call_args.kwargs["headers"] == {"User-Agent": USER_AGENT}


async def test_a_reset_login_is_reported_as_blocked_not_as_a_network_error() -> None:
    """Setup then says BC Hydro is refusing logins, not that it is unreachable."""
    reset = aiohttp.ClientOSError(errno.ECONNRESET, "Connection reset by peer")
    client = BCHydroApiClient("a@example.com", "pw", session=_session_failing_with(reset))

    with pytest.raises(BCHydroLoginBlockedError, match="reset the login connection"):
        await client.authenticate()


async def test_other_socket_errors_stay_network_errors() -> None:
    refused = aiohttp.ClientOSError(errno.ECONNREFUSED, "Connection refused")
    client = BCHydroApiClient("a@example.com", "pw", session=_session_failing_with(refused))

    with pytest.raises(BCHydroConnectionError) as caught:
        await client.authenticate()

    assert not isinstance(caught.value, BCHydroLoginBlockedError)
