"""Statistics recorder for BC Hydro hourly data."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant

from .const import BC_TIME_ZONE, DOMAIN

_LOGGER = logging.getLogger(__name__)

STATISTIC_ID_ENERGY = f"{DOMAIN}:energy_consumption"
STATISTIC_ID_COST = f"{DOMAIN}:energy_cost"
#: Energy the meter sent back to the grid (net metering customers only)
STATISTIC_ID_GENERATION = f"{DOMAIN}:energy_generation"

#: Tier BC Hydro reports net-metered export under, in the consumption XML
GENERATION_TIER = "GENERATION"


class AccountStatistics(NamedTuple):
    """The statistics one BC Hydro account writes to.

    Every config entry owns its own pair of statistic ids: two accounts sharing
    them would interleave their cumulative sums and produce nonsense (including
    negative consumption) in the Energy dashboard.
    """

    energy_id: str
    cost_id: str
    label: str = ""


#: Ids used before accounts could be told apart. The first configured account
#: keeps them so existing history and Energy dashboard settings still resolve.
LEGACY_STATISTICS = AccountStatistics(STATISTIC_ID_ENERGY, STATISTIC_ID_COST)


def account_statistics(suffix: str = "", label: str = "") -> AccountStatistics:
    """Return the statistics an account writes to.

    Args:
        suffix: Empty for the first configured account (keeps the original ids),
            otherwise an opaque per-account token.
        label: Human readable account name, shown in the statistics list.
    """
    if not suffix:
        return AccountStatistics(STATISTIC_ID_ENERGY, STATISTIC_ID_COST, label)
    return AccountStatistics(
        f"{STATISTIC_ID_ENERGY}_{suffix}", f"{STATISTIC_ID_COST}_{suffix}", label
    )


def generation_statistic_id(stats: AccountStatistics = LEGACY_STATISTICS) -> str:
    """Id of the statistic holding the energy an account sent to the grid.

    Derived from the consumption id, so each account keeps its own (and the first
    account gets the plain ``bchydro:energy_generation``).
    """
    return stats.energy_id.replace(STATISTIC_ID_ENERGY, STATISTIC_ID_GENERATION, 1)


async def async_cleanup_future_statistics(
    hass: HomeAssistant, stats: AccountStatistics = LEGACY_STATISTICS
) -> int:
    """Check for statistics with future timestamps (corrupted data).

    Returns the number of corrupted records found.
    If corrupted records are found, user needs to clear them via Developer Tools.
    """
    now = datetime.now(tz=timezone.utc)
    recorder = get_instance(hass)

    # Get all statistics for our IDs
    existing_stats = await recorder.async_add_executor_job(
        statistics_during_period,
        hass,
        now - timedelta(days=365),  # Look back a year
        now + timedelta(days=365),  # Look forward a year to find future entries
        {stats.energy_id, stats.cost_id},
        "hour",
        None,
        {"sum"},
    )

    # Find future timestamps
    future_count = 0
    for stat_id in [stats.energy_id, stats.cost_id]:
        if stat_id in existing_stats:
            for stat in existing_stats[stat_id]:
                stat_time = datetime.fromtimestamp(stat["start"], tz=timezone.utc)
                if stat_time > now:
                    future_count += 1

    if future_count > 0:
        _LOGGER.error(
            "Found %d statistics records with future timestamps blocking imports. "
            "Please clear bchydro statistics via Developer Tools > Statistics > "
            "search 'bchydro' > click each statistic > 'Clear statistics' button.",
            future_count,
        )

    return future_count


def _build_statistics_metadata(
    stats: AccountStatistics = LEGACY_STATISTICS,
) -> tuple[StatisticMetaData, StatisticMetaData]:
    """Build metadata for energy and cost statistics."""
    named = f" ({stats.label})" if stats.label else ""

    energy_meta: StatisticMetaData = {
        "has_mean": False,
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
        "name": f"BC Hydro Energy Consumption{named}",
        "source": DOMAIN,
        "statistic_id": stats.energy_id,
        "unit_class": "energy",
        "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
    }

    cost_meta: StatisticMetaData = {
        "has_mean": False,
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
        "name": f"BC Hydro Energy Cost{named}",
        "source": DOMAIN,
        "statistic_id": stats.cost_id,
        "unit_class": None,
        "unit_of_measurement": "CAD",
    }

    return energy_meta, cost_meta


async def _get_last_statistics_state(
    hass: HomeAssistant, stats: AccountStatistics = LEGACY_STATISTICS
) -> tuple[float, float, datetime | None]:
    """Get the last recorded statistics state.

    Returns:
        Tuple of (last_energy_sum, last_cost_sum, last_timestamp)
    """
    last_stats_energy = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, stats.energy_id, True, {"sum"}
    )
    last_stats_cost = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, stats.cost_id, True, {"sum"}
    )

    cumulative_sum_energy = 0.0
    cumulative_sum_cost = 0.0
    last_timestamp = None

    if stats.energy_id in last_stats_energy and last_stats_energy[stats.energy_id]:
        last_stat = last_stats_energy[stats.energy_id][0]
        cumulative_sum_energy = last_stat.get("sum", 0.0)
        last_timestamp = datetime.fromtimestamp(last_stat["start"], tz=timezone.utc)
        _LOGGER.debug(
            "Found existing energy statistics: sum=%.2f kWh, last=%s",
            cumulative_sum_energy,
            last_timestamp.isoformat(),
        )

    if stats.cost_id in last_stats_cost and last_stats_cost[stats.cost_id]:
        last_stat = last_stats_cost[stats.cost_id][0]
        cumulative_sum_cost = last_stat.get("sum", 0.0)
        _LOGGER.debug("Found existing cost statistics: sum=$%.2f", cumulative_sum_cost)

    return cumulative_sum_energy, cumulative_sum_cost, last_timestamp


async def _get_earliest_statistics_timestamp(
    hass: HomeAssistant, stats: AccountStatistics = LEGACY_STATISTICS
) -> datetime | None:
    """Get the earliest recorded statistics timestamp.

    Returns:
        The earliest timestamp or None if no statistics exist.
    """
    recorder = get_instance(hass)
    now = datetime.now(tz=timezone.utc)

    # Get statistics for the past year to find the earliest
    existing_stats = await recorder.async_add_executor_job(
        statistics_during_period,
        hass,
        now - timedelta(days=365),
        now,
        {stats.energy_id},
        "hour",
        None,
        {"sum"},
    )

    if stats.energy_id not in existing_stats or not existing_stats[stats.energy_id]:
        return None

    # Find the earliest timestamp
    earliest_timestamp = None
    for stat in existing_stats[stats.energy_id]:
        stat_time = datetime.fromtimestamp(stat["start"], tz=timezone.utc)
        if earliest_timestamp is None or stat_time < earliest_timestamp:
            earliest_timestamp = stat_time

    return earliest_timestamp


async def _clear_statistics(
    hass: HomeAssistant, stats: AccountStatistics = LEGACY_STATISTICS
) -> None:
    """Clear all BC Hydro statistics to allow fresh import.

    This is used when the user requests more historical data than currently exists.
    """
    import asyncio

    recorder = get_instance(hass)
    clear_done = asyncio.Event()

    def on_clear_done() -> None:
        # Callback runs on recorder thread, need to safely set event on main loop
        hass.loop.call_soon_threadsafe(clear_done.set)

    _LOGGER.info("Clearing existing BC Hydro statistics for fresh import")
    recorder.async_clear_statistics(
        [stats.energy_id, stats.cost_id, generation_statistic_id(stats)],
        on_done=on_clear_done,
    )

    # Wait for clear to complete (with timeout)
    try:
        await asyncio.wait_for(clear_done.wait(), timeout=30.0)
        _LOGGER.info("Successfully cleared existing statistics")
    except asyncio.TimeoutError:
        _LOGGER.warning("Timeout waiting for statistics clear to complete")


def _convert_hourly_data_to_statistics(
    hourly_data: list[dict[str, Any]],
    cumulative_sum_energy: float,
    cumulative_sum_cost: float,
    last_timestamp: datetime | None,
) -> tuple[list[StatisticData], list[StatisticData], float, float]:
    """Convert BC Hydro hourly data to HA statistics format.

    Args:
        hourly_data: Raw hourly data from BC Hydro API
        cumulative_sum_energy: Starting cumulative energy sum
        cumulative_sum_cost: Starting cumulative cost sum
        last_timestamp: Skip entries at or before this timestamp

    Returns:
        Tuple of (energy_stats, cost_stats, final_energy_sum, final_cost_sum)
    """
    statistics_energy = []
    statistics_cost = []
    skipped_count = 0
    invalid_count = 0

    # Log data quality transition to debug freshness issue
    if hourly_data:
        # Find last ACTUAL entry and first INVALID entry
        last_actual = None
        first_invalid = None
        for e in hourly_data:
            quality = e.get("quality")
            if quality == "ACTUAL":
                last_actual = e
            elif quality == "INVALID" and first_invalid is None:
                first_invalid = e

        if last_actual:
            _LOGGER.debug(
                "Last ACTUAL data from API: %s value=%s cost=%s",
                last_actual.get("date_time"),
                last_actual.get("value"),
                last_actual.get("cost"),
            )
        if first_invalid:
            _LOGGER.debug(
                "First INVALID data from API: %s",
                first_invalid.get("date_time"),
            )

    for entry in hourly_data:
        try:
            # Skip INVALID quality entries - BC Hydro marks data as INVALID until
            # it's been validated/processed (typically 1.5-2 days after the actual
            # reading). These entries have value=0.0 and cannot be used. The website
            # may show provisional data that the API doesn't expose as ACTUAL.
            if entry.get("quality") == "INVALID":
                invalid_count += 1
                continue

            timestamp_str = entry.get("date_time")
            if not timestamp_str:
                continue

            # Parse ISO format timestamp
            timestamp = datetime.fromisoformat(timestamp_str)

            # Normalize to top of the hour (HA requirement for statistics)
            timestamp = timestamp.replace(minute=0, second=0, microsecond=0)

            # Skip if we've already recorded this timestamp
            if last_timestamp and timestamp <= last_timestamp:
                skipped_count += 1
                continue

            consumption = entry.get("value", 0) or 0
            cost = entry.get("cost", 0) or 0
            try:
                cost = float(cost)
            except (ValueError, TypeError):
                cost = 0.0

            cumulative_sum_energy += consumption
            cumulative_sum_cost += cost

            statistics_energy.append(
                StatisticData(start=timestamp, sum=cumulative_sum_energy, state=consumption)
            )
            statistics_cost.append(
                StatisticData(start=timestamp, sum=cumulative_sum_cost, state=cost)
            )

        except (ValueError, TypeError) as err:
            _LOGGER.warning("Failed to parse timestamp %s: %s", entry.get("date_time"), err)
            continue

    if invalid_count > 0:
        _LOGGER.debug(
            "Skipped %d INVALID quality records (BC Hydro has ~1.5-2 day data lag)",
            invalid_count,
        )
    if skipped_count > 0:
        _LOGGER.debug("Skipped %d records (already recorded)", skipped_count)

    return statistics_energy, statistics_cost, cumulative_sum_energy, cumulative_sum_cost


# BC Hydro corrects data it already published: it relabelled the hours around
# its November 2026 clock change days later, and revised whole days of readings
# (Oct 23-26 and Nov 4 2026, by up to 4.8 kWh a day) more than two weeks after
# first publishing them. Every import rebuilds this many days before the last
# recorded hour from BC Hydro's current data, so corrections reach the Energy
# dashboard.
REWRITE_DAYS = 30


class StoredHour(NamedTuple):
    """One recorded hour of a statistic."""

    state: float
    sum: float


class StoredSeries(NamedTuple):
    """One statistic's recorded hours in a window, and its sum just before it."""

    hours: dict[datetime, StoredHour]
    base: float


async def _get_stored_window(
    hass: HomeAssistant, statistic_ids: Sequence[str], window_start: datetime
) -> list[StoredSeries]:
    """Read recorded hours from window_start on, and the sums just before it.

    Returns one StoredSeries per statistic, in the order the ids were given.
    """
    # A few days before the window, to find the last sum preceding it
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        window_start - timedelta(days=3),
        None,
        set(statistic_ids),
        "hour",
        None,
        {"state", "sum"},
    )

    def split(statistic_id: str) -> StoredSeries:
        hours: dict[datetime, StoredHour] = {}
        base: float | None = None
        for row in rows.get(statistic_id, []):
            start = datetime.fromtimestamp(row["start"], tz=timezone.utc)
            if start < window_start:
                base = float(row.get("sum") or 0.0)
            else:
                hours[start] = StoredHour(float(row.get("state") or 0.0), float(row.get("sum") or 0.0))
        if base is None:
            # Nothing recorded before the window (it starts at the first hour):
            # continue from whatever total the first hour was recorded on top of
            first = hours[min(hours)] if hours else None
            base = first.sum - first.state if first else 0.0
        return StoredSeries(hours, base)

    return [split(statistic_id) for statistic_id in statistic_ids]


def hour_value(entry: dict[str, Any]) -> tuple[float, ...]:
    """An hour's energy, for a statistic recorded on its own."""
    return (float(entry.get("value") or 0),)


def hour_value_and_cost(entry: dict[str, Any]) -> tuple[float, ...]:
    """An hour's energy and cost, for the consumption and cost statistics."""
    try:
        cost = float(entry.get("cost") or 0)
    except (TypeError, ValueError):
        cost = 0.0
    return float(entry.get("value") or 0), cost


def _merge_window(
    hourly_data: list[dict[str, Any]],
    window_start: datetime,
    stored: Sequence[StoredSeries],
    read: Callable[[dict[str, Any]], tuple[float, ...]] = hour_value,
) -> tuple[list[list[StatisticData]], bool]:
    """Rebuild the window's hours of one or more statistics from BC Hydro's data.

    read turns one BC Hydro hour into a value for each statistic in stored, in
    the same order. The first statistic decides which hours exist; the others
    (cost, for consumption) follow it, as 0 where nothing was recorded.

    BC Hydro's readings (ACTUAL or ESTIMATED) win; an hour BC Hydro reports as
    INVALID again keeps its recorded value, so a temporary INVALID never erases
    history. Sums
    are recomputed from the last recorded sum before the window.

    Returns:
        (rows for each statistic, whether anything differs from what is
        recorded). The rows start at the first hour that differs in any
        statistic: earlier ones are left alone, later ones carry the corrected
        running totals.
    """
    fresh: dict[datetime, tuple[float, ...]] = {}
    for entry in hourly_data:
        # Every reading but BC Hydro's INVALID placeholders: ESTIMATED hours are
        # real (BC Hydro bills on them, sometimes for good) and are replaced
        # here when an ACTUAL value arrives. 0.2.1-0.3.0 dropped them.
        if entry.get("quality") == "INVALID" or not entry.get("date_time"):
            continue
        try:
            start = (
                datetime.fromisoformat(str(entry["date_time"]))
                .replace(minute=0, second=0, microsecond=0)
                .astimezone(timezone.utc)
            )
        except ValueError:
            continue
        if start >= window_start:
            fresh[start] = read(entry)

    rows: list[list[StatisticData]] = [[] for _ in stored]
    totals = [series.base for series in stored]
    # The recorded total before each hour: an hour BC Hydro does not report
    # keeps the usage its total shows (what the Energy dashboard reads), not its
    # state, which another tool may have written as something else.
    recorded = [series.base for series in stored]
    first_change: int | None = None
    for start in sorted(set(fresh) | set(stored[0].hours)):
        kept = []
        for index, series in enumerate(stored):
            hour = series.hours.get(start)
            kept.append(hour.sum - recorded[index] if hour else 0.0)
            if hour:
                recorded[index] = hour.sum
        values = fresh[start] if start in fresh else tuple(kept)
        for index, (series, value) in enumerate(zip(stored, values)):
            totals[index] += value
            old = series.hours.get(start)
            if first_change is None and (
                old is None
                or abs(old.state - value) > 1e-9
                or abs(old.sum - totals[index]) > 1e-6
            ):
                first_change = len(rows[0])
            rows[index].append(StatisticData(start=start, state=value, sum=totals[index]))
    if first_change is None:
        return [[] for _ in stored], False
    return [series_rows[first_change:] for series_rows in rows], True


def _build_generation_metadata(
    stats: AccountStatistics = LEGACY_STATISTICS,
) -> StatisticMetaData:
    """Build metadata for the energy-sent-to-the-grid statistic."""
    named = f" ({stats.label})" if stats.label else ""
    return {
        "has_mean": False,
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
        "name": f"BC Hydro Energy Generation{named}",
        "source": DOMAIN,
        "statistic_id": generation_statistic_id(stats),
        "unit_class": "energy",
        "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
    }


async def _async_import_generation(
    hass: HomeAssistant,
    data: dict[str, Any],
    stats: AccountStatistics,
) -> None:
    """Record the hourly energy the meter sent to the grid.

    BC Hydro includes it in the same consumption response, as a GENERATION
    tier, for net metering accounts; other accounts have no such tier and
    nothing is written. Only hours from the last recorded one minus
    REWRITE_DAYS are rebuilt, like consumption, so corrections are followed.
    """
    points = (data.get("tier_consumption") or {}).get(GENERATION_TIER)
    if not points:
        return

    statistic_id = generation_statistic_id(stats)
    last = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum"}
    )
    last_rows = last.get(statistic_id) or []
    if last_rows:
        last_start = datetime.fromtimestamp(last_rows[0]["start"], tz=timezone.utc)
        window_start = last_start - timedelta(days=REWRITE_DAYS)
        (stored,) = await _get_stored_window(hass, (statistic_id,), window_start)
    else:
        # Nothing recorded yet: start at the first hour BC Hydro sent
        window_start = datetime.min.replace(tzinfo=timezone.utc)
        stored = StoredSeries({}, 0.0)

    (new_rows,), changed = _merge_window(points, window_start, (stored,))
    if not changed:
        _LOGGER.debug("Generation statistics are up to date with BC Hydro")
        return
    _LOGGER.info(
        "Importing %d generation statistics (cumulative: %.2f kWh)",
        len(new_rows),
        new_rows[-1]["sum"],
    )
    async_add_external_statistics(hass, _build_generation_metadata(stats), new_rows)


def _shift_rows(
    rows: Sequence[Mapping[str, Any]], delta: timedelta
) -> list[StatisticData]:
    """Move recorded hours by delta, each keeping its value and running total.

    Nothing is added up again: whatever the stored history holds (a total
    adjusted by hand, a reading that does not match its total) moves as it is,
    so the move cannot create a break that was not there. A position the shift
    leaves behind (the newest hour when moving earlier, the oldest when moving
    later) gets no usage and the total before it, so nothing is counted twice.
    """
    if not rows:
        return []
    old = {
        datetime.fromtimestamp(row["start"], tz=timezone.utc): (
            float(row.get("state") or 0.0),
            float(row.get("sum") or 0.0),
        )
        for row in rows
    }
    first_state, first_sum = old[min(old)]
    # The total before the history began, for a position left behind at the
    # oldest end. Home Assistant counts the oldest hour's usage as its whole
    # total, so that position and the first reading split the first total
    # between them. A state another tool wrote (negative, or more than the
    # whole total) is not a reading: clamped, neither part can go negative.
    total = first_sum - min(max(first_state, 0.0), max(first_sum, 0.0))
    moved = {start + delta: hour for start, hour in old.items()}
    shifted: list[StatisticData] = []
    for start in sorted(set(moved) | set(old)):
        value, total = moved.get(start, (0.0, total))
        shifted.append(StatisticData(start=start, state=value, sum=total))
    return shifted


async def async_shift_statistics(
    hass: HomeAssistant, stats: AccountStatistics, delta: timedelta
) -> int:
    """Move an account's whole recorded history by delta (a home time zone change).

    Returns:
        How many hours were moved.
    """
    metadata_energy, metadata_cost = _build_statistics_metadata(stats)
    series = (
        (stats.energy_id, metadata_energy),
        (stats.cost_id, metadata_cost),
        (generation_statistic_id(stats), _build_generation_metadata(stats)),
    )
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2000, 1, 1, tzinfo=timezone.utc),
        None,
        {statistic_id for statistic_id, _ in series},
        "hour",
        None,
        {"state", "sum"},
    )
    moved = 0
    for statistic_id, metadata in series:
        shifted = _shift_rows(found.get(statistic_id, []), delta)
        if shifted:
            async_add_external_statistics(hass, metadata, shifted)
            moved = max(moved, len(found[statistic_id]))
    _LOGGER.info("Moved %d recorded hours by %s for the home's time zone", moved, delta)
    return moved


async def async_import_statistics(
    hass: HomeAssistant,
    api_client: Any,
    historical_days: int,
    stats: AccountStatistics = LEGACY_STATISTICS,
) -> None:
    """Import statistics for the Energy Dashboard.

    This function fetches only the data needed and imports it into HA's statistics.
    It's optimized to minimize API calls and data transfer:
    - If existing stats: only fetches since last recorded timestamp
    - If no stats: fetches full historical_days for initial import
    - If user wants more history: clears and re-fetches

    Args:
        hass: Home Assistant instance
        api_client: BC Hydro API client
        historical_days: Number of days of history to maintain
        stats: The statistic ids this account writes to
    """
    try:
        # BC Hydro operates on BC time (UTC-8/-7 until March 2026, UTC-7 since)
        pacific_tz = ZoneInfo(BC_TIME_ZONE)
        now = datetime.now(tz=pacific_tz)
        full_history_start = now - timedelta(days=historical_days)

        _LOGGER.debug(
            "Statistics import started: now=%s, historical_days=%d",
            now.isoformat(),
            historical_days,
        )

        # Check existing statistics to determine what we need
        cumulative_energy, cumulative_cost, last_timestamp = await _get_last_statistics_state(
            hass, stats
        )
        earliest_existing = await _get_earliest_statistics_timestamp(hass, stats)

        _LOGGER.debug(
            "Existing stats state: last_timestamp=%s, earliest=%s, energy_sum=%.2f, cost_sum=%.2f",
            last_timestamp.isoformat() if last_timestamp else "None",
            earliest_existing.isoformat() if earliest_existing else "None",
            cumulative_energy,
            cumulative_cost,
        )

        # Determine optimal fetch range
        if earliest_existing and full_history_start < earliest_existing:
            # User wants more history than we have - clear and re-fetch
            _LOGGER.info(
                "User requested %d days of history, but existing stats only go back to %s. "
                "Will clear and re-fetch full history.",
                historical_days,
                earliest_existing.date().isoformat(),
            )
            await _clear_statistics(hass, stats)
            fetch_start = full_history_start
            last_timestamp = None
            cumulative_energy, cumulative_cost = 0.0, 0.0
            _LOGGER.debug("Fetch mode: FULL HISTORY (cleared existing)")
        elif last_timestamp:
            # Have existing stats: fetch the rewrite window before the last
            # recorded hour, plus everything newer
            window_start = (last_timestamp - timedelta(days=REWRITE_DAYS)).replace(
                minute=0, second=0, microsecond=0
            )
            if earliest_existing and window_start < earliest_existing:
                window_start = earliest_existing
            # A day of margin: BC Hydro's day boundaries are not ours
            fetch_start = (window_start - timedelta(days=1)).astimezone(pacific_tz)
            _LOGGER.debug(
                "Fetch mode: REWRITE from %s (last recorded %s) to %s",
                window_start.isoformat(),
                last_timestamp.isoformat(),
                now.isoformat(),
            )
        else:
            # No existing stats - initial import
            fetch_start = full_history_start
            _LOGGER.info(
                "Fetch mode: INITIAL IMPORT (%d days of history)",
                historical_days,
            )

        # Fetch only the data we need
        hourly_data = await api_client.get_consumption_data(
            start_date=fetch_start,
            end_date=now,
            date_range="currentBill",
            granularity="hourly",
        )

        if hourly_data:
            # Energy sent to the grid comes in the same response. A failure here
            # must not hold back consumption, which the Energy dashboard needs most.
            try:
                await _async_import_generation(hass, hourly_data, stats)
            except Exception as gen_err:  # noqa: BLE001
                _LOGGER.warning("Failed to import generation statistics: %s", gen_err)

        if not hourly_data or "hourly_consumption" not in hourly_data:
            _LOGGER.debug("No hourly consumption data returned")
            return

        consumption_list = hourly_data["hourly_consumption"]
        if not consumption_list:
            _LOGGER.debug("Empty hourly consumption list")
            return

        # Analyze data freshness
        actual_records = [e for e in consumption_list if e.get("quality") == "ACTUAL"]
        invalid_records = [e for e in consumption_list if e.get("quality") == "INVALID"]

        # Find the latest ACTUAL record
        latest_actual_ts = None
        if actual_records:
            for record in actual_records:
                ts_str = record.get("date_time")
                if ts_str:
                    try:
                        ts = datetime.fromisoformat(ts_str)
                        if latest_actual_ts is None or ts > latest_actual_ts:
                            latest_actual_ts = ts
                    except ValueError:
                        pass

        first_ts = consumption_list[0].get("date_time", "unknown")
        last_ts = consumption_list[-1].get("date_time", "unknown")
        _LOGGER.debug(
            "API returned %d records (%d ACTUAL, %d INVALID): %s to %s",
            len(consumption_list),
            len(actual_records),
            len(invalid_records),
            first_ts,
            last_ts,
        )
        _LOGGER.debug(
            "Latest ACTUAL data: %s, Last recorded: %s",
            latest_actual_ts.isoformat() if latest_actual_ts else "None",
            last_timestamp.isoformat() if last_timestamp else "None",
        )

        if last_timestamp:
            # Rebuild the window from BC Hydro's current data
            stored_energy, stored_cost = await _get_stored_window(
                hass, (stats.energy_id, stats.cost_id), window_start
            )
            (stats_energy, stats_cost), changed = _merge_window(
                consumption_list,
                window_start,
                (stored_energy, stored_cost),
                hour_value_and_cost,
            )
            if not changed:
                _LOGGER.debug("Statistics are up to date with BC Hydro")
                return
            new_hours = sum(1 for row in stats_energy if row["start"] not in stored_energy.hours)
            _LOGGER.debug(
                "Rewriting %d hours (%d new) from %s",
                len(stats_energy),
                new_hours,
                window_start.isoformat(),
            )
            final_energy = stats_energy[-1]["sum"] if stats_energy else stored_energy.base
            final_cost = stats_cost[-1]["sum"] if stats_cost else stored_cost.base
        else:
            # Convert hourly data to statistics format
            stats_energy, stats_cost, final_energy, final_cost = (
                _convert_hourly_data_to_statistics(
                    consumption_list,
                    cumulative_energy,
                    cumulative_cost,
                    last_timestamp,
                )
            )

        # Import statistics. Energy and cost rows come from the same readings, so
        # they are always both present or both empty.
        if stats_energy:
            metadata_energy, metadata_cost = _build_statistics_metadata(stats)
            _LOGGER.info(
                "Importing %d energy statistics (cumulative: %.2f kWh)",
                len(stats_energy),
                final_energy,
            )
            async_add_external_statistics(hass, metadata_energy, stats_energy)
            _LOGGER.info(
                "Importing %d cost statistics (cumulative: $%.2f)",
                len(stats_cost),
                final_cost,
            )
            async_add_external_statistics(hass, metadata_cost, stats_cost)
        else:
            _LOGGER.debug(
                "No new statistics to import: conversion returned empty (all records already recorded or filtered)"
            )

    except Exception as err:
        _LOGGER.error("Failed to import statistics: %s", err, exc_info=True)
        raise
