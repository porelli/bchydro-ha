"""The home's time zone (issue #7).

BC Hydro writes each reading in the home's local clock time but always attaches
BC's UTC offset. In the East Kootenay, which keeps Alberta time (UTC-6 all year
since November 2026), readings therefore landed an hour late: a heat pump
measured in Home Assistant used more than the whole house in one hour. With the
home set to Alberta time, BC Hydro's clock time is read in Alberta time.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.bchydro import home_time_zone_shift
from custom_components.bchydro.api import BCHydroApiClient, relabel_reading_time
from custom_components.bchydro.coordinator import BCHydroDataUpdateCoordinator
from custom_components.bchydro.sensor import get_yesterday_data
from custom_components.bchydro.statistics import _shift_rows
from tests.conftest import create_config_entry

ALBERTA = ZoneInfo("America/Edmonton")
UTC = timezone.utc

# What BC Hydro sent for an East Kootenay home (issue #7): Alberta clock time
# with BC's offset
XML = """<?xml version="1.0" encoding="UTF-8"?>
<Data evpCurrentDateTime="2026-12-01T05:14:16-07:00" blockStatus="0" nonWan="false">
  <Series blockStatus="0">
    <Point type="SMI" quality="ACTUAL" dateTime="2026-11-29T04:00:01-07:00"
           endTime="2026-11-29T05:00:00-07:00" value="1.25" cost="0.18"/>
  </Series>
  <Consumption type="GENERATION">
    <Point dateTime="2026-11-29T04:00:01-07:00" value="0.10" quality="ACTUAL"/>
  </Consumption>
</Data>"""


def test_relabel_keeps_the_clock_time_and_uses_the_home_offset() -> None:
    assert relabel_reading_time("2026-11-29T04:00:01-07:00", 1) == "2026-11-29T04:00:01-06:00"
    # Homes on BC time keep BC Hydro's label as it is
    assert relabel_reading_time("2026-11-29T04:00:01-07:00", 0) == "2026-11-29T04:00:01-07:00"
    assert relabel_reading_time(None, 1) is None
    assert relabel_reading_time("not a time", 1) == "not a time"
    # No offset to start from: left as it is
    assert relabel_reading_time("2026-11-29T04:00:01", 1) == "2026-11-29T04:00:01"


def test_relabel_follows_bc_hydros_own_offset() -> None:
    """BC Hydro's offset, not this system's time zone data, decides the result.

    A winter reading from before March 2026 carries -08:00 (Alberta was -07:00
    then); one since carries -07:00 (Alberta -06:00). Old time zone data would
    put the second at -07:00, an hour late.
    """
    assert relabel_reading_time("2025-12-01T04:00:01-08:00", 1) == "2025-12-01T04:00:01-07:00"
    assert relabel_reading_time("2026-12-01T04:00:01-07:00", 1) == "2026-12-01T04:00:01-06:00"


async def test_alberta_home_reads_bc_hydros_times_in_alberta_time() -> None:
    """The 4 AM reading belongs at 4 AM Alberta time, an hour earlier than before."""
    client = BCHydroApiClient("a@example.com", "pw", home_hours_ahead_of_bc=1)

    data = client._parse_consumption_xml(XML, "hourly")

    hour = data["hourly_consumption"][0]
    assert hour["date_time"] == "2026-11-29T04:00:01-06:00"
    assert hour["end_time"] == "2026-11-29T05:00:00-06:00"
    assert datetime.fromisoformat(hour["date_time"]).astimezone(UTC).hour == 10
    assert data["tier_consumption"]["GENERATION"][0]["date_time"] == "2026-11-29T04:00:01-06:00"


async def test_bc_home_is_unchanged() -> None:
    client = BCHydroApiClient("a@example.com", "pw")

    data = client._parse_consumption_xml(XML, "hourly")

    assert data["hourly_consumption"][0]["date_time"] == "2026-11-29T04:00:01-07:00"


def test_shift_between_bc_and_alberta_time() -> None:
    assert home_time_zone_shift("bc", "alberta") == timedelta(hours=-1)
    assert home_time_zone_shift("alberta", "bc") == timedelta(hours=1)
    assert home_time_zone_shift("bc", "bc") == timedelta(0)


# --- moving recorded history once ---------------------------------------------------


def _row(hour: int, state: float, total: float) -> dict:
    return {"start": datetime(2026, 11, 29, hour, tzinfo=UTC).timestamp(), "state": state, "sum": total}


def test_moving_history_earlier_keeps_every_reading_once() -> None:
    rows = [_row(10, 1.0, 101.0), _row(11, 2.0, 103.0), _row(12, 3.0, 106.0)]

    shifted = _shift_rows(rows, timedelta(hours=-1))

    assert [(r["start"].hour, r["state"], r["sum"]) for r in shifted] == [
        (9, 1.0, 101.0),
        (10, 2.0, 103.0),
        (11, 3.0, 106.0),
        # The old newest position is left behind: no usage, total unchanged
        (12, 0.0, 106.0),
    ]


def test_moving_history_later_keeps_every_reading_once() -> None:
    rows = [_row(10, 1.0, 101.0), _row(11, 2.0, 103.0)]

    shifted = _shift_rows(rows, timedelta(hours=1))

    assert [(r["start"].hour, r["state"], r["sum"]) for r in shifted] == [
        (10, 0.0, 100.0),  # the old oldest position: no usage
        (11, 1.0, 101.0),
        (12, 2.0, 103.0),
    ]


def test_moving_history_keeps_recorded_totals_as_they_are() -> None:
    """Totals are moved, never added up again from the hourly values.

    Here the 11:00 reading does not match its total (adjusted by hand, or from
    an older version). Re-adding the readings would change every later total
    of the whole history; moving them keeps the Energy dashboard as it was.
    """
    rows = [_row(10, 1.0, 101.0), _row(11, -500.0, 103.0), _row(12, 3.0, 106.0)]

    shifted = _shift_rows(rows, timedelta(hours=-1))

    assert [(r["start"].hour, r["sum"]) for r in shifted] == [(9, 101.0), (10, 103.0), (11, 106.0), (12, 106.0)]


def test_moving_history_with_a_gap_adds_no_usage() -> None:
    rows = [_row(10, 1.0, 101.0), _row(11, 2.0, 103.0), _row(14, 3.0, 106.0)]

    shifted = _shift_rows(rows, timedelta(hours=-1))

    assert [(r["start"].hour, r["state"], r["sum"]) for r in shifted] == [
        (9, 1.0, 101.0),
        (10, 2.0, 103.0),
        (11, 0.0, 103.0),  # left behind before the gap
        (13, 3.0, 106.0),
        (14, 0.0, 106.0),
    ]


def test_moving_later_with_a_negative_oldest_state_adds_no_jump() -> None:
    """A negative state is not a reading: the position left behind keeps the oldest total."""
    rows = [_row(10, -5.0, 101.0), _row(11, -3.0, 103.0)]

    shifted = _shift_rows(rows, timedelta(hours=1))

    assert [(r["start"].hour, r["sum"]) for r in shifted] == [(10, 101.0), (11, 101.0), (12, 103.0)]


def test_moving_later_with_an_oversized_oldest_state_adds_no_dip() -> None:
    """A state larger than the whole first total is not a reading either."""
    rows = [_row(10, 500.0, 101.0), _row(11, 2.0, 103.0)]

    shifted = _shift_rows(rows, timedelta(hours=1))

    # The left-behind position starts from 0 rather than -399
    assert [(r["start"].hour, r["sum"]) for r in shifted] == [(10, 0.0), (11, 101.0), (12, 103.0)]


def test_nothing_recorded_moves_nothing() -> None:
    assert _shift_rows([], timedelta(hours=-1)) == []


# --- setup applies the change once ----------------------------------------------------


async def _setup(hass, entry, profile):
    from custom_components.bchydro import async_setup_entry

    client = AsyncMock()
    client.get_cookies = lambda: {}
    client.get_account_profile = AsyncMock(return_value=profile)
    with patch("custom_components.bchydro.BCHydroApiClient", return_value=client) as api_class, patch(
        "custom_components.bchydro.async_shift_statistics", AsyncMock(return_value=10)
    ) as shift, patch(
        "custom_components.bchydro.coordinator.BCHydroDataUpdateCoordinator.async_config_entry_first_refresh",
        AsyncMock(),
    ), patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", AsyncMock()
    ):
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
    return api_class, shift


async def test_choosing_alberta_time_moves_history_once(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    entry = create_config_entry(
        title="BC Hydro (test@example.com)", data=mock_config_entry_data, options={"home_time_zone": "alberta"}
    )

    api_class, shift = await _setup(hass, entry, mock_account_profile_data)

    assert api_class.call_args.kwargs["home_hours_ahead_of_bc"] == 1
    shift.assert_awaited_once()
    assert shift.call_args.args[2] == timedelta(hours=-1)
    assert entry.data["applied_home_time_zone"] == "alberta"

    # Restarting must not move it again
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    _, shift_again = await _setup_existing(hass, entry, mock_account_profile_data)
    shift_again.assert_not_awaited()


async def _setup_existing(hass, entry, profile):
    client = AsyncMock()
    client.get_cookies = lambda: {}
    client.get_account_profile = AsyncMock(return_value=profile)
    with patch("custom_components.bchydro.BCHydroApiClient", return_value=client) as api_class, patch(
        "custom_components.bchydro.async_shift_statistics", AsyncMock(return_value=10)
    ) as shift, patch(
        "custom_components.bchydro.coordinator.BCHydroDataUpdateCoordinator.async_config_entry_first_refresh",
        AsyncMock(),
    ), patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", AsyncMock()
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return api_class, shift


async def test_bc_homes_never_move_history(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    entry = create_config_entry(title="BC Hydro (test@example.com)", data=mock_config_entry_data)

    api_class, shift = await _setup(hass, entry, mock_account_profile_data)

    assert api_class.call_args.kwargs["home_hours_ahead_of_bc"] == 0
    shift.assert_not_awaited()


async def test_switching_back_to_bc_time_moves_history_back(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    entry = create_config_entry(
        title="BC Hydro (test@example.com)",
        data={**mock_config_entry_data, "applied_home_time_zone": "alberta"},
        options={"home_time_zone": "bc"},
    )

    _, shift = await _setup(hass, entry, mock_account_profile_data)

    assert shift.call_args.args[2] == timedelta(hours=1)
    assert entry.data["applied_home_time_zone"] == "bc"


# --- days, options, diagnostics -------------------------------------------------------


def _alberta_hours(first: str, count: int) -> list[dict]:
    start = datetime.fromisoformat(first)
    return [
        {"date_time": (start + timedelta(hours=h)).isoformat(), "value": 1.0, "cost": 0.1, "quality": "ACTUAL"}
        for h in range(count)
    ]


async def test_days_follow_the_homes_time_zone(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    entry = create_config_entry(
        title="BC Hydro (test@example.com)", data=mock_config_entry_data, options={"home_time_zone": "alberta"}
    )
    client = AsyncMock()
    client.get_account_profile = AsyncMock(return_value=mock_account_profile_data)
    # Already relabelled by the client: Alberta midnight to midnight
    client.get_consumption_data = AsyncMock(
        return_value={"hourly_consumption": _alberta_hours("2026-11-28T00:00:01-06:00", 48)}
    )
    coordinator = BCHydroDataUpdateCoordinator(hass, client, entry)
    with patch("custom_components.bchydro.coordinator.async_import_statistics", AsyncMock()), patch(
        "custom_components.bchydro.coordinator.async_cleanup_future_statistics", AsyncMock(return_value=0)
    ):
        data = await coordinator._async_update_data()

    days = data["consumption"]["daily_consumption"]
    assert [(d["date_time"][:10], d["hours"]) for d in days] == [("2026-11-28", 24), ("2026-11-29", 24)]
    assert get_yesterday_data(data)["date_time"] == "2026-11-29T00:00:00-06:00"


@pytest.mark.usefixtures("skip_setup")
async def test_options_offer_the_homes_time_zone(hass: HomeAssistant, mock_config_entry) -> None:
    await hass.config_entries.async_add(mock_config_entry)

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    defaults = {
        str(key): key.default()
        for key in result["data_schema"].schema
        if callable(key.default)
    }
    assert defaults["home_time_zone"] == "bc"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"update_mode": "daily", "historical_days": "7", "home_time_zone": "alberta"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"daily_check_time": "08:00:00", "daily_retry_minutes": "60"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_config_entry.options["home_time_zone"] == "alberta"


async def test_diagnostics_show_the_home_time_zone_and_newest_real_readings(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    """Not BC Hydro's trailing INVALID padding, which carries no reading."""
    from custom_components.bchydro.diagnostics import async_get_config_entry_diagnostics

    entry = create_config_entry(
        title="BC Hydro (test@example.com)",
        data={**mock_config_entry_data, "applied_home_time_zone": "alberta"},
        options={"home_time_zone": "alberta"},
    )
    hourly = _alberta_hours("2026-11-28T00:00:01-06:00", 24) + [
        {"date_time": f"2026-11-29T{h:02d}:00:01-06:00", "value": 0.0, "quality": "INVALID"} for h in range(24)
    ]
    client = AsyncMock()
    client.get_account_profile = AsyncMock(return_value=mock_account_profile_data)
    client.get_consumption_data = AsyncMock(return_value={"hourly_consumption": hourly})
    coordinator = BCHydroDataUpdateCoordinator(hass, client, entry)
    with patch("custom_components.bchydro.coordinator.async_import_statistics", AsyncMock()), patch(
        "custom_components.bchydro.coordinator.async_cleanup_future_statistics", AsyncMock(return_value=0)
    ):
        coordinator.data = await coordinator._async_update_data()
    entry.runtime_data = coordinator

    result = await async_get_config_entry_diagnostics(hass, entry)

    latest = result["data"]["consumption"]["latest_hourly"]
    assert latest[-1]["date_time"] == "2026-11-28T23:00:01-06:00"
    assert {point["quality"] for point in latest} == {"ACTUAL"}
    assert result["data"]["consumption"]["invalid_hours_after_latest"] == 24
    assert result["coordinator"]["home_time_zone"] == "alberta"
    assert result["coordinator"]["applied_home_time_zone"] == "alberta"


async def test_shift_moves_energy_cost_and_generation(hass: HomeAssistant) -> None:
    from unittest.mock import MagicMock

    from custom_components.bchydro.statistics import (
        LEGACY_STATISTICS,
        async_shift_statistics,
        generation_statistic_id,
    )

    recorded = {
        LEGACY_STATISTICS.energy_id: [_row(10, 1.0, 101.0), _row(11, 2.0, 103.0)],
        LEGACY_STATISTICS.cost_id: [_row(10, 0.1, 10.1), _row(11, 0.2, 10.3)],
        # This account has no generation: nothing to write for it
        generation_statistic_id(LEGACY_STATISTICS): [],
    }
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value=recorded)
    with patch("custom_components.bchydro.statistics.get_instance", return_value=recorder), patch(
        "custom_components.bchydro.statistics.async_add_external_statistics"
    ) as add:
        moved = await async_shift_statistics(hass, LEGACY_STATISTICS, timedelta(hours=-1))

    assert moved == 2
    written = {call.args[1]["statistic_id"]: call.args[2] for call in add.call_args_list}
    assert set(written) == {LEGACY_STATISTICS.energy_id, LEGACY_STATISTICS.cost_id}
    energy = written[LEGACY_STATISTICS.energy_id]
    assert [(r["start"].hour, r["state"], r["sum"]) for r in energy] == [
        (9, 1.0, 101.0), (10, 2.0, 103.0), (11, 0.0, 103.0)
    ]


# --- time zone data older than BC's March 2026 change ---------------------------------


def _stale_issue(hass: HomeAssistant):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.bchydro.const import DOMAIN, STALE_TIME_ZONE_DATA_ISSUE

    return ir.async_get(hass).async_get_issue(DOMAIN, STALE_TIME_ZONE_DATA_ISSUE)


def test_this_systems_time_zone_data_knows_the_permanent_offsets() -> None:
    from custom_components.bchydro import winter_offsets

    assert winter_offsets() == {"bc": timedelta(hours=-7), "alberta": timedelta(hours=-6)}


async def test_stale_time_zone_data_is_reported_in_repairs_until_updated(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    # What tzdata from before March 2026 gives for December 2026
    old = {"bc": timedelta(hours=-8), "alberta": timedelta(hours=-7)}
    entry = create_config_entry(title="BC Hydro (test@example.com)", data=mock_config_entry_data)
    with patch("custom_components.bchydro.winter_offsets", return_value=old):
        await _setup(hass, entry, mock_account_profile_data)

    issue = _stale_issue(hass)
    assert issue is not None
    assert issue.translation_key == "stale_time_zone_data"
    assert issue.translation_placeholders == {"bc_offset": "UTC-08:00", "alberta_offset": "UTC-07:00"}

    # Updated data: the next setup clears it
    await hass.config_entries.async_unload(entry.entry_id)
    await _setup_existing(hass, entry, mock_account_profile_data)
    assert _stale_issue(hass) is None


async def test_current_time_zone_data_raises_nothing(
    hass: HomeAssistant, mock_config_entry_data, mock_account_profile_data
) -> None:
    entry = create_config_entry(title="BC Hydro (test@example.com)", data=mock_config_entry_data)
    await _setup(hass, entry, mock_account_profile_data)
    assert _stale_issue(hass) is None
