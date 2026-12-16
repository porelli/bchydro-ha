"""How the integration identifies itself to BC Hydro (issues #12 and #15).

Every version up to 0.4.1 sent "https://github.com/porelli/bchydro-ha", and
since December 8 2026 BC Hydro resets every connection carrying it. The user
agent now names the integration and its version, the usual "product/version"
form, so that BC Hydro can tell releases apart. Since December 16 BC Hydro
resets that one too; the user agent can now be set in the setup form and under
Configure. The default stays bchydro-ha/<version>.
"""
import errno
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.bchydro.api import (
    BCHydroApiClient,
    BCHydroApiError,
    BCHydroConnectionError,
    BCHydroLoginBlockedError,
    is_valid_user_agent,
    resolve_user_agent,
)
from custom_components.bchydro.const import DOMAIN, USER_AGENT
from tests.conftest import create_config_entry

CUSTOM = "my-home-energy/2.1"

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


# --- a custom user agent -------------------------------------------------------


@pytest.mark.parametrize(
    ("custom", "sent"),
    [
        (None, USER_AGENT),
        ("", USER_AGENT),
        ("   ", USER_AGENT),
        (f"  {CUSTOM} ", CUSTOM),
        # A line break would smuggle in headers of its own
        (f"{CUSTOM}\r\nX-Other: 1", USER_AGENT),
        ("é" * 3, USER_AGENT),
        ("x" * 257, USER_AGENT),
        ("x" * 256, "x" * 256),
    ],
)
def test_the_custom_user_agent_or_the_default(custom, sent) -> None:
    assert resolve_user_agent(custom) == sent


def test_valid_user_agents() -> None:
    assert is_valid_user_agent(CUSTOM)
    assert not is_valid_user_agent("")
    assert not is_valid_user_agent("tab\there")


@pytest.mark.parametrize("login", ["password", "cookies"])
async def test_a_custom_user_agent_is_sent_on_every_request(login: str) -> None:
    session = _session_failing_with(aiohttp.ClientError("stop here"))
    client = BCHydroApiClient("a@example.com", "pw", user_agent=CUSTOM)
    with patch(
        "custom_components.bchydro.api.aiohttp.ClientSession", return_value=session
    ) as session_class, pytest.raises((BCHydroApiError, aiohttp.ClientError)):
        if login == "password":
            await client.authenticate()
        else:
            await client.authenticate_with_cookies({"JSESSIONID": "x"})

    assert session_class.call_args.kwargs["headers"] == {"User-Agent": CUSTOM}
    if login == "password":
        assert session.post.call_args.kwargs["headers"]["User-Agent"] == CUSTOM
    else:
        assert session.get.call_args.kwargs["headers"]["User-Agent"] == CUSTOM


def _flow_client() -> AsyncMock:
    client = AsyncMock()
    client.authenticate = AsyncMock(return_value=True)
    client.get_cookies = MagicMock(return_value={"JSESSIONID": "x"})
    client.get_accounts = AsyncMock(return_value=[])
    return client


@pytest.mark.usefixtures("skip_setup")
async def test_setup_form_logs_in_with_the_custom_user_agent_and_keeps_it(
    hass: HomeAssistant,
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(
        "custom_components.bchydro.config_flow.BCHydroApiClient", return_value=_flow_client()
    ) as api_class:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "a@example.com", CONF_PASSWORD: "pw", "user_agent": f" {CUSTOM} "},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert api_class.call_args.kwargs["user_agent"] == CUSTOM
    assert result["options"] == {"user_agent": CUSTOM}
    assert "user_agent" not in result["data"]


@pytest.mark.usefixtures("skip_setup")
async def test_setup_form_without_a_user_agent_stores_none(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(
        "custom_components.bchydro.config_flow.BCHydroApiClient", return_value=_flow_client()
    ) as api_class:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: "a@example.com", CONF_PASSWORD: "pw"}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert api_class.call_args.kwargs["user_agent"] == ""  # the client's default
    assert result["options"] == {}


async def test_setup_form_rejects_an_invalid_user_agent_without_logging_in(
    hass: HomeAssistant,
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch("custom_components.bchydro.config_flow.BCHydroApiClient") as api_class:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "a@example.com", CONF_PASSWORD: "pw", "user_agent": "a\nb"},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"user_agent": "invalid_user_agent"}
    api_class.assert_not_called()
    # What was typed is kept, except the password
    suggested = {
        str(key): (key.description or {}).get("suggested_value")
        for key in result["data_schema"].schema
    }
    assert suggested[CONF_USERNAME] == "a@example.com"
    assert suggested["user_agent"] == "a\nb"
    assert suggested[CONF_PASSWORD] is None


@pytest.mark.usefixtures("skip_setup")
async def test_the_account_step_keeps_the_custom_user_agent(hass: HomeAssistant) -> None:
    client = _flow_client()
    client.get_accounts = AsyncMock(
        return_value=[
            {"accountId": "A1", "accountNumber": "0001", "accountDesc": "ONE"},
            {"accountId": "B2", "accountNumber": "0002", "accountDesc": "TWO"},
        ]
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch("custom_components.bchydro.config_flow.BCHydroApiClient", return_value=client):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "a@example.com", CONF_PASSWORD: "pw", "user_agent": CUSTOM},
        )
        assert result["step_id"] == "account"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"account_id": "B2"}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {"user_agent": CUSTOM}


@pytest.mark.usefixtures("skip_setup")
async def test_reauth_logs_in_with_the_entrys_user_agent(
    hass: HomeAssistant, mock_config_entry_data
) -> None:
    entry = create_config_entry(
        title="BC Hydro (a@example.com)",
        data=mock_config_entry_data,
        options={"user_agent": CUSTOM},
    )
    await hass.config_entries.async_add(entry)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    with patch(
        "custom_components.bchydro.config_flow.BCHydroApiClient", return_value=_flow_client()
    ) as api_class:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "new"}
        )

    assert result["reason"] == "reauth_successful"
    assert api_class.call_args.kwargs["user_agent"] == CUSTOM
    assert entry.options == {"user_agent": CUSTOM}


async def _configure(hass: HomeAssistant, entry, first: dict):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"update_mode": "daily", "historical_days": "7", "home_time_zone": "bc", **first},
    )
    if result["step_id"] != "daily":
        return result
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"daily_check_time": "08:00:00", "daily_retry_minutes": "60"}
    )


@pytest.mark.usefixtures("skip_setup")
async def test_configure_sets_and_clears_the_user_agent(
    hass: HomeAssistant, mock_config_entry
) -> None:
    await hass.config_entries.async_add(mock_config_entry)

    result = await _configure(hass, mock_config_entry, {"user_agent": f"{CUSTOM} "})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_config_entry.options["user_agent"] == CUSTOM

    # Shown as it is, so it can be edited or cleared
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    field = next(k for k in result["data_schema"].schema if str(k) == "user_agent")
    assert field.description == {"suggested_value": CUSTOM}
    hass.config_entries.options.async_abort(result["flow_id"])

    result = await _configure(hass, mock_config_entry, {})  # cleared
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "user_agent" not in mock_config_entry.options


@pytest.mark.usefixtures("skip_setup")
async def test_configure_rejects_an_invalid_user_agent(
    hass: HomeAssistant, mock_config_entry
) -> None:
    await hass.config_entries.async_add(mock_config_entry)

    result = await _configure(hass, mock_config_entry, {"user_agent": "a\r\nb"})

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["errors"] == {"user_agent": "invalid_user_agent"}
    assert "user_agent" not in mock_config_entry.options


async def test_setup_and_diagnostics_use_the_configured_user_agent(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    from custom_components.bchydro.diagnostics import async_get_config_entry_diagnostics

    entry = create_config_entry(
        title="BC Hydro (a@example.com)",
        data=mock_config_entry_data,
        options={"user_agent": CUSTOM},
    )
    with patch("custom_components.bchydro.BCHydroApiClient") as api_class, patch(
        "custom_components.bchydro.coordinator.BCHydroDataUpdateCoordinator.async_config_entry_first_refresh",
        AsyncMock(),
    ), patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", AsyncMock()
    ):
        api_class.return_value = _flow_client()
        api_class.return_value.user_agent = CUSTOM
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()

    assert api_class.call_args.kwargs["user_agent"] == CUSTOM
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["coordinator"]["user_agent"] == CUSTOM
