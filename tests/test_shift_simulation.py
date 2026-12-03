"""End-to-end simulation of the home time zone migration on a real recorder.

Synthetic hourly readings for an East Kootenay home (Alberta clock) go through
the real import, the one-time shift and later imports, and every recorded hour
is checked against the reading that belongs to it. Some histories have a state
column that is not the hourly usage (as another import tool left one real
database); there only what the Energy dashboard shows, the steps of the
running total, is checked.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.bchydro.api import relabel_reading_time
from custom_components.bchydro.statistics import (
    LEGACY_STATISTICS,
    _build_statistics_metadata,
    async_import_statistics,
    async_shift_statistics,
)

UTC = timezone.utc
ALBERTA = ZoneInfo("America/Edmonton")
# BC Hydro attaches BC's offset: UTC-8 in winter until March 8 2026, UTC-7 since
BC = ZoneInfo("America/Vancouver")
ENERGY = LEGACY_STATISTICS.energy_id
COST = LEGACY_STATISTICS.cost_id
EARLIER = timedelta(hours=-1)  # BC time -> Alberta time
LATER = timedelta(hours=1)  # Alberta time -> BC time


@pytest.fixture
def mock_recorder_before_hass(async_setup_recorder_instance) -> None:
    """Set the recorder up before hass, as the recorder fixtures require."""


class Meter:
    """An Alberta-clock home's hourly readings, as BC Hydro serves them."""

    def __init__(self, days: int = 10) -> None:
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        # BC Hydro publishes with a lag; the newest day is INVALID padding
        self.last_real = now - timedelta(hours=30)
        self.first = self.last_real - timedelta(days=days) + timedelta(hours=1)
        self.usage: dict[datetime, float] = {}
        self.cost: dict[datetime, float] = {}
        hour = self.first
        index = 0
        while hour <= self.last_real:
            self.usage[hour] = round(0.3 + (index % 24) * 0.05 + (index % 7) * 0.01, 2)
            self.cost[hour] = round(self.usage[hour] * 0.11, 4)
            hour += timedelta(hours=1)
            index += 1
        self.padding_end = now
        self.home_zone: ZoneInfo | None = None  # the integration's setting: None = BC time

    def label(self, instant: datetime) -> str:
        """BC Hydro's label: the home's clock time with BC's offset for that time."""
        clock = instant.astimezone(ALBERTA).replace(tzinfo=BC)
        return relabel_reading_time(clock.isoformat(), 0 if self.home_zone is None else 1)

    async def get_consumption_data(self, start_date: datetime, end_date: datetime, **_: Any) -> dict:
        start = start_date.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        points = []
        hour = max(start, self.first)
        while hour <= self.padding_end:
            real = hour in self.usage
            points.append({
                "date_time": self.label(hour),
                "value": self.usage.get(hour, 0.0),
                "cost": self.cost.get(hour, 0.0),
                # One day estimated, as BC Hydro does when a meter misses a day
                "quality": "INVALID" if not real
                else "ESTIMATED" if hour.date() == (self.first + timedelta(days=4)).date()
                else "ACTUAL",
            })
            hour += timedelta(hours=1)
        return {"hourly_consumption": points, "tier_consumption": {}}

    def placed(self, label_shift: timedelta) -> dict[datetime, float]:
        """Where each reading sits when stored with the given label error."""
        return {hour + label_shift: value for hour, value in self.usage.items()}


async def _recorded(hass: HomeAssistant, statistic_id: str) -> list[tuple[datetime, float, float]]:
    await async_wait_recording_done(hass)
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2000, 1, 1, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return [
        (datetime.fromtimestamp(r["start"], tz=UTC), float(r["state"]), float(r["sum"]))
        for r in rows.get(statistic_id, [])
    ]


def _problems(rows: list[tuple[datetime, float, float]], expected: dict[datetime, float]) -> list[str]:
    """Every way the recorded hours differ from the readings that belong there."""
    problems = []
    for (_, _, before), (start, state, total) in zip(rows, rows[1:]):
        if abs((total - before) - state) > 1e-6:
            problems.append(f"{start:%m-%d %H:%M} state {state} but sum step {total - before:.4f}")
    for start, state, _ in rows:
        want = expected.get(start, 0.0)
        if abs(state - want) > 1e-6:
            problems.append(f"{start:%m-%d %H:%M} has {state}, belongs {want}")
    recorded = {start for start, _, _ in rows}
    first = min(recorded) if recorded else None
    for start in expected:
        if first and start >= first and start not in recorded:
            problems.append(f"{start:%m-%d %H:%M} missing ({expected[start]})")
    return problems


def _window(expected: dict[datetime, float], since: datetime) -> dict[datetime, float]:
    return {hour: value for hour, value in expected.items() if hour >= since}


async def _import(hass: HomeAssistant, meter: Meter, days: int) -> None:
    await async_import_statistics(hass, meter, days, LEGACY_STATISTICS)
    await async_wait_recording_done(hass)


async def _migrate(hass: HomeAssistant, meter: Meter, zone: ZoneInfo | None, delta: timedelta,
                   days: int, wait_for_shift: bool = True) -> None:
    """What async_setup_entry does after the option changes: shift, then refresh."""
    meter.home_zone = zone
    await async_shift_statistics(hass, LEGACY_STATISTICS, delta)
    if wait_for_shift:
        await async_wait_recording_done(hass)
    await _import(hass, meter, days)


def _visible(meter: Meter, placed_at: timedelta) -> dict[datetime, float]:
    """The readings the dashboard can show where they belong.

    The oldest one has no total before it, so the dashboard never showed it; with
    a corrupt state its usage is unknown and the move records it as 0.
    """
    return {hour + placed_at: value for hour, value in meter.usage.items() if hour != meter.first}


def _dashboard_problems(
    rows: list[tuple[datetime, float, float]], expected: dict[datetime, float]
) -> list[str]:
    """What the Energy dashboard shows: each hour's step in the running total."""
    problems = []
    for (_, _, before), (start, _, total) in zip(rows, rows[1:]):
        want = expected.get(start, 0.0)
        if abs((total - before) - want) > 1e-6:
            problems.append(f"{start:%m-%d %H:%M} shows {total - before:.4f}, belongs {want}")
    return problems


async def _corrupt_state_column(hass: HomeAssistant) -> None:
    """Keep the sums, make state = sum - newest total (cumulative, mostly negative)."""
    rows = await _recorded(hass, ENERGY)
    anchor = rows[-1][2]
    energy_meta, _ = _build_statistics_metadata(LEGACY_STATISTICS)
    async_add_external_statistics(
        hass,
        energy_meta,
        [{"start": start, "state": total - anchor, "sum": total} for start, _, total in rows],
    )
    await async_wait_recording_done(hass)


async def test_moving_to_alberta_time_keeps_every_reading_once(recorder_mock, hass) -> None:
    meter = Meter()
    await _import(hass, meter, 7)
    # BC setting: each Alberta reading lands an hour late, which the move fixes
    rows = await _recorded(hass, ENERGY)
    assert _problems(rows, _window(meter.placed(LATER), rows[0][0])) == []

    await _migrate(hass, meter, ALBERTA, EARLIER, 7)

    rows = await _recorded(hass, ENERGY)
    assert _problems(rows, _window(meter.placed(timedelta(0)), rows[0][0])) == []
    cost = await _recorded(hass, COST)
    assert _problems(cost, _window(dict(meter.cost), cost[0][0])) == []


async def test_moving_then_asking_for_more_days(recorder_mock, hass) -> None:
    """Raising the history from 7 to 14 days clears and refetches everything."""
    meter = Meter()
    await _import(hass, meter, 7)
    await _migrate(hass, meter, ALBERTA, EARLIER, 7)
    await _import(hass, meter, 14)

    rows = await _recorded(hass, ENERGY)
    assert rows[0][0] == meter.first  # all ten days came back
    assert _problems(rows, meter.placed(timedelta(0))) == []


async def test_moving_and_asking_for_more_days_in_one_save(recorder_mock, hass) -> None:
    """Both options changed together: one reload shifts, then imports 14 days."""
    meter = Meter()
    await _import(hass, meter, 7)
    await _migrate(hass, meter, ALBERTA, EARLIER, 14)

    rows = await _recorded(hass, ENERGY)
    assert _problems(rows, meter.placed(timedelta(0))) == []


async def test_moving_there_and_back(recorder_mock, hass) -> None:
    meter = Meter()
    await _import(hass, meter, 7)
    await _migrate(hass, meter, ALBERTA, EARLIER, 7)
    await _migrate(hass, meter, None, LATER, 7)

    rows = await _recorded(hass, ENERGY)
    assert _problems(rows, _window(meter.placed(LATER), rows[0][0])) == []


async def test_refresh_reading_before_the_shift_is_written(recorder_mock, hass) -> None:
    """The refresh reads the recorder without waiting for the shift's queued write."""
    meter = Meter()
    await _import(hass, meter, 7)
    await _migrate(hass, meter, ALBERTA, EARLIER, 7, wait_for_shift=False)

    rows = await _recorded(hass, ENERGY)
    assert _problems(rows, _window(meter.placed(timedelta(0)), rows[0][0])) == []


@pytest.mark.parametrize("delta", [EARLIER, LATER], ids=["to_alberta", "to_bc"])
async def test_the_shift_alone_keeps_the_dashboard_with_a_corrupt_state(
    recorder_mock, hass, delta
) -> None:
    """Right after the move, before any refresh rewrites the last 30 days."""
    meter = Meter(days=60)
    meter.home_zone = None if delta == EARLIER else ALBERTA
    stored_at = LATER if delta == EARLIER else timedelta(0)
    await _import(hass, meter, 90)
    await _corrupt_state_column(hass)

    await async_shift_statistics(hass, LEGACY_STATISTICS, delta)

    rows = await _recorded(hass, ENERGY)
    assert _dashboard_problems(rows, _visible(meter, stored_at + delta)) == []


@pytest.mark.parametrize("served_days", [32, 10], ids=["served_32_days", "served_10_days"])
@pytest.mark.parametrize("delta", [EARLIER, LATER], ids=["to_alberta", "to_bc"])
async def test_dashboard_after_moving_a_history_with_a_corrupt_state(
    recorder_mock, hass, delta, served_days
) -> None:
    """60 days recorded; BC Hydro may serve less than the 30-day rewrite window."""
    meter = Meter(days=60)
    # Start on the other setting, so the move is one a user can make
    meter.home_zone = None if delta == EARLIER else ALBERTA
    stored_at = LATER if delta == EARLIER else timedelta(0)
    await _import(hass, meter, 90)
    await _corrupt_state_column(hass)
    expected = _visible(meter, stored_at + delta)
    meter.first = meter.last_real - timedelta(days=served_days)

    await _migrate(hass, meter, ALBERTA if delta == EARLIER else None, delta, 7)

    rows = await _recorded(hass, ENERGY)
    assert rows[0][0] <= meter.last_real - timedelta(days=59)  # old history kept
    problems = _dashboard_problems(rows, expected)
    assert problems == [], f"{len(problems)} problems, first: {problems[:3]}"


async def test_moving_with_history_across_bcs_last_clock_change(recorder_mock, hass, freezer) -> None:
    """Ten days around March 8 2026, when BC and Alberta both moved to permanent time.

    BC Hydro's offset changes from -08:00 to -07:00 inside the history, and
    Alberta's from -07:00 to -06:00 an hour earlier, so an Alberta reading is
    an hour late on the BC setting on either side of the change.
    """
    freezer.move_to("2026-03-13 18:00:00+00:00")
    meter = Meter()
    assert meter.first < datetime(2026, 3, 8, 9, tzinfo=UTC) < meter.last_real
    assert meter.label(meter.first).endswith("-08:00")
    assert meter.label(meter.last_real).endswith("-07:00")
    await _import(hass, meter, 7)
    rows = await _recorded(hass, ENERGY)
    assert _problems(rows, _window(meter.placed(LATER), rows[0][0])) == []

    await _migrate(hass, meter, ALBERTA, EARLIER, 7)

    rows = await _recorded(hass, ENERGY)
    assert _problems(rows, _window(meter.placed(timedelta(0)), rows[0][0])) == []
