"""Support for BC Hydro sensors."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity import EntityCategory
from homeassistant.const import (
    CURRENCY_DOLLAR,
    UnitOfEnergy,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    ATTR_ACCOUNT_TYPE,
    BC_TIME_ZONE,
    ATTR_BILLING_END,
    ATTR_BILLING_START,
    ATTR_DAILY_CONSUMPTION,
    ATTR_DAYS_IN_BILLING_PERIOD,
    ATTR_LAST_UPDATE,
    ATTR_RATE_CATEGORY,
    ATTR_RATE_GROUP,
    MIN_HOURS_IN_DAY,
    PARALLEL_UPDATES,
    SENSOR_BILLING_PERCENTAGE,
    SENSOR_DATA_ARRIVAL_TIME,
    SENSOR_PEAK_SAVER_RESULT,
    SENSOR_PEAK_SAVER_NEXT_EVENT,
    SENSOR_PEAK_SAVER_REWARDS,
    SENSOR_BILLING_PERIOD_START,
    SENSOR_CONSUMPTION_TO_DATE,
    SENSOR_COST_TO_DATE,
    SENSOR_DAYS_IN_BILLING_PERIOD,
    SENSOR_ESTIMATED_CONSUMPTION,
    SENSOR_ESTIMATED_COST,
    SENSOR_RATE_PLAN,
    SENSOR_YESTERDAY_CONSUMPTION,
    SENSOR_YESTERDAY_COST,
)
from .coordinator import BCHydroDataUpdateCoordinator
from .entity import BCHydroPeakSaverEventEntity, device_info
from .peak_saver import RECENT_EVENTS, household_events, public_event

_LOGGER = logging.getLogger(__name__)


class BCHydroSensorEntityDescriptionMixin:
    """Mixin for required keys."""

    value_fn: Callable[[dict[str, Any]], StateType]
    attr_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None


@dataclass(kw_only=True)
class BCHydroSensorEntityDescription(
    SensorEntityDescription, BCHydroSensorEntityDescriptionMixin
):
    """Describes BC Hydro sensor entity."""


def parse_energy_value(value_str: str) -> float | None:
    """Parse energy value from string like '28 kWh'."""
    try:
        return float(value_str.replace(" kWh", "").replace(",", ""))
    except (ValueError, AttributeError):
        return None


def parse_cost_value(value_str: str) -> float | None:
    """Parse cost value from string like '$5' or '$5.23'."""
    try:
        return float(value_str.replace("$", "").replace(",", ""))
    except (ValueError, AttributeError):
        return None


def get_yesterday_data(data: dict[str, Any]) -> dict[str, Any] | None:
    """Get yesterday's consumption data."""
    consumption = data.get("consumption", {})
    daily_data = consumption.get("daily_consumption", [])

    if not daily_data:
        return None

    # The latest complete day: a trailing partial day (a single hour showed as
    # 1.68 kWh for a 63 kWh home, issue #6) is not yesterday. Entries cached by
    # older versions have no hour count and are taken as complete.
    for entry in reversed(daily_data):
        if entry.get("quality") == "ACTUAL" and entry.get("hours", 24) >= MIN_HOURS_IN_DAY:
            return entry

    return None


def _parse_billing_date(date_str: str | None) -> datetime | None:
    """Parse billing date string to datetime.

    Handles formats:
    - ISO format: "2025-12-25T00:00:00-08:00"
    - Human format: "Dec 25, 2025"
    """
    if not date_str:
        return None

    try:
        # Try ISO format first
        return datetime.fromisoformat(date_str)
    except (ValueError, TypeError):
        pass

    try:
        # Try "Dec 25, 2025" format
        dt = datetime.strptime(date_str, "%b %d, %Y")
        # Midnight in BC, at the offset BC had on that day
        return dt.replace(tzinfo=ZoneInfo(BC_TIME_ZONE))
    except (ValueError, TypeError):
        return None


#: Shown when the timeline was read but holds no household event, as for an
#: account that is not enrolled in Peak Saver
PEAK_SAVER_NOT_ENROLLED = "Not enrolled"


def _peak_saver_state(data: dict[str, Any]) -> str | None:
    """BC Hydro's verdict on the latest event, or why there is none.

    Unknown until the timeline has been read once; "Not enrolled" when it was
    read and has no household event.
    """
    peak_saver = data.get("peak_saver") or {}
    latest = peak_saver.get("latest")
    if latest:
        status = latest.get("status")
        return str(status) if status is not None else None
    if "events" in peak_saver:
        return PEAK_SAVER_NOT_ENROLLED
    return None


def _peak_saver_attributes(data: dict[str, Any]) -> dict[str, Any]:
    """The latest Peak Saver event, its baseline days and recent results."""
    peak_saver = data.get("peak_saver") or {}
    latest = peak_saver.get("latest")
    if not latest:
        return {}
    attrs = public_event(latest)
    attrs.update(peak_saver.get("details") or {})
    attrs["recent_events"] = [
        public_event(event)
        for event in household_events(peak_saver.get("events") or [])[:RECENT_EVENTS]
    ]
    return attrs


def _peak_saver_rewards(data: dict[str, Any]) -> float | None:
    """The current season's Peak Saver rewards so far, in dollars.

    Unknown until they have been read, and for a login that is not enrolled.
    """
    rewards = (data.get("peak_saver") or {}).get("rewards")
    return rewards["total"] if rewards else None


def _peak_saver_rewards_attributes(data: dict[str, Any]) -> dict[str, Any]:
    """Which season the rewards are for, and each credit BC Hydro lists."""
    peak_saver = data.get("peak_saver") or {}
    rewards = peak_saver.get("rewards")
    if not rewards:
        return {}
    return {
        "season": peak_saver["season"]["code"],
        "season_name": peak_saver["season"]["name"],
        "rewards": rewards["rewards"],
    }


SENSOR_TYPES: tuple[BCHydroSensorEntityDescription, ...] = (
    BCHydroSensorEntityDescription(
        key=SENSOR_CONSUMPTION_TO_DATE,
        translation_key="consumption_to_date",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:lightning-bolt",
        value_fn=lambda data: parse_energy_value(
            data.get("profile", {}).get("evpConsToDate", "0 kWh")
        ),
        attr_fn=lambda data: {
            ATTR_BILLING_START: data.get("profile", {}).get("evpBillingStart"),
            ATTR_BILLING_END: data.get("profile", {}).get("evpBillingEnd"),
        },
    ),
    BCHydroSensorEntityDescription(
        key=SENSOR_COST_TO_DATE,
        translation_key="cost_to_date",
        native_unit_of_measurement=CURRENCY_DOLLAR,
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:currency-usd",
        value_fn=lambda data: parse_cost_value(
            data.get("profile", {}).get("evpCostToDate", "$0")
        ),
        attr_fn=lambda data: {
            ATTR_BILLING_START: data.get("profile", {}).get("evpBillingStart"),
            ATTR_BILLING_END: data.get("profile", {}).get("evpBillingEnd"),
        },
    ),
    BCHydroSensorEntityDescription(
        key=SENSOR_ESTIMATED_CONSUMPTION,
        translation_key="estimated_consumption",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        icon="mdi:lightning-bolt-outline",
        value_fn=lambda data: parse_energy_value(
            data.get("profile", {}).get("evpEstConsCurPeriod", "0 kWh")
        ),
        attr_fn=lambda data: {
            ATTR_BILLING_START: data.get("profile", {}).get("evpBillingStart"),
            ATTR_BILLING_END: data.get("profile", {}).get("evpBillingEnd"),
        },
    ),
    BCHydroSensorEntityDescription(
        key=SENSOR_ESTIMATED_COST,
        translation_key="estimated_cost",
        native_unit_of_measurement=CURRENCY_DOLLAR,
        device_class=SensorDeviceClass.MONETARY,
        icon="mdi:currency-usd",
        value_fn=lambda data: parse_cost_value(
            data.get("profile", {}).get("evpEstCostCurPeriod", "$0")
        ),
        attr_fn=lambda data: {
            ATTR_BILLING_START: data.get("profile", {}).get("evpBillingStart"),
            ATTR_BILLING_END: data.get("profile", {}).get("evpBillingEnd"),
        },
    ),
    BCHydroSensorEntityDescription(
        key=SENSOR_YESTERDAY_CONSUMPTION,
        translation_key="yesterday_consumption",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:calendar-today",
        value_fn=lambda data: (
            yesterday.get("value")
            if (yesterday := get_yesterday_data(data))
            else None
        ),
        attr_fn=lambda data: (
            {
                "date": yesterday.get("date_time"),
                "cost": yesterday.get("cost"),
                "date_description": yesterday.get("date_description"),
            }
            if (yesterday := get_yesterday_data(data))
            else {}
        ),
    ),
    BCHydroSensorEntityDescription(
        key=SENSOR_YESTERDAY_COST,
        translation_key="yesterday_cost",
        native_unit_of_measurement=CURRENCY_DOLLAR,
        device_class=SensorDeviceClass.MONETARY,
        icon="mdi:calendar-today",
        value_fn=lambda data: (
            yesterday.get("cost")
            if (yesterday := get_yesterday_data(data))
            else None
        ),
        attr_fn=lambda data: (
            {
                "date": yesterday.get("date_time"),
                "consumption": yesterday.get("value"),
                "date_description": yesterday.get("date_description"),
            }
            if (yesterday := get_yesterday_data(data))
            else {}
        ),
    ),
    BCHydroSensorEntityDescription(
        key=SENSOR_RATE_PLAN,
        translation_key="rate_plan",
        icon="mdi:file-document-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.get("profile", {}).get("ratePlanName"),
        attr_fn=lambda data: {
            ATTR_RATE_CATEGORY: data.get("profile", {}).get("evpRateCategory"),
            ATTR_RATE_GROUP: data.get("profile", {}).get("evpRateGroup"),
            "rate_plan_type": data.get("profile", {}).get("ratePlanType"),
            "is_rib": data.get("profile", {}).get("isRIB"),
        },
    ),
    BCHydroSensorEntityDescription(
        key=SENSOR_BILLING_PERIOD_START,
        translation_key="billing_period_start",
        icon="mdi:calendar-range",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _parse_billing_date(
            data.get("profile", {}).get("evpBillingStart")
        ),
        attr_fn=lambda data: {
            ATTR_BILLING_START: data.get("profile", {}).get("evpBillingStart"),
            ATTR_BILLING_END: data.get("profile", {}).get("evpBillingEnd"),
            ATTR_DAYS_IN_BILLING_PERIOD: data.get("profile", {}).get(
                "evpDaysInBillingPeriod"
            ),
        },
    ),
    BCHydroSensorEntityDescription(
        key=SENSOR_DAYS_IN_BILLING_PERIOD,
        translation_key="days_in_billing_period",
        icon="mdi:calendar",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="days",
        value_fn=lambda data: data.get("profile", {}).get("evpDaysInBillingPeriod"),
    ),
    BCHydroSensorEntityDescription(
        key=SENSOR_BILLING_PERCENTAGE,
        translation_key="billing_percentage",
        icon="mdi:percent",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="%",
        value_fn=lambda data: data.get("profile", {}).get("yesterdayPercentage"),
    ),
    BCHydroSensorEntityDescription(
        # When BC Hydro usually publishes this account's data ("HH:MM", local
        # time), learned from the daily checks. Helps pick the check time.
        key=SENSOR_DATA_ARRIVAL_TIME,
        translation_key="data_arrival_time",
        icon="mdi:clock-check-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        # "HH:MM" once arrivals have been timed, "≤HH:MM" while all that is
        # known is that the data was already there at the check
        value_fn=lambda data: (data.get("arrival") or {}).get("state"),
        attr_fn=lambda data: {
            key: value
            for key, value in (data.get("arrival") or {}).items()
            if key != "state"
        },
    ),
    BCHydroSensorEntityDescription(
        # BC Hydro's verdict on the latest Peak Saver event ("Successful",
        # "Unsuccessful", "Cancelled"), with its reward, baseline and usage
        key=SENSOR_PEAK_SAVER_RESULT,
        translation_key="peak_saver_result",
        icon="mdi:transmission-tower-export",
        value_fn=_peak_saver_state,
        attr_fn=_peak_saver_attributes,
    ),
    BCHydroSensorEntityDescription(
        # The current season's Peak Saver rewards so far, as on BC Hydro's
        # Rewards page (event rewards, bonuses, referrals)
        key=SENSOR_PEAK_SAVER_REWARDS,
        translation_key="peak_saver_rewards",
        native_unit_of_measurement=CURRENCY_DOLLAR,
        device_class=SensorDeviceClass.MONETARY,
        icon="mdi:piggy-bank-outline",
        value_fn=_peak_saver_rewards,
        attr_fn=_peak_saver_rewards_attributes,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BC Hydro sensor based on a config entry."""
    coordinator: BCHydroDataUpdateCoordinator = entry.runtime_data

    entities: list[SensorEntity] = [
        BCHydroSensor(coordinator, description, entry) for description in SENSOR_TYPES
    ]
    entities.append(BCHydroPeakSaverNextEvent(coordinator, entry))
    async_add_entities(entities)


class BCHydroSensor(CoordinatorEntity[BCHydroDataUpdateCoordinator], SensorEntity):
    """Representation of a BC Hydro sensor."""

    entity_description: BCHydroSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BCHydroDataUpdateCoordinator,
        description: BCHydroSensorEntityDescription,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = device_info(entry)

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the state attributes."""
        if self.coordinator.data is None:
            return None

        # Get attributes from the description's attr_fn
        attrs = {}
        if self.entity_description.attr_fn:
            attrs = self.entity_description.attr_fn(self.coordinator.data)

        # Add common attributes. The account number, BC Hydro's account id and
        # the login (profile) name are left out: state attributes reach every
        # HA user, the recorder, backups and voice/AI assistants, and these
        # identify the customer to BC Hydro.
        profile = self.coordinator.data.get("profile", {})
        attrs.update(
            {
                ATTR_ACCOUNT_TYPE: profile.get("accountType"),
                ATTR_LAST_UPDATE: self.coordinator.last_update_success,
            }
        )

        # Add daily consumption data for relevant sensors
        if self.entity_description.key in [
            SENSOR_CONSUMPTION_TO_DATE,
            SENSOR_COST_TO_DATE,
        ]:
            consumption = self.coordinator.data.get("consumption", {})
            daily_data = consumption.get("daily_consumption", [])
            if daily_data:
                # Only include actual data (not invalid/estimated)
                actual_data = [
                    {
                        "date": d.get("date_time"),
                        "consumption": d.get("value"),
                        "cost": d.get("cost"),
                    }
                    for d in daily_data
                    if d.get("quality") == "ACTUAL"
                ]
                attrs[ATTR_DAILY_CONSUMPTION] = actual_data[:7]  # Last 7 days

            # Note: Hourly data is now stored in statistics database
            # and accessible via the Energy Dashboard (bchydro:energy_consumption)
            # No need to store it in attributes anymore

        return attrs


class BCHydroPeakSaverNextEvent(BCHydroPeakSaverEventEntity, SensorEntity):
    """When the Peak Saver event that is on now, or comes next, starts.

    Unknown when BC Hydro has no event announced, and for a login that is not
    enrolled in Peak Saver. The attributes hold its end, status, target and
    reward.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: BCHydroDataUpdateCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, SENSOR_PEAK_SAVER_NEXT_EVENT)

    @property
    def native_value(self) -> datetime | None:
        """The event's start."""
        event = self.event
        if event is None or not event["start"]:
            return None
        return datetime.fromisoformat(event["start"])
