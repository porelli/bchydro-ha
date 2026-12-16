"""Diagnostics support for BC Hydro."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import (
    APPLIED_HOME_TIME_ZONE,
    BC_TIME_ZONE,
    CONF_HOME_TIME_ZONE,
    DOMAIN,
    HOME_TZ_BC,
)

TO_REDACT = {
    CONF_USERNAME,
    CONF_PASSWORD,
    "cookies",
    "haprd1",
    "uid",
    "JSESSIONID",
    "bchydroparam",
    "evpAccountId",
    "evpAccount",
    "evpSlid",
    "evpProfileId",
    "evpCsrId",
    "account_id",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data if coordinator.data else {}
    consumption = data.get("consumption", {})
    hourly = consumption.get("hourly_consumption", [])
    # BC Hydro pads the data with INVALID hours after the newest reading
    real = [i for i, point in enumerate(hourly) if point.get("quality") == "ACTUAL"]
    newest = real[-1] + 1 if real else 0
    next_check = getattr(coordinator, "next_check", None)
    failing_since = getattr(coordinator, "failing_since", None)
    user_agent = getattr(getattr(coordinator, "client", None), "user_agent", None)

    diagnostics_data: dict[str, Any] = {
        "entry": {
            "title": entry.title,
            "domain": entry.domain,
            "version": entry.version,
            "entry_id": entry.entry_id,
        },
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "last_update_success_time": (
                coordinator.last_update_success_time.isoformat()
                if coordinator.last_update_success_time
                else None
            ),
            "update_interval": str(coordinator.update_interval),
            # Which days "yesterday" covers depends on these (issue #6)
            "home_assistant_time_zone": str(hass.config.time_zone),
            "bc_time_zone": BC_TIME_ZONE,
            "update_mode": str(getattr(coordinator, "update_mode", None)),
            "home_time_zone": entry.options.get(CONF_HOME_TIME_ZONE, HOME_TZ_BC),
            "applied_home_time_zone": entry.data.get(APPLIED_HOME_TIME_ZONE, HOME_TZ_BC),
            "next_check": next_check.isoformat() if isinstance(next_check, datetime) else None,
            "last_check_incomplete": bool(getattr(coordinator, "_check_incomplete", False)),
            "failing_since": (
                failing_since.isoformat() if isinstance(failing_since, datetime) else None
            ),
            # What BC Hydro sees; the default unless set in the options
            "user_agent": user_agent if isinstance(user_agent, str) else None,
        },
        "data": {
            "profile": data.get("profile", {}),
            "consumption": {
                "current_date_time": data.get("consumption", {}).get(
                    "current_date_time"
                ),
                "daily_consumption_count": len(
                    data.get("consumption", {}).get("daily_consumption", [])
                ),
                "has_tier_consumption": "tier_consumption"
                in data.get("consumption", {}),
                "has_events": "events" in data.get("consumption", {}),
                "has_tps_details": "tps_details" in data.get("consumption", {}),
                # The newest days, with how many hours each one holds
                "sample_daily_data": consumption.get("daily_consumption", [])[-3:],
                # BC Hydro's newest real readings: their labels' offset shows
                # how its days line up with BC time and the local one
                "latest_hourly": [
                    {
                        "date_time": point.get("date_time"),
                        "quality": point.get("quality"),
                        "value": point.get("value"),
                    }
                    for point in hourly[max(0, newest - 6):newest]
                ],
                "invalid_hours_after_latest": len(hourly) - newest,
            },
            "arrival": data.get("arrival", {}),
        },
    }

    return async_redact_data(diagnostics_data, TO_REDACT)
