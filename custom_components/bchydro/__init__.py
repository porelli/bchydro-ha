"""The BC Hydro integration."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from .api import (
    BCHydroApiClient,
    BCHydroApiError,
    BCHydroAuthError,
    BCHydroLoginBlockedError,
)
from .const import (
    APPLIED_HOME_TIME_ZONE,
    CONF_HOME_TIME_ZONE,
    CONF_USER_AGENT,
    DOMAIN,
    HOME_TIME_ZONES,
    HOME_TZ_ALBERTA,
    HOME_TZ_BC,
    KEEPALIVE_INTERVAL_MINUTES,
    PERMANENT_UTC_OFFSET_HOURS,
    STALE_TIME_ZONE_DATA_ISSUE,
)
from .coordinator import (
    ARRIVALS_STORAGE_VERSION,
    FAILURE_STORAGE_VERSION,
    BCHydroDataUpdateCoordinator,
    arrivals_storage_key,
    failure_storage_key,
)
from .statistics import async_shift_statistics

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]

type BCHydroConfigEntry = ConfigEntry[BCHydroDataUpdateCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: BCHydroConfigEntry) -> bool:
    """Set up BC Hydro from a config entry."""
    async_check_time_zone_data(hass)
    username: str = entry.data[CONF_USERNAME]
    password: str = entry.data[CONF_PASSWORD]
    # Set when the login holds several accounts (see the config flow)
    account_id: str | None = entry.data.get("account_id")

    # Note: BC Hydro requires its own session with dedicated cookie jar
    # due to complex SSO authentication with multiple redirects.
    # Using HA's shared session would cause cookie conflicts.
    home = entry.options.get(CONF_HOME_TIME_ZONE, HOME_TZ_BC)
    client = BCHydroApiClient(
        username=username,
        password=password,
        account_id=account_id,
        # BC Hydro's labels are right for homes on BC time; only relabel others
        home_hours_ahead_of_bc=hours_ahead_of_bc(home),
        user_agent=entry.options.get(CONF_USER_AGENT),
    )

    try:
        _LOGGER.debug("async_setup_entry: authenticating during integration setup")
        blocked: BCHydroLoginBlockedError | None = None
        try:
            await client.authenticate()
        except BCHydroLoginBlockedError as err:
            # Set up anyway and wait for the schedule: failing setup would make
            # Home Assistant retry the login every few minutes (#12)
            _LOGGER.warning(
                "BC Hydro turned the login for %s away; checking again on schedule: %s",
                username,
                err,
            )
            blocked = err
        else:
            new_cookies = client.get_cookies()
            hass.config_entries.async_update_entry(
                entry,
                # Keep everything else (notably the selected account) intact
                data={**entry.data, "cookies": new_cookies},
            )

        coordinator = BCHydroDataUpdateCoordinator(hass, client, entry)
        await coordinator.async_load_arrivals()
        await coordinator.async_load_failure_state()
        await _async_apply_home_time_zone(hass, entry, coordinator, home)
        if blocked is None:
            await coordinator.async_config_entry_first_refresh()
        else:
            coordinator.async_start_login_blocked(blocked)

        if not account_id:
            # Entries created before accounts could be told apart don't record
            # which one they follow. Remember it now, so that adding another
            # account of the same login can leave this one out of the choices.
            followed = (coordinator.data or {}).get("profile", {}).get("evpAccountId")
            if followed:
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "account_id": followed}
                )

    except BCHydroAuthError as err:
        _LOGGER.error("Authentication failed for %s: %s", username, err)
        raise ConfigEntryAuthFailed from err
    except ConfigEntryAuthFailed:
        raise
    except BCHydroApiError as err:
        _LOGGER.error("API error during setup for %s: %s", username, err)
        raise ConfigEntryNotReady from err
    except Exception as err:
        _LOGGER.exception("Unexpected error setting up BC Hydro for %s", username)
        raise ConfigEntryNotReady from err

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    if coordinator.wants_keepalive:
        # Only when refreshes come faster than a login expires; on the daily
        # schedule every check signs in afresh anyway.
        async def _keep_alive(_now: datetime) -> None:
            await client.keep_alive()

        entry.async_on_unload(
            async_track_time_interval(
                hass,
                _keep_alive,
                timedelta(minutes=KEEPALIVE_INTERVAL_MINUTES),
            )
        )

    _LOGGER.info("Successfully set up BC Hydro integration for %s", username)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BCHydroConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        coordinator = entry.runtime_data
        await coordinator.client.close()
        _LOGGER.info("Unloaded BC Hydro integration")

    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: BCHydroConfigEntry) -> None:
    """Reload config entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)



def winter_offsets() -> dict[str, timedelta]:
    """The UTC offset this system's time zone data gives each home zone in winter.

    December 2026 is after BC and Alberta stopped changing clocks, so current
    data gives UTC-7 and UTC-6; data from before March 2026 still gives the old
    standard time, an hour earlier.
    """
    winter = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    return {
        home: ZoneInfo(zone).utcoffset(winter) or timedelta(0)
        for home, zone in HOME_TIME_ZONES.items()
    }


def async_check_time_zone_data(hass: HomeAssistant) -> None:
    """Warn in Repairs while the time zone data predates BC's March 2026 change.

    With such data the daily figures (in either zone) land an hour off; the
    hourly readings do not use it. The issue clears once the data is current
    and the integration is set up again.
    """
    found = winter_offsets()
    if all(
        found[home] == timedelta(hours=hours)
        for home, hours in PERMANENT_UTC_OFFSET_HOURS.items()
    ):
        ir.async_delete_issue(hass, DOMAIN, STALE_TIME_ZONE_DATA_ISSUE)
        return

    def utc(offset: timedelta) -> str:
        return timezone(offset).tzname(None)  # "UTC-08:00"

    _LOGGER.warning(
        "This system's time zone data predates BC's change to permanent UTC-7 "
        "(March 2026): it gives BC %s and Alberta %s for December 2026. Daily "
        "figures will be an hour off until it is updated",
        utc(found[HOME_TZ_BC]),
        utc(found[HOME_TZ_ALBERTA]),
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        STALE_TIME_ZONE_DATA_ISSUE,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=STALE_TIME_ZONE_DATA_ISSUE,
        translation_placeholders={
            "bc_offset": utc(found[HOME_TZ_BC]),
            "alberta_offset": utc(found[HOME_TZ_ALBERTA]),
        },
    )


def home_time_zone_shift(applied: str, wanted: str) -> timedelta:
    """How far recorded hours move when the home's time zone changes.

    A reading BC Hydro labels with clock time T was recorded at T in the old
    zone and belongs at T in the new one. Both zones keep a fixed offset since
    March 2026, so this does not depend on this system's time zone data.
    """
    return timedelta(hours=hours_ahead_of_bc(applied) - hours_ahead_of_bc(wanted))


def hours_ahead_of_bc(home: str) -> int:
    """How far the home's clock runs ahead of BC's (always 1 for Alberta)."""
    return PERMANENT_UTC_OFFSET_HOURS[home] - PERMANENT_UTC_OFFSET_HOURS[HOME_TZ_BC]


async def _async_apply_home_time_zone(
    hass: HomeAssistant,
    entry: BCHydroConfigEntry,
    coordinator: BCHydroDataUpdateCoordinator,
    wanted: str,
) -> None:
    """Move recorded history once when the home's time zone setting changed."""
    applied = entry.data.get(APPLIED_HOME_TIME_ZONE, HOME_TZ_BC)
    if applied == wanted:
        return
    await async_shift_statistics(
        hass, coordinator.statistics, home_time_zone_shift(applied, wanted)
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, APPLIED_HOME_TIME_ZONE: wanted}
    )


async def async_remove_entry(hass: HomeAssistant, entry: BCHydroConfigEntry) -> None:
    """Delete the arrival history and outage state kept for a removed entry."""
    await Store(hass, ARRIVALS_STORAGE_VERSION, arrivals_storage_key(entry.entry_id)).async_remove()
    await Store(hass, FAILURE_STORAGE_VERSION, failure_storage_key(entry.entry_id)).async_remove()
