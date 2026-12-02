"""Which days the daily sensors follow (issue #7).

East Kootenay homes keep Alberta time, UTC-6 all year since November 2026,
while BC Hydro labels and totals days in BC time (UTC-7). By default the daily
sensors follow BC Hydro's days, matching the portal and the bill; this option
lets them follow Home Assistant's time zone instead, matching the Energy
dashboard. Readings are never moved, only grouped differently.
"""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.bchydro.coordinator import BCHydroDataUpdateCoordinator
from custom_components.bchydro.sensor import get_yesterday_data
from tests.conftest import create_config_entry


def _hours(first: str, count: int) -> list[dict]:
    """BC Hydro-style hourly points, BC time labels, 1 kWh each."""
    start = datetime.fromisoformat(first)
    return [
        {"date_time": (start + timedelta(hours=h)).isoformat(), "value": 1.0, "cost": 0.1, "quality": "ACTUAL"}
        for h in range(count)
    ]


@pytest.fixture
def alberta_time():
    previous = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(ZoneInfo("America/Edmonton"))
    yield
    dt_util.set_default_time_zone(previous)


async def _refresh(hass, mock_config_entry_data, profile, options, hourly):
    entry = create_config_entry(
        title="BC Hydro (test@example.com)", data=mock_config_entry_data, options=options
    )
    client = AsyncMock()
    client.get_account_profile = AsyncMock(return_value=profile)
    client.get_consumption_data = AsyncMock(return_value={"hourly_consumption": hourly})
    coordinator = BCHydroDataUpdateCoordinator(hass, client, entry)
    with patch("custom_components.bchydro.coordinator.async_import_statistics", AsyncMock()), patch(
        "custom_components.bchydro.coordinator.async_cleanup_future_statistics", AsyncMock(return_value=0)
    ):
        return coordinator, await coordinator._async_update_data()


# Two of BC Hydro's days: Nov 28 and 29, 00:00-07:00 to 23:00-07:00
TWO_BC_DAYS = "2026-11-28T00:00:01-07:00"


@pytest.mark.usefixtures("alberta_time")
async def test_default_follows_bc_hydros_days(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    """Matches the portal and the bill, whatever HA's time zone."""
    _, data = await _refresh(hass, mock_config_entry_data, mock_account_profile_data, {}, _hours(TWO_BC_DAYS, 48))

    days = data["consumption"]["daily_consumption"]
    assert [(d["date_time"][:10], d["hours"]) for d in days] == [("2026-11-28", 24), ("2026-11-29", 24)]
    assert get_yesterday_data(data)["date_time"].startswith("2026-11-29T00:00:00-07:00")


@pytest.mark.usefixtures("alberta_time")
async def test_local_days_follow_home_assistants_time_zone(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    """In Alberta time BC Hydro's 23:00 hour is the next local day's midnight."""
    _, data = await _refresh(
        hass, mock_config_entry_data, mock_account_profile_data,
        {"daily_days": "local"}, _hours(TWO_BC_DAYS, 48),
    )

    days = data["consumption"]["daily_consumption"]
    assert [(d["date_time"][:10], d["hours"]) for d in days] == [
        ("2026-11-28", 23),  # BC Hydro's 00:00-07:00 hour is 01:00 local
        ("2026-11-29", 24),
        ("2026-11-30", 1),  # BC Hydro's last hour falls after local midnight
    ]
    yesterday = get_yesterday_data(data)
    # The newest complete local day; the trailing single hour is not yesterday
    assert yesterday["date_time"].startswith("2026-11-29T00:00:00-06:00")
    assert yesterday["value"] == pytest.approx(24.0)


async def test_local_days_in_bc_are_bc_hydros_days(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    """With Home Assistant on BC time both settings give the same days."""
    previous = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(ZoneInfo("America/Vancouver"))
    try:
        _, bc = await _refresh(hass, mock_config_entry_data, mock_account_profile_data, {}, _hours(TWO_BC_DAYS, 48))
        _, local = await _refresh(
            hass, mock_config_entry_data, mock_account_profile_data, {"daily_days": "local"}, _hours(TWO_BC_DAYS, 48)
        )
    finally:
        dt_util.set_default_time_zone(previous)

    assert bc["consumption"]["daily_consumption"] == local["consumption"]["daily_consumption"]


@pytest.mark.usefixtures("skip_setup")
async def test_options_offer_the_choice_of_days(hass: HomeAssistant, mock_config_entry) -> None:
    await hass.config_entries.async_add(mock_config_entry)

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    defaults = {str(key): key.default() for key in result["data_schema"].schema}
    assert defaults["daily_days"] == "bc_hydro"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"update_mode": "daily", "historical_days": "7", "daily_days": "local"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"daily_check_time": "08:00:00", "daily_retry_minutes": "60"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_config_entry.options["daily_days"] == "local"


async def test_diagnostics_show_the_newest_real_readings(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    """Not BC Hydro's trailing INVALID padding, which carries no reading."""
    from custom_components.bchydro.diagnostics import async_get_config_entry_diagnostics

    hourly = _hours(TWO_BC_DAYS, 24) + [
        {"date_time": f"2026-11-29T{h:02d}:00:01-07:00", "value": 0.0, "quality": "INVALID"} for h in range(24)
    ]
    coordinator, data = await _refresh(
        hass, mock_config_entry_data, mock_account_profile_data, {"daily_days": "local"}, hourly
    )
    coordinator.data = data
    coordinator.config_entry.runtime_data = coordinator

    result = await async_get_config_entry_diagnostics(hass, coordinator.config_entry)

    latest = result["data"]["consumption"]["latest_hourly"]
    assert latest[-1]["date_time"] == "2026-11-28T23:00:01-07:00"
    assert {point["quality"] for point in latest} == {"ACTUAL"}
    assert result["data"]["consumption"]["invalid_hours_after_latest"] == 24
    assert result["coordinator"]["daily_days"] == "local"
