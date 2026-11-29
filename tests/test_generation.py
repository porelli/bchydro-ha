"""Tests for recording the energy net metering accounts send to the grid."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.bchydro.api import BCHydroApiClient
from custom_components.bchydro.statistics import (
    LEGACY_STATISTICS,
    REWRITE_DAYS,
    STATISTIC_ID_GENERATION,
    StoredHour,
    _async_import_generation,
    _build_generation_metadata,
    StoredSeries,
    _merge_window,
    account_statistics,
    async_import_statistics,
    generation_statistic_id,
)

UTC = timezone.utc

# Trimmed from a real hourly response of a net metering account (Nov 22 2026)
XML_WITH_GENERATION = """<?xml version="1.0" encoding="UTF-8"?>
<Data evpCurrentDateTime="2026-11-28T09:33:45-08:00" blockStatus="0" nonWan="false">
  <Series type="CONSUMPTION" blockStatus="0">
    <Point type="SMI" quality="ACTUAL" dateTime="2026-11-22T12:00:01-07:00" endTime="2026-11-22T12:00:01-07:00" value="0.40"/>
    <Point type="SMI" quality="ACTUAL" dateTime="2026-11-22T13:00:01-07:00" endTime="2026-11-22T13:00:01-07:00" value="0.35"/>
  </Series>
  <Consumption type="RIB_TIER1_OFF_PEAK">
    <Point type="SMI" quality="ACTUAL" dateTime="2026-11-22T12:00:01-07:00" endTime="2026-11-22T12:00:01-07:00" value="0.40"/>
    <Point type="SMI" quality="ACTUAL" dateTime="2026-11-22T13:00:01-07:00" endTime="2026-11-22T13:00:01-07:00" value="0.35"/>
  </Consumption>
  <Consumption type="GENERATION">
    <Point type="SMI" quality="ACTUAL" dateTime="2026-11-22T12:00:01-07:00" endTime="2026-11-22T12:00:01-07:00" value="2.20"/>
    <Point type="SMI" quality="ACTUAL" dateTime="2026-11-22T13:00:01-07:00" endTime="2026-11-22T13:00:01-07:00" value="1.80"/>
    <Point type="SMI" quality="INVALID" dateTime="2026-11-22T14:00:01-07:00" endTime="2026-11-22T14:00:01-07:00" value="0.00"/>
  </Consumption>
</Data>"""


def utc(day: int, hour: int) -> datetime:
    return datetime(2026, 11, day, hour, tzinfo=UTC)


def gen(label: str, value: float, quality: str = "ACTUAL") -> dict:
    return {"date_time": label, "value": value, "quality": quality}


def row(start: datetime, state: float, total: float) -> dict:
    return {"start": start.timestamp(), "state": state, "sum": total}


@pytest.fixture
def mock_recorder():
    with patch("custom_components.bchydro.statistics.get_instance") as get_instance:
        instance = MagicMock()
        instance.async_add_executor_job = AsyncMock()
        get_instance.return_value = instance
        yield instance


@pytest.fixture
def mock_add_statistics():
    with patch(
        "custom_components.bchydro.statistics.async_add_external_statistics"
    ) as mock:
        yield mock


async def test_api_parses_the_generation_tier() -> None:
    """The consumption parser already exposes GENERATION; this pins it down."""
    client = BCHydroApiClient("user@example.com", "pw")
    data = client._parse_consumption_xml(XML_WITH_GENERATION, "hourly")

    points = data["tier_consumption"]["GENERATION"]
    assert [(p["date_time"], p["value"], p["quality"]) for p in points] == [
        ("2026-11-22T12:00:01-07:00", 2.2, "ACTUAL"),
        ("2026-11-22T13:00:01-07:00", 1.8, "ACTUAL"),
        ("2026-11-22T14:00:01-07:00", 0.0, "INVALID"),
    ]


def test_generation_ids_follow_the_account() -> None:
    assert generation_statistic_id() == STATISTIC_ID_GENERATION
    second = account_statistics("abc123", "Cabin")
    assert generation_statistic_id(second) == f"{STATISTIC_ID_GENERATION}_abc123"


def test_generation_metadata() -> None:
    meta = _build_generation_metadata()
    assert meta["statistic_id"] == "bchydro:energy_generation"
    assert meta["name"] == "BC Hydro Energy Generation"
    assert meta["has_sum"] is True
    assert meta["unit_of_measurement"] == "kWh"

    named = _build_generation_metadata(account_statistics("abc123", "Cabin"))
    assert named["name"] == "BC Hydro Energy Generation (Cabin)"


def test_merge_window_alone_first_import_writes_every_actual_hour() -> None:
    points = [
        gen("2026-11-22T12:00:01-07:00", 2.20),
        gen("2026-11-22T13:00:01-07:00", 1.80),
        gen("2026-11-22T14:00:01-07:00", 0.0, "INVALID"),
        gen("", 9.9),
        gen("not a date", 9.9),
    ]
    (rows,), changed = _merge_window(
        points, datetime.min.replace(tzinfo=UTC), (StoredSeries({}, 0.0),)
    )

    assert changed
    assert [(r["start"], r["state"], round(r["sum"], 2)) for r in rows] == [
        (utc(22, 19), 2.20, 2.20),
        (utc(22, 20), 1.80, 4.00),
    ]


def test_merge_window_alone_up_to_date_writes_nothing() -> None:
    stored = {utc(22, 19): StoredHour(2.20, 12.20), utc(22, 20): StoredHour(1.80, 14.00)}
    points = [gen("2026-11-22T12:00:01-07:00", 2.20), gen("2026-11-22T13:00:01-07:00", 1.80)]

    (rows,), changed = _merge_window(points, utc(22, 19), (StoredSeries(stored, 10.0),))

    assert not changed
    assert rows == []


def test_merge_window_alone_follows_a_correction_and_keeps_unreported_hours() -> None:
    stored = {
        utc(22, 19): StoredHour(2.20, 12.20),
        utc(22, 20): StoredHour(1.80, 14.00),
        utc(22, 21): StoredHour(0.50, 14.50),
    }
    points = [
        # Before the window: ignored
        gen("2026-11-21T12:00:01-07:00", 5.0),
        gen("2026-11-22T12:00:01-07:00", 2.20),
        # Revised by BC Hydro
        gen("2026-11-22T13:00:01-07:00", 1.97),
        # 14:00 is no longer ACTUAL: the recorded value stays
        gen("2026-11-22T14:00:01-07:00", 0.0, "INVALID"),
        # A new hour
        gen("2026-11-22T15:00:01-07:00", 0.25),
    ]

    (rows,), changed = _merge_window(points, utc(22, 19), (StoredSeries(stored, 10.0),))

    assert changed
    assert [(r["start"], r["state"], round(r["sum"], 2)) for r in rows] == [
        (utc(22, 20), 1.97, 14.17),
        (utc(22, 21), 0.50, 14.67),
        (utc(22, 22), 0.25, 14.92),
    ]


async def test_accounts_without_generation_write_nothing(
    hass: HomeAssistant, mock_recorder, mock_add_statistics
) -> None:
    await _async_import_generation(hass, {"tier_consumption": {}}, LEGACY_STATISTICS)
    await _async_import_generation(hass, {}, LEGACY_STATISTICS)

    mock_recorder.async_add_executor_job.assert_not_called()
    mock_add_statistics.assert_not_called()


async def test_first_generation_import(
    hass: HomeAssistant, mock_recorder, mock_add_statistics
) -> None:
    mock_recorder.async_add_executor_job.return_value = {}
    data = {"tier_consumption": {"GENERATION": [gen("2026-11-22T12:00:01-07:00", 2.20)]}}

    await _async_import_generation(hass, data, LEGACY_STATISTICS)

    # Only the "last statistic" lookup: there is no window to read yet
    assert mock_recorder.async_add_executor_job.call_count == 1
    meta, rows = mock_add_statistics.call_args.args[1:]
    assert meta["statistic_id"] == "bchydro:energy_generation"
    assert [(r["start"], r["sum"]) for r in rows] == [(utc(22, 19), 2.20)]


async def test_generation_rewrite_continues_from_the_sum_before_the_window(
    hass: HomeAssistant, mock_recorder, mock_add_statistics
) -> None:
    last = utc(22, 20)
    window_start = last - timedelta(days=REWRITE_DAYS)
    stat_id = "bchydro:energy_generation"
    mock_recorder.async_add_executor_job.side_effect = [
        {stat_id: [row(last, 1.80, 104.00)]},
        {
            stat_id: [
                row(window_start - timedelta(hours=1), 0.0, 100.0),
                row(utc(22, 19), 2.20, 102.20),
                row(utc(22, 20), 1.80, 104.00),
            ]
        },
    ]
    data = {
        "tier_consumption": {
            "GENERATION": [
                gen("2026-11-22T12:00:01-07:00", 2.20),
                gen("2026-11-22T13:00:01-07:00", 1.80),
                gen("2026-11-22T14:00:01-07:00", 0.40),
            ]
        }
    }

    await _async_import_generation(hass, data, LEGACY_STATISTICS)

    rows = mock_add_statistics.call_args.args[2]
    assert [(r["start"], r["state"], round(r["sum"], 2)) for r in rows] == [
        (utc(22, 21), 0.40, 104.40)
    ]


async def test_generation_rewrite_without_an_hour_before_the_window(
    hass: HomeAssistant, mock_recorder, mock_add_statistics
) -> None:
    """History starts inside the window: continue from the first hour's base."""
    stat_id = "bchydro:energy_generation"
    mock_recorder.async_add_executor_job.side_effect = [
        {stat_id: [row(utc(22, 20), 1.80, 4.00)]},
        {stat_id: [row(utc(22, 19), 2.20, 2.20), row(utc(22, 20), 1.80, 4.00)]},
    ]
    data = {
        "tier_consumption": {
            "GENERATION": [
                gen("2026-11-22T12:00:01-07:00", 2.20),
                gen("2026-11-22T13:00:01-07:00", 1.80),
            ]
        }
    }

    await _async_import_generation(hass, data, LEGACY_STATISTICS)

    mock_add_statistics.assert_not_called()


async def test_generation_rewrite_with_nothing_stored_in_the_window(
    hass: HomeAssistant, mock_recorder, mock_add_statistics
) -> None:
    stat_id = "bchydro:energy_generation"
    mock_recorder.async_add_executor_job.side_effect = [
        {stat_id: [row(utc(22, 20), 1.80, 4.00)]},
        {},
    ]
    data = {"tier_consumption": {"GENERATION": [gen("2026-11-22T13:00:01-07:00", 1.80)]}}

    await _async_import_generation(hass, data, LEGACY_STATISTICS)

    rows = mock_add_statistics.call_args.args[2]
    assert [(r["start"], r["sum"]) for r in rows] == [(utc(22, 20), 1.80)]


async def test_import_statistics_records_generation_from_the_same_response(
    hass: HomeAssistant, mock_recorder, mock_add_statistics
) -> None:
    mock_recorder.async_add_executor_job.return_value = {}
    client = MagicMock()
    client.get_consumption_data = AsyncMock(
        return_value={
            "hourly_consumption": [
                {"date_time": "2026-11-22T12:00:01-07:00", "value": 0.40, "cost": 0.05, "quality": "ACTUAL"}
            ],
            "tier_consumption": {"GENERATION": [gen("2026-11-22T12:00:01-07:00", 2.20)]},
        }
    )

    await async_import_statistics(hass, client, 7)

    written = [c.args[1]["statistic_id"] for c in mock_add_statistics.call_args_list]
    assert written == [
        "bchydro:energy_generation",
        "bchydro:energy_consumption",
        "bchydro:energy_cost",
    ]
    # One request to BC Hydro serves both
    assert client.get_consumption_data.call_count == 1


async def test_a_generation_failure_does_not_block_consumption(
    hass: HomeAssistant, mock_recorder, mock_add_statistics
) -> None:
    mock_recorder.async_add_executor_job.return_value = {}
    client = MagicMock()
    client.get_consumption_data = AsyncMock(
        return_value={
            "hourly_consumption": [
                {"date_time": "2026-11-22T12:00:01-07:00", "value": 0.40, "cost": 0.05, "quality": "ACTUAL"}
            ],
            "tier_consumption": {"GENERATION": [gen("2026-11-22T12:00:01-07:00", 2.20)]},
        }
    )

    with patch(
        "custom_components.bchydro.statistics._async_import_generation",
        side_effect=RuntimeError("boom"),
    ):
        await async_import_statistics(hass, client, 7)

    written = [c.args[1]["statistic_id"] for c in mock_add_statistics.call_args_list]
    assert written == ["bchydro:energy_consumption", "bchydro:energy_cost"]
