"""Config flow for BC Hydro integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TimeSelector,
)
from homeassistant.util import slugify

from .api import (
    BCHydroApiClient,
    BCHydroApiError,
    BCHydroAuthError,
    BCHydroLoginBlockedError,
    is_valid_user_agent,
)
from .const import (
    CONF_DAILY_CHECK_TIME,
    CONF_DAILY_RETRY,
    CONF_HOME_TIME_ZONE,
    CONF_USER_AGENT,
    HOME_TZ_ALBERTA,
    HOME_TZ_BC,
    CONF_UPDATE_INTERVAL,
    CONF_UPDATE_MODE,
    DEFAULT_DAILY_CHECK_TIME,
    DOMAIN,
    UPDATE_MODE_DAILY,
    UPDATE_MODE_INTERVAL,
)
from .coordinator import BCHydroDataUpdateCoordinator, resolve_update_mode
from .schedule import DEFAULT_RETRY_MINUTES, RETRY_CHOICES_MINUTES

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        # Empty: identify as bchydro-ha/<version>
        vol.Optional(CONF_USER_AGENT): cv.string,
    }
)

HISTORICAL_DAYS_CHOICES = (7, 14, 30, 60, 90)

CONF_ACCOUNT_ID = "account_id"
CONF_ACCOUNT_NAME = "account_name"
#: Distinguishes the statistics of accounts configured alongside each other.
CONF_STATISTIC_SUFFIX = "statistic_suffix"
CONF_ACCOUNT_LABEL = "account_label"


async def validate_auth(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input allows us to connect.

    Data has the keys from STEP_USER_DATA_SCHEMA with values provided by the user.
    """
    client = BCHydroApiClient(
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        account_id=data.get(CONF_ACCOUNT_ID),
        user_agent=data.get(CONF_USER_AGENT),
    )

    try:
        # Try to authenticate with username and password
        await client.authenticate()

        # Get cookies for storage
        cookies = client.get_cookies()

        # A login can hold several accounts (a previous address, a second
        # service, shared access); the user has to tell us which one to follow.
        try:
            accounts = await client.get_accounts()
        except BCHydroApiError as err:
            _LOGGER.debug("Could not list BC Hydro accounts: %s", err)
            accounts = []

        return {
            "title": f"BC Hydro ({data[CONF_USERNAME]})",
            "username": data[CONF_USERNAME],
            "cookies": cookies,
            "accounts": accounts,
        }
    finally:
        await client.close()


def clean_user_agent(user_input: dict[str, Any]) -> str | None:
    """The custom user agent entered ("" for none), or None if it is not valid."""
    value = str(user_input.get(CONF_USER_AGENT) or "").strip()
    if value and not is_valid_user_agent(value):
        return None
    return value


def user_agent_options(user_agent: str) -> dict[str, Any]:
    """Options to create an entry with: the custom user agent, if one was set."""
    return {CONF_USER_AGENT: user_agent} if user_agent else {}


class BCHydroConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for BC Hydro."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._username: str | None = None
        self._password: str | None = None
        self._cookies: dict[str, str] | None = None
        self._user_agent = ""
        self._accounts: list[dict[str, Any]] = []
        self._reauth_entry: config_entries.ConfigEntry | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        user_agent = None if user_input is None else clean_user_agent(user_input)
        if user_input is not None and user_agent is None:
            errors[CONF_USER_AGENT] = "invalid_user_agent"
        elif user_input is not None and user_agent is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            self._user_agent = user_agent

            try:
                info = await validate_auth(
                    self.hass, {**user_input, CONF_USER_AGENT: user_agent}
                )

                self._cookies = info["cookies"]
                self._accounts = info["accounts"]

                if len(self._accounts) > 1:
                    # Let the user say which account to follow; picking one for
                    # them would silently track the wrong meter. The account step
                    # claims a per-account unique id, so the remaining accounts of
                    # this login can be added afterwards too.
                    return await self.async_step_account()

                await self.async_set_unique_id(self._username)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=info["title"],
                    data={
                        CONF_USERNAME: self._username,
                        CONF_PASSWORD: self._password,
                        "cookies": info["cookies"],
                    },
                    options=user_agent_options(user_agent),
                )
            except BCHydroAuthError as err:
                errors["base"] = "invalid_auth"
                _LOGGER.error("Authentication failed: %s", err)
            except AbortFlow:
                raise
            except BCHydroLoginBlockedError as err:
                _LOGGER.error("BC Hydro turned the login away: %s", err)
                errors["base"] = "captcha_required"
            except BCHydroApiError as err:
                # Transient problem (network, timeout, BC Hydro unavailable) - the
                # credentials may well be fine, so don't blame them.
                _LOGGER.error("Could not reach BC Hydro: %s", err)
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_DATA_SCHEMA,
                {k: v for k, v in (user_input or {}).items() if k != CONF_PASSWORD},
            ),
            errors=errors,
        )

    async def async_step_account(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask which account to follow, and what to call it.

        Several accounts of the same login can be configured side by side: each
        one gets its own entry, its own device and its own statistics.
        """
        errors: dict[str, str] = {}
        available = self._unconfigured_accounts()

        if not available:
            return self.async_abort(reason="all_accounts_configured")

        if user_input is not None:
            account_id = user_input[CONF_ACCOUNT_ID]
            name = (user_input.get(CONF_ACCOUNT_NAME) or "").strip()
            suffix = self._statistic_suffix(account_id, name)

            if suffix is None:
                errors[CONF_ACCOUNT_NAME] = "name_in_use"
            else:
                label = self._account_label(account_id)
                await self.async_set_unique_id(f"{self._username}:{account_id}")
                self._abort_if_unique_id_configured()

                data = {
                    CONF_USERNAME: self._username,
                    CONF_PASSWORD: self._password,
                    "cookies": self._cookies,
                    CONF_ACCOUNT_ID: account_id,
                    CONF_ACCOUNT_LABEL: label,
                    CONF_STATISTIC_SUFFIX: suffix,
                }
                if name:
                    data[CONF_ACCOUNT_NAME] = name

                return self.async_create_entry(
                    title=f"BC Hydro ({name or label})",
                    data=data,
                    options=user_agent_options(self._user_agent),
                )

        default_name = ""
        if len(available) == 1:
            default_name = self._account_number(available[0])

        return self.async_show_form(
            step_id="account",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ACCOUNT_ID): vol.In(
                        {
                            str(account["accountId"]): self._account_label(
                                str(account["accountId"])
                            )
                            for account in available
                        }
                    ),
                    vol.Optional(CONF_ACCOUNT_NAME, default=default_name): cv.string,
                }
            ),
            errors=errors,
            description_placeholders={"username": self._username or ""},
        )

    def _unconfigured_accounts(self) -> list[dict[str, Any]]:
        """Return the accounts of this login that are not set up yet."""
        configured = {
            entry.data.get(CONF_ACCOUNT_ID)
            for entry in self._async_current_entries()
            if entry.data.get(CONF_USERNAME) == self._username
        }
        return [
            account
            for account in self._accounts
            if account.get("accountId") and account["accountId"] not in configured
        ]

    def _statistic_suffix(self, account_id: str, name: str) -> str | None:
        """Work out which statistics this account should write to.

        The first BC Hydro account in the system keeps the original statistic ids
        so existing history and Energy dashboard settings keep resolving. Any
        further account gets its own, derived from the name the user gave it.

        Returns:
            The suffix, or None if it would collide with another account's.
        """
        if not self._async_current_entries():
            return ""

        slug = (
            slugify(name)
            or slugify(self._account_number(self._find_account(account_id)))
            or "account"
        )
        taken = {
            entry.data.get(CONF_STATISTIC_SUFFIX)
            for entry in self._async_current_entries()
        }
        if slug in taken:
            return None
        return slug

    def _find_account(self, account_id: str) -> dict[str, Any]:
        """The listed account with this id ({} if unknown)."""
        return next(
            (a for a in self._accounts if str(a.get("accountId")) == account_id), {}
        )

    @staticmethod
    def _account_number(account: dict[str, Any]) -> str:
        """Return an account's number without its leading zeros."""
        return str(account.get("accountNumber", "")).lstrip("0")

    def _account_label(self, account_id: str) -> str:
        """Describe an account the way the BC Hydro account picker does."""
        account = self._find_account(account_id)
        description = account.get("accountDesc") or ""
        return f"{self._account_number(account)} - {description}".strip(" -") or account_id

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Handle reauthentication flow."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        if self._reauth_entry is None:
            # Removed while the request was pending: nothing to update
            return self.async_abort(reason="reauth_entry_missing")
        self._username = self._reauth_entry.data[CONF_USERNAME]
        self._password = self._reauth_entry.data.get(CONF_PASSWORD)

        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reauth confirmation."""
        errors: dict[str, str] = {}
        entry = self._reauth_entry
        assert entry is not None  # async_step_reauth aborts without one

        if user_input is not None:
            self._username = user_input.get(CONF_USERNAME, self._username)
            self._password = user_input[CONF_PASSWORD]

            account_id = entry.data.get(CONF_ACCOUNT_ID)

            try:
                info = await validate_auth(
                    self.hass,
                    {
                        CONF_USERNAME: self._username,
                        CONF_PASSWORD: self._password,
                        CONF_ACCOUNT_ID: account_id,
                        CONF_USER_AGENT: entry.options.get(CONF_USER_AGENT),
                    },
                )

                data = {
                    CONF_USERNAME: self._username,
                    CONF_PASSWORD: self._password,
                    "cookies": info["cookies"],
                }
                if account_id:
                    # Keep following the account the user originally picked
                    data[CONF_ACCOUNT_ID] = account_id
                self.hass.config_entries.async_update_entry(entry, data=data)
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

            except BCHydroAuthError:
                errors["base"] = "invalid_auth"
            except BCHydroLoginBlockedError as err:
                _LOGGER.error("BC Hydro turned the login away during reauth: %s", err)
                errors["base"] = "captcha_required"
            except BCHydroApiError as err:
                # See async_step_user: a transient failure is not a bad password.
                _LOGGER.error("Could not reach BC Hydro during reauth: %s", err)
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception during reauth")
                errors["base"] = "unknown"

        reauth_schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=self._username): cv.string,
                vol.Required(CONF_PASSWORD): cv.string,
            }
        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=reauth_schema,
            errors=errors,
            description_placeholders={
                "username": self._username or "",
            },
        )

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return BCHydroOptionsFlowHandler(config_entry)


class BCHydroOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options flow for BC Hydro."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        super().__init__()
        self._config_entry = config_entry
        self._pending: dict[str, Any] = {}

    @property
    def config_entry(self) -> config_entries.ConfigEntry:
        """Return config entry."""
        return self._config_entry

    def _arrival_placeholders(self) -> dict[str, str]:
        """When data has been arriving for this account, if it is loaded."""
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if isinstance(coordinator, BCHydroDataUpdateCoordinator):
            return coordinator.arrival_placeholders()
        return {
            "arrival_typical": "—",
            "arrival_earliest": "—",
            "arrival_latest": "—",
            "arrival_days": "0",
            "arrival_untimed_days": "0",
            "arrival_ready_by": "—",
        }

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: how to schedule updates, how much history, and the rest."""
        options = self.config_entry.options
        errors: dict[str, str] = {}
        user_agent = None if user_input is None else clean_user_agent(user_input)
        if user_input is not None and user_agent is None:
            errors[CONF_USER_AGENT] = "invalid_user_agent"
        elif user_input is not None and user_agent is not None:
            self._pending = {
                CONF_UPDATE_MODE: user_input[CONF_UPDATE_MODE],
                # The choices are offered as strings (see below), store a number.
                "historical_days": int(user_input["historical_days"]),
                CONF_HOME_TIME_ZONE: user_input[CONF_HOME_TIME_ZONE],
                # "" (cleared) goes back to the default
                CONF_USER_AGENT: user_agent,
            }
            if user_input[CONF_UPDATE_MODE] == UPDATE_MODE_INTERVAL:
                return await self.async_step_interval()
            return await self.async_step_daily()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_UPDATE_MODE, default=resolve_update_mode(dict(options))
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[UPDATE_MODE_DAILY, UPDATE_MODE_INTERVAL],
                        translation_key=CONF_UPDATE_MODE,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Optional(
                    "historical_days",
                    # Offer the choices as strings: Home Assistant renders a select
                    # of numbers with nothing pre-selected, which reads as "no
                    # history configured" even though a default is in effect.
                    default=str(options.get("historical_days", 7)),
                ): vol.In([str(days) for days in HISTORICAL_DAYS_CHOICES]),
                vol.Required(
                    CONF_HOME_TIME_ZONE,
                    default=options.get(CONF_HOME_TIME_ZONE, HOME_TZ_BC),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[HOME_TZ_BC, HOME_TZ_ALBERTA],
                        translation_key=CONF_HOME_TIME_ZONE,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                # Suggested, not a default, so that clearing it really clears it
                vol.Optional(
                    CONF_USER_AGENT,
                    description={"suggested_value": options.get(CONF_USER_AGENT, "")},
                ): cv.string,
            }
        )
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)

    async def async_step_daily(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2 (daily schedule): when to start checking each day."""
        options = self.config_entry.options
        if user_input is not None:
            return self._save(
                {
                    CONF_DAILY_CHECK_TIME: user_input[CONF_DAILY_CHECK_TIME],
                    # Offered as strings (a select), stored as minutes
                    CONF_DAILY_RETRY: int(user_input[CONF_DAILY_RETRY]),
                }
            )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_DAILY_CHECK_TIME,
                    default=options.get(CONF_DAILY_CHECK_TIME, DEFAULT_DAILY_CHECK_TIME),
                ): TimeSelector(),
                vol.Required(
                    CONF_DAILY_RETRY,
                    default=str(options.get(CONF_DAILY_RETRY, DEFAULT_RETRY_MINUTES)),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[str(m) for m in RETRY_CHOICES_MINUTES],
                        translation_key=CONF_DAILY_RETRY,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="daily",
            data_schema=schema,
            description_placeholders=self._arrival_placeholders(),
        )

    async def async_step_interval(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2 (fixed interval): how often to poll."""
        if user_input is not None:
            return self._save({CONF_UPDATE_INTERVAL: user_input[CONF_UPDATE_INTERVAL]})

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_UPDATE_INTERVAL,
                    default=self.config_entry.options.get(CONF_UPDATE_INTERVAL, 60),
                ): vol.All(vol.Coerce(int), vol.Range(min=30, max=1440)),
            }
        )
        return self.async_show_form(step_id="interval", data_schema=schema)

    def _save(self, step_options: dict[str, Any]) -> ConfigFlowResult:
        """Store the options, keeping the other schedule's setting for later."""
        options = {**self.config_entry.options, **self._pending, **step_options}
        if not options.get(CONF_USER_AGENT):
            # Cleared or never set: the default, so nothing to store
            options.pop(CONF_USER_AGENT, None)
        return self.async_create_entry(title="", data=options)
