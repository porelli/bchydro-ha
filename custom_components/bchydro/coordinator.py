"""DataUpdateCoordinator for BC Hydro."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    TimestampDataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api import BCHydroApiClient, BCHydroApiError, BCHydroAuthError
from .const import (
    BC_TIME_ZONE,
    CONF_DAILY_CHECK_TIME,
    CONF_HOME_TIME_ZONE,
    HOME_TIME_ZONES,
    HOME_TZ_BC,
    CONF_DAILY_RETRY,
    CONF_UPDATE_INTERVAL,
    CONF_UPDATE_MODE,
    DEFAULT_DAILY_CHECK_TIME,
    DOMAIN,
    KEEPALIVE_MAX_UPDATE_INTERVAL_MINUTES,
    UPDATE_INTERVAL_MINUTES,
    UPDATE_MODE_DAILY,
    UPDATE_MODE_INTERVAL,
)
from .peak_saver import (
    latest_result,
    parse_event_info,
    parse_rewards,
    parse_scheduled_events,
    read_timeline,
)
from .schedule import (
    ArrivalTracker,
    has_latest_batch,
    newest_actual_reading,
    next_daily_check,
    parse_check_time,
    parse_retry,
    summarize,
)
from .statistics import (
    account_statistics,
    async_import_statistics,
    async_cleanup_future_statistics,
)

_LOGGER = logging.getLogger(__name__)

ARRIVALS_STORAGE_VERSION = 1


def arrivals_storage_key(entry_id: str) -> str:
    """Storage key of the arrival history of one config entry."""
    return f"{DOMAIN}.arrivals.{entry_id}"


FAILURE_STORAGE_VERSION = 1


def failure_storage_key(entry_id: str) -> str:
    """Storage key of when one config entry stopped getting data."""
    return f"{DOMAIN}.failing.{entry_id}"


def resolve_update_mode(options: dict[str, Any]) -> str:
    """The configured schedule; entries from before it existed get one picked.

    Someone who chose a non-default polling interval keeps polling at it;
    everyone else moves to the daily schedule.
    """
    mode = options.get(CONF_UPDATE_MODE)
    if mode in (UPDATE_MODE_DAILY, UPDATE_MODE_INTERVAL):
        return str(mode)
    interval = options.get(CONF_UPDATE_INTERVAL, UPDATE_INTERVAL_MINUTES)
    if interval != UPDATE_INTERVAL_MINUTES:
        return UPDATE_MODE_INTERVAL
    return UPDATE_MODE_DAILY


# Passed as a placeholder: hassfest does not allow URLs inside translations
ISSUE_TRACKER_URL = "https://github.com/porelli/bchydro-ha/issues"


class BCHydroDataUpdateCoordinator(TimestampDataUpdateCoordinator):
    """Class to manage fetching BC Hydro data.

    Timestamped so that diagnostics can report when data last arrived.
    """

    config_entry: ConfigEntry

    # Home Assistant stops scheduling refreshes as soon as ConfigEntryAuthFailed is
    # raised, and only a manual reauthentication brings the integration back. BC
    # Hydro's login flow fails for plenty of reasons that look like an auth problem
    # (maintenance pages, SSO hiccups), so require several consecutive failures
    # before demanding the user's attention. Logins turned away by BC Hydro's bot
    # protection are not counted at all (BCHydroLoginBlockedError is transient).
    MAX_CONSECUTIVE_AUTH_FAILURES = 3

    # Failures that are not about the password only mark the sensors unavailable
    # and write to the log, which is easy to miss. Once data has been missing
    # this long, also raise an issue under Settings > System > Repairs.
    REPAIR_ISSUE_AFTER = timedelta(hours=3)
    # An outage this long is an error, not a warning: the issue says so, and the
    # log gets an ERROR line once a day while it lasts. The start of the outage
    # is stored, so setup retries and restarts do not start the count again.
    REPAIR_ERROR_AFTER = timedelta(days=1)
    ERROR_LOG_EVERY = timedelta(days=1)

    def __init__(
        self,
        hass: HomeAssistant,
        client: BCHydroApiClient,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        update_interval_minutes = entry.options.get(
            CONF_UPDATE_INTERVAL, UPDATE_INTERVAL_MINUTES
        )
        self.update_mode = resolve_update_mode(dict(entry.options))
        self.interval_minutes = int(update_interval_minutes)
        self.daily_check_time = parse_check_time(
            entry.options.get(CONF_DAILY_CHECK_TIME, DEFAULT_DAILY_CHECK_TIME)
        )
        self.daily_retry = parse_retry(entry.options.get(CONF_DAILY_RETRY))
        if self.update_mode == UPDATE_MODE_DAILY:
            # Replaced after every refresh by the next check of the schedule
            update_interval_minutes = 60

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=update_interval_minutes),
            config_entry=entry,
        )
        self.client = client
        self._historical_fetched = False  # Track if we've fetched historical data
        self.consecutive_auth_failures = 0
        self.failing_since: datetime | None = None
        self._failure_logged_at: datetime | None = None
        self._failure_store: Store[dict[str, Any]] = Store(
            hass, FAILURE_STORAGE_VERSION, failure_storage_key(entry.entry_id)
        )
        self.next_check: datetime | None = None
        # Daily breakdown from the last successful fetch, reused when a fetch
        # fails so "yesterday" does not blank out for a retry interval
        self._last_consumption: dict[str, Any] = {}
        # Peak Saver results from the last successful read of the timeline, and
        # the baseline details already fetched, by event id (they never change)
        self._last_peak_saver: dict[str, Any] = {}
        self._peak_saver_details: dict[str, dict[str, Any]] = {}
        # Warn once per run of failures, not on every update
        self._peak_saver_failing = False
        # Set when a check got the profile but not everything else; the daily
        # schedule then retries instead of waiting for tomorrow
        self._check_incomplete = False
        self.arrivals = ArrivalTracker()
        self._arrivals_store: Store[dict[str, Any]] = Store(
            hass, ARRIVALS_STORAGE_VERSION, arrivals_storage_key(entry.entry_id)
        )
        # Each configured account keeps its statistics separate; the first one
        # configured keeps the original ids (see statistics.account_statistics).
        self.statistics = account_statistics(
            entry.data.get("statistic_suffix", ""),
            entry.data.get("account_label", ""),
        )

    @property
    def day_zone(self) -> tzinfo:
        """The home's time zone, which BC Hydro's days (and the bill) follow."""
        home = self.config_entry.options.get(CONF_HOME_TIME_ZONE, HOME_TZ_BC)
        return ZoneInfo(HOME_TIME_ZONES.get(home, BC_TIME_ZONE))

    def _calculate_daily_from_hourly(
        self, hourly_data: list[dict[str, Any]], zone: tzinfo | None = None
    ) -> list[dict[str, Any]]:
        """Calculate daily consumption from hourly data.

        Args:
            hourly_data: List of hourly consumption records

        Returns:
            List of daily consumption records with the same format as BC Hydro's daily API
        """
        daily_totals: dict[str, dict[str, float | datetime | None]] = {}
        hours_per_day: dict[str, int] = {}

        for hour in hourly_data:
            try:
                # Skip INVALID quality entries (future dates with 0 values)
                if hour.get("quality") == "INVALID":
                    continue

                # Parse the timestamp to get the date
                timestamp_str = hour.get("date_time")
                if not timestamp_str:
                    continue

                # Days follow the home's clock (BC time unless set otherwise),
                # not the offset on BC Hydro's label (it wrote -08:00 for a
                # while after BC stayed on UTC-7) nor Home Assistant's time
                # zone: on Central time a BC day split in two and "yesterday"
                # showed its last hour (issue #6).
                timestamp = datetime.fromisoformat(timestamp_str).astimezone(
                    zone or ZoneInfo(BC_TIME_ZONE)
                )
                date_key = timestamp.date().isoformat()

                # Sum up consumption and cost for this date
                consumption = hour.get("value", 0) or 0
                cost = hour.get("cost", 0) or 0

                if date_key not in daily_totals:
                    daily_totals[date_key] = {"consumption": 0.0, "cost": 0.0, "date": None}
                hours_per_day[date_key] = hours_per_day.get(date_key, 0) + 1

                prev_consumption = daily_totals[date_key]["consumption"]
                prev_cost = daily_totals[date_key]["cost"]
                daily_totals[date_key]["consumption"] = (float(prev_consumption) if prev_consumption else 0.0) + float(consumption)
                daily_totals[date_key]["cost"] = (float(prev_cost) if prev_cost else 0.0) + float(cost)
                daily_totals[date_key]["date"] = timestamp.replace(hour=0, minute=0, second=0, microsecond=0)

            except (ValueError, TypeError) as err:
                _LOGGER.debug("Failed to parse hourly data for daily calculation: %s", err)
                continue

        # Convert to list format matching BC Hydro's daily API
        daily_consumption: list[dict[str, Any]] = []
        for date_key in sorted(daily_totals.keys()):
            data = daily_totals[date_key]
            date_val = data["date"]
            date_str = date_val.isoformat() if isinstance(date_val, datetime) else date_key
            daily_consumption.append({
                "date_time": date_str,
                "end_time": date_str,
                "value": data["consumption"],
                "cost": data["cost"],
                "quality": "ACTUAL",  # Calculated from actual hourly data
                "type": "daily",
                # How many hourly readings make up the day: the newest day can
                # be partial, which "yesterday" must not report
                "hours": hours_per_day[date_key],
            })

        _LOGGER.debug("Calculated %d daily records from %d hourly records",
                     len(daily_consumption), len(hourly_data))

        return daily_consumption

    async def _fetch_peak_saver(self) -> dict[str, Any]:
        """Read the Peak Saver timeline, keeping the last result on failure.

        Peak Saver is optional: an account that is not enrolled has an empty
        timeline, and a failure here only logs, never fails the update.
        """
        try:
            page = await self.client.get_peak_saver_timeline()
            if not isinstance(page, str):
                raise BCHydroApiError(f"unexpected timeline answer {type(page).__name__}")
            events, season = read_timeline(page)
        except Exception as err:  # noqa: BLE001 - optional extra, keep the rest
            if self._peak_saver_failing:
                _LOGGER.debug("Still failing to get Peak Saver results: %s", err)
            else:
                _LOGGER.warning(
                    "Failed to get Peak Saver results (logged once until they "
                    "come back): %s",
                    err,
                )
                self._peak_saver_failing = True
            return self._last_peak_saver

        if self._peak_saver_failing:
            _LOGGER.info("Peak Saver results are available again")
            self._peak_saver_failing = False

        latest = latest_result(events)
        details: dict[str, Any] = {}
        if latest and latest["event_id"] and latest["account_id"]:
            details = self._peak_saver_details.get(latest["event_id"], {})
            if not details and latest["baseline_kwh"] is not None:
                try:
                    details = parse_event_info(
                        await self.client.get_peak_saver_event_info(
                            latest["account_id"], latest["event_id"]
                        )
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Could not get Peak Saver event details: %s", err)
                else:
                    self._peak_saver_details[latest["event_id"]] = details

        rewards = await self._fetch_peak_saver_rewards(season)
        scheduled = await self._fetch_peak_saver_scheduled(season)

        self._last_peak_saver = {
            "events": events,
            "latest": latest,
            "details": details,
            "season": season,
            "rewards": rewards,
            "scheduled": scheduled,
        }
        return self._last_peak_saver

    async def _fetch_peak_saver_scheduled(
        self, season: dict[str, str] | None
    ) -> list[dict[str, Any]] | None:
        """The announced or running events, from the Peak Saver dashboard.

        BC Hydro announces an event about a day ahead, so the daily update sees
        an afternoon or evening event the same morning. One more page with the
        same login. None for a login that is not enrolled; if BC Hydro does not
        answer, the last events read are kept (the entities skip any that have
        ended).
        """
        if season is None:
            return None
        try:
            return parse_scheduled_events(await self.client.get_peak_saver_dashboard())
        except Exception as err:  # noqa: BLE001 - optional extra, keep the rest
            _LOGGER.debug("Could not get the Peak Saver dashboard: %s", err)
            return self._last_peak_saver.get("scheduled")

    async def _fetch_peak_saver_rewards(
        self, season: dict[str, str] | None
    ) -> dict[str, Any] | None:
        """The current season's rewards so far.

        None for a login that is not enrolled (its timeline has no season). If
        BC Hydro does not answer, the last rewards read for the same season are
        kept.
        """
        if season is None:
            return None
        try:
            rewards = parse_rewards(
                await self.client.get_peak_saver_rewards(season["code"])
            )
        except Exception as err:  # noqa: BLE001 - optional extra, keep the rest
            _LOGGER.debug("Could not get Peak Saver rewards: %s", err)
            rewards = None
        if rewards is not None:
            return rewards
        if self._last_peak_saver.get("season") == season:
            return self._last_peak_saver.get("rewards")
        return None

    @property
    def wants_keepalive(self) -> bool:
        """Keepalives help only when refreshes come faster than a login expires."""
        return (
            self.update_mode == UPDATE_MODE_INTERVAL
            and self.interval_minutes < KEEPALIVE_MAX_UPDATE_INTERVAL_MINUTES
        )

    async def async_load_arrivals(self) -> None:
        """Restore the arrival history recorded before a restart."""
        self.arrivals.load(await self._arrivals_store.async_load())

    async def async_load_failure_state(self) -> None:
        """Restore when data stopped arriving, across setup retries and restarts."""
        stored = (await self._failure_store.async_load()) or {}
        since = stored.get("failing_since")
        self.failing_since = dt_util.parse_datetime(since) if isinstance(since, str) else None

    def _save_failure_state(self) -> None:
        """Store the outage start; written only when an outage starts or ends."""
        since = self.failing_since.isoformat() if self.failing_since else None
        self.hass.async_create_task(
            self._failure_store.async_save({"failing_since": since}),
            "bchydro save outage state",
        )

    def _plan_next_check(self, now: datetime, have_batch: bool) -> None:
        """Point the coordinator at the next check of the daily schedule."""
        if self.update_mode != UPDATE_MODE_DAILY:
            self.next_check = None
            return
        self.next_check = next_daily_check(
            now, self.daily_check_time, have_batch, self.daily_retry
        )
        self.update_interval = max(self.next_check - now, timedelta(minutes=1))
        _LOGGER.debug(
            "Next BC Hydro check at %s (latest data %s)",
            self.next_check.isoformat(),
            "in" if have_batch else "not in yet",
        )

    def _track_arrival(self, data: dict[str, Any]) -> None:
        """Record when new data shows up and plan the next check."""
        now = dt_util.now()
        newest = newest_actual_reading(
            (data.get("consumption") or {}).get("hourly_consumption")
        )
        if not self._check_incomplete:
            # Only a fully successful check says anything about arrivals
            self.arrivals.observe(now, newest)
            self._arrivals_store.async_delay_save(self.arrivals.as_dict, 10)
        self._plan_next_check(
            now, has_latest_batch(newest, now) and not self._check_incomplete
        )
        summary = summarize(self.arrivals.arrivals, now.tzinfo)
        data["arrival"] = {
            "state": summary.state,
            "typical": summary.typical,
            **summary.as_attributes(),
            "update_schedule": self.update_mode,
            "daily_check_time": self.daily_check_time.strftime("%H:%M"),
            "daily_retry_minutes": (
                int(self.daily_retry.total_seconds() // 60) if self.daily_retry else 0
            ),
            "next_check": self.next_check.isoformat() if self.next_check else None,
            "newest_reading": newest.isoformat() if newest else None,
        }

    def arrival_placeholders(self) -> dict[str, str]:
        """When data usually arrives, as placeholders for the options form."""
        summary = summarize(self.arrivals.arrivals, dt_util.now().tzinfo)
        return {
            "arrival_typical": summary.typical or "—",
            "arrival_earliest": summary.earliest or "—",
            "arrival_latest": summary.latest or "—",
            "arrival_days": str(summary.timed_days),
            "arrival_untimed_days": str(summary.untimed_days),
            "arrival_ready_by": summary.ready_by or "—",
        }

    @property
    def repair_issue_id(self) -> str:
        """Id of the repair issue reporting that this entry stopped updating."""
        return f"update_failing_{self.config_entry.entry_id}"

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from BC Hydro, reporting outages that last too long."""
        try:
            data = await self._fetch_data()
        except UpdateFailed as err:
            self._record_failure(err)
            self._plan_next_check(dt_util.now(), have_batch=False)
            raise
        self._record_success()
        self._track_arrival(data)
        return data

    def async_start_login_blocked(self, err: Exception) -> None:
        """Start without data because BC Hydro turned the setup login away.

        Failing setup instead would make Home Assistant retry it every few
        minutes, each retry another login BC Hydro is refusing. The sensors start
        unavailable and the next login waits for the schedule, which counts the
        outage and reports it like any other.
        """
        failed = UpdateFailed(f"BC Hydro login failed: {err}")
        self._record_failure(failed)
        self._plan_next_check(dt_util.now(), have_batch=False)
        self.async_set_update_error(failed)

    def _record_failure(self, err: Exception) -> None:
        """Raise (or refresh) the repair issue once data is missing for too long."""
        now = dt_util.utcnow()
        if self.failing_since is None:
            self.failing_since = now
            self._save_failure_state()
        failing_for = now - self.failing_since
        if failing_for < self.REPAIR_ISSUE_AFTER:
            return
        hours = int(failing_for.total_seconds() // 3600)
        if self._failure_logged_at is None or now - self._failure_logged_at >= self.ERROR_LOG_EVERY:
            _LOGGER.error(
                "BC Hydro (%s) has not updated for %d hours: %s",
                self.config_entry.title,
                hours,
                err,
            )
            self._failure_logged_at = now
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self.repair_issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=(
                ir.IssueSeverity.ERROR
                if failing_for >= self.REPAIR_ERROR_AFTER
                else ir.IssueSeverity.WARNING
            ),
            translation_key="update_failing",
            translation_placeholders={
                "title": self.config_entry.title,
                "hours": str(hours),
                "error": str(err)[:300],
                "issue_tracker": ISSUE_TRACKER_URL,
            },
        )

    def _record_success(self) -> None:
        """Clear the outage state and its repair issue."""
        if self.failing_since is not None:
            _LOGGER.info(
                "BC Hydro is updating again after %s without data",
                dt_util.utcnow() - self.failing_since,
            )
            self.failing_since = None
            self._save_failure_state()
        self._failure_logged_at = None
        # Also clears an issue left behind by an earlier coordinator (a reload
        # starts with no failure state); a no-op when there is none.
        ir.async_delete_issue(self.hass, DOMAIN, self.repair_issue_id)

    async def _fetch_data(self) -> dict[str, Any]:
        """Fetch data from BC Hydro."""
        self._check_incomplete = False
        try:
            # Get account profile data
            profile_data = await self.client.get_account_profile()

            # Get consumption data for daily breakdown (only last 10 days for efficiency)
            # Profile data already has consumption/cost to date - we just need recent daily data
            consumption_data = None
            try:
                # Fetch only last 10 days of hourly data for daily attributes
                # (we show 7 days in attributes, 10 gives buffer)
                now = datetime.now(tz=timezone.utc)
                end_date = now.astimezone(ZoneInfo(BC_TIME_ZONE))
                start_date = end_date - timedelta(days=10)

                hourly_data = await self.client.get_consumption_data(
                    start_date=start_date,
                    end_date=end_date,
                    date_range="currentBill",
                    granularity="hourly",
                )

                # Process hourly data for sensors
                consumption_data = {}
                if hourly_data and "hourly_consumption" in hourly_data:
                    consumption_data["hourly_consumption"] = hourly_data["hourly_consumption"]

                    # Calculate daily consumption from hourly data
                    daily_consumption = self._calculate_daily_from_hourly(
                        hourly_data["hourly_consumption"], self.day_zone
                    )
                    consumption_data["daily_consumption"] = daily_consumption
                    self._last_consumption = consumption_data

            except Exception as consumption_err:
                _LOGGER.warning("Failed to get consumption data: %s", consumption_err)
                # Keep showing the last good days; check again soon
                consumption_data = self._last_consumption
                self._check_incomplete = True

            _LOGGER.debug("Successfully fetched BC Hydro data")

            # Clean up any corrupted future statistics on first run
            if not self._historical_fetched:
                self._historical_fetched = True
                try:
                    cleaned = await async_cleanup_future_statistics(
                        self.hass, self.statistics
                    )
                    if cleaned > 0:
                        _LOGGER.info("Cleaned up %d corrupted future statistics", cleaned)
                except Exception as cleanup_err:
                    _LOGGER.warning("Failed to cleanup future statistics: %s", cleanup_err)

            # Import statistics for the Energy Dashboard
            # Statistics makes its own optimized API call (only fetches since last_timestamp)
            historical_days = self.config_entry.options.get("historical_days", 7)
            _LOGGER.debug(
                "Triggering statistics import (historical_days=%d, first_run=%s)",
                historical_days,
                not self._historical_fetched,
            )
            try:
                await async_import_statistics(
                    self.hass,
                    self.client,
                    historical_days,
                    self.statistics,
                )
                _LOGGER.debug("Statistics import completed successfully")
            except Exception as stats_err:
                _LOGGER.warning("Failed to import statistics: %s", stats_err)
                # The Energy dashboard did not get the new day: check again soon
                self._check_incomplete = True

            self.consecutive_auth_failures = 0

            peak_saver = await self._fetch_peak_saver()

            # Combine the data
            return {
                "profile": profile_data,
                "consumption": consumption_data if consumption_data else {},
                "peak_saver": peak_saver,
            }

        except BCHydroAuthError as err:
            self.consecutive_auth_failures += 1

            if self.consecutive_auth_failures < self.MAX_CONSECUTIVE_AUTH_FAILURES:
                _LOGGER.warning(
                    "BC Hydro login failed (%d/%d consecutive attempts), will retry: %s",
                    self.consecutive_auth_failures,
                    self.MAX_CONSECUTIVE_AUTH_FAILURES,
                    err,
                )
                raise UpdateFailed(f"BC Hydro login failed: {err}") from err

            _LOGGER.warning(
                "BC Hydro login failed %d times in a row - "
                "triggering reauthentication: %s",
                self.consecutive_auth_failures,
                err,
            )
            raise ConfigEntryAuthFailed(
                "Authentication to BC Hydro failed. Please reauthenticate."
            ) from err
        except BCHydroApiError as err:
            _LOGGER.error("API error communicating with BC Hydro: %s", err)
            raise UpdateFailed(f"Error communicating with API: {err}") from err
        except Exception as err:
            _LOGGER.exception("Unexpected error fetching BC Hydro data")
            raise UpdateFailed(f"Unexpected error: {err}") from err
