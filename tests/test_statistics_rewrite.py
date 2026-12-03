"""Tests for rewriting recent statistics from BC Hydro's current data."""
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.bchydro.statistics import (
    StoredHour,
    StoredSeries,
    _merge_window,
    hour_value_and_cost,
)

UTC = timezone.utc


def utc(day: int, hour: int) -> datetime:
    return datetime(2026, 11, day, hour, tzinfo=UTC)


def bch(label: str, value: float, cost: float = 0.01, quality: str = "ACTUAL") -> dict:
    return {"date_time": label, "value": value, "cost": cost, "quality": quality}


def merge(
    current: list[dict],
    window: datetime,
    energy: dict[datetime, StoredHour],
    cost: dict[datetime, StoredHour],
    energy_base: float,
    cost_base: float,
) -> tuple[list, list, bool]:
    """Merge consumption and cost the way async_import_statistics does."""
    (energy_rows, cost_rows), changed = _merge_window(
        current,
        window,
        (StoredSeries(energy, energy_base), StoredSeries(cost, cost_base)),
        hour_value_and_cost,
    )
    return energy_rows, cost_rows, changed


def stored(rows: list[tuple[datetime, float, float]]) -> dict[datetime, StoredHour]:
    return {start: StoredHour(state, total) for start, state, total in rows}


def test_repairs_the_hours_bc_hydro_relabelled_around_its_clock_change() -> None:
    """Production's Nov 1 2026: the first 1 AM missing, later hours an hour late.

    BC Hydro now serves the night correctly, so rewriting the window must put
    every reading back on its hour and keep the running total continuous.
    """
    window = utc(1, 7)
    recorded_energy = stored([
        (utc(1, 7), 0.10, 551.73),
        # 08:00 missing
        (utc(1, 9), 0.09, 551.82),  # actually the 08:00 reading
        (utc(1, 10), 0.08, 551.90),  # actually 09:00
        (utc(1, 11), 0.10, 552.00),  # actually 10:00
    ])
    recorded_cost = {start: StoredHour(0.01, 60 + i * 0.01) for i, start in enumerate(recorded_energy)}
    current = [
        bch("2026-11-01T00:00:01-07:00", 0.10),
        bch("2026-11-01T01:00:01-07:00", 0.09),
        bch("2026-11-01T01:00:01-08:00", 0.08),
        bch("2026-11-01T02:00:01-08:00", 0.10),
        bch("2026-11-01T03:00:01-08:00", 0.09),
    ]

    energy, cost, changed = merge(
        current, window, recorded_energy, recorded_cost, 551.63, 59.99
    )

    assert changed
    # 07:00 was already right; the rewrite starts at the first wrong hour
    assert [(r["start"], r["state"]) for r in energy] == [
        (utc(1, 8), 0.09),
        (utc(1, 9), 0.08),
        (utc(1, 10), 0.10),
        (utc(1, 11), 0.09),
    ]
    assert [round(r["sum"], 2) for r in energy] == [551.82, 551.90, 552.00, 552.09]
    assert len(cost) == len(energy)


def test_up_to_date_window_writes_nothing() -> None:
    window = utc(5, 8)
    recorded_energy = stored([(utc(5, 8), 0.1, 10.1), (utc(5, 9), 0.2, 10.3)])
    recorded_cost = stored([(utc(5, 8), 0.01, 1.01), (utc(5, 9), 0.02, 1.03)])
    current = [bch("2026-11-05T00:00:01-08:00", 0.1, 0.01), bch("2026-11-05T01:00:01-08:00", 0.2, 0.02)]

    _, _, changed = merge(current, window, recorded_energy, recorded_cost, 10.0, 1.0)

    assert not changed


def test_a_revised_reading_updates_that_hour_and_every_later_total() -> None:
    window = utc(5, 8)
    recorded_energy = stored([(utc(5, 8), 0.14, 10.14), (utc(5, 9), 0.2, 10.34)])
    recorded_cost = stored([(utc(5, 8), 0.01, 1.01), (utc(5, 9), 0.02, 1.03)])
    current = [bch("2026-11-05T00:00:01-08:00", 0.34, 0.01), bch("2026-11-05T01:00:01-08:00", 0.2, 0.02)]

    energy, _, changed = merge(current, window, recorded_energy, recorded_cost, 10.0, 1.0)

    assert changed
    assert [round(r["sum"], 2) for r in energy] == [10.34, 10.54]


def test_new_hours_are_appended() -> None:
    window = utc(5, 8)
    recorded_energy = stored([(utc(5, 8), 0.1, 10.1)])
    recorded_cost = stored([(utc(5, 8), 0.01, 1.01)])
    current = [bch("2026-11-05T00:00:01-08:00", 0.1, 0.01), bch("2026-11-05T01:00:01-08:00", 0.5, 0.05)]

    energy, cost, changed = merge(current, window, recorded_energy, recorded_cost, 10.0, 1.0)

    assert changed
    # Only the new hour is written
    assert [round(r["sum"], 2) for r in energy] == [10.6]
    assert [round(r["sum"], 2) for r in cost] == [1.06]


def test_hour_no_longer_reported_keeps_its_recorded_value() -> None:
    """A reading BC Hydro temporarily marks INVALID again must not be erased."""
    window = utc(5, 8)
    recorded_energy = stored([(utc(5, 8), 0.1, 10.1), (utc(5, 9), 0.2, 10.3), (utc(5, 10), 0.3, 10.6)])
    recorded_cost = stored([(utc(5, 8), 0.01, 1.01), (utc(5, 9), 0.02, 1.03), (utc(5, 10), 0.03, 1.06)])
    current = [
        bch("2026-11-05T00:00:01-08:00", 0.1, 0.01),
        bch("2026-11-05T01:00:01-08:00", 0.0, 0.0, quality="INVALID"),
        bch("2026-11-05T02:00:01-08:00", 0.3, 0.03),
    ]

    energy, _, changed = merge(current, window, recorded_energy, recorded_cost, 10.0, 1.0)

    assert not changed
    assert energy == []


def test_hours_before_the_window_are_ignored() -> None:
    window = utc(5, 8)
    current = [bch("2026-11-04T23:00:01-08:00", 9.9), bch("2026-11-05T00:00:01-08:00", 0.1)]

    energy, _, _ = merge(current, window, {}, {}, 10.0, 1.0)

    assert [r["start"] for r in energy] == [utc(5, 8)]
    assert energy[0]["sum"] == pytest.approx(10.1)


def test_malformed_entries_are_skipped_or_costed_at_zero() -> None:
    window = utc(5, 8)
    current = [
        bch("not a timestamp", 1.0),
        {"date_time": "2026-11-05T00:00:01-08:00", "value": 0.2, "cost": "n/a", "quality": "ACTUAL"},
    ]

    energy, cost, changed = merge(current, window, {}, {}, 0.0, 0.0)

    assert changed
    assert [r["state"] for r in energy] == [0.2]
    assert [r["state"] for r in cost] == [0.0]


async def test_window_continues_from_the_hour_before_it(hass) -> None:
    """The running total resumes from the last row recorded before the window."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from custom_components.bchydro.statistics import (
        LEGACY_STATISTICS,
        _get_stored_window,
    )

    def row(start: datetime, state: float, total: float) -> dict:
        return {"start": start.timestamp(), "state": state, "sum": total}

    rows = {
        LEGACY_STATISTICS.energy_id: [row(utc(5, 6), 0.1, 9.9), row(utc(5, 7), 0.1, 10.0), row(utc(5, 8), 0.2, 10.2)],
        LEGACY_STATISTICS.cost_id: [row(utc(5, 7), 0.01, 1.0), row(utc(5, 8), 0.02, 1.02)],
    }
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value=rows)
    with patch("custom_components.bchydro.statistics.get_instance", return_value=recorder):
        energy, cost = await _get_stored_window(
            hass, (LEGACY_STATISTICS.energy_id, LEGACY_STATISTICS.cost_id), utc(5, 8)
        )

    assert (energy.base, cost.base) == (10.0, 1.0)
    assert list(energy.hours) == [utc(5, 8)] and list(cost.hours) == [utc(5, 8)]


def test_estimated_readings_are_recorded_and_later_corrected() -> None:
    """BC Hydro marks some hours ESTIMATED, sometimes for good (it bills on them).

    0.2.1 to 0.3.0 rebuilt only ACTUAL hours, so on one account 108 estimated
    hours (32.67 kWh over Nov 21-30 2026) never reached the Energy dashboard.
    They are readings like any other; an ACTUAL value later replaces them.
    """
    window = utc(5, 8)
    estimated = [
        bch("2026-11-05T00:00:01-08:00", 0.1, 0.01),
        bch("2026-11-05T01:00:01-08:00", 0.5, 0.05, quality="ESTIMATED"),
    ]

    rows, changed = _merge_window(
        estimated, window, (StoredSeries({}, 10.0), StoredSeries({}, 1.0)), hour_value_and_cost
    )
    assert changed
    assert [r["state"] for r in rows[0]] == [0.1, 0.5]

    # BC Hydro later finalises the estimate
    recorded = {r["start"]: StoredHour(r["state"], r["sum"]) for r in rows[0]}
    recorded_cost = {r["start"]: StoredHour(r["state"], r["sum"]) for r in rows[1]}
    final = [bch("2026-11-05T00:00:01-08:00", 0.1, 0.01), bch("2026-11-05T01:00:01-08:00", 0.4, 0.04)]
    rows, changed = _merge_window(
        final, window, (StoredSeries(recorded, 10.0), StoredSeries(recorded_cost, 1.0)), hour_value_and_cost
    )
    assert changed
    assert [(r["state"], round(r["sum"], 2)) for r in rows[0]] == [(0.4, 10.5)]


def test_hour_not_reported_keeps_the_usage_its_total_shows() -> None:
    """An hour BC Hydro leaves out keeps its total's step, whatever its state says.

    Another import tool can leave a state that is not the hour's usage; the
    Energy dashboard reads the totals, so the rebuilt totals must follow them.
    """
    window = utc(5, 8)
    recorded_energy = stored([(utc(5, 8), -9.0, 10.1), (utc(5, 9), -7.0, 10.3), (utc(5, 10), 0.0, 10.6)])
    recorded_cost = stored([(utc(5, 8), 0.01, 1.01), (utc(5, 9), 0.02, 1.03), (utc(5, 10), 0.03, 1.06)])
    # BC Hydro serves only the last hour, with a revised value
    current = [bch("2026-11-05T02:00:01-08:00", 0.5, 0.05)]

    energy, _, changed = merge(current, window, recorded_energy, recorded_cost, 10.0, 1.0)

    assert changed
    assert [(r["start"], round(r["state"], 2), round(r["sum"], 2)) for r in energy] == [
        (utc(5, 8), 0.1, 10.1),
        (utc(5, 9), 0.2, 10.3),
        (utc(5, 10), 0.5, 10.8),
    ]
