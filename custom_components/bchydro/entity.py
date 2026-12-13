"""Shared parts of the BC Hydro entities."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import BCHydroDataUpdateCoordinator
from .peak_saver import current_or_next_event, next_change


def device_info(entry: ConfigEntry) -> DeviceInfo:
    """The account's device, shared by all its entities.

    Accounts configured side by side need distinguishable device names: the
    entity ids are derived from them. Entries without a name (a single account,
    or one set up before names existed) keep plain "BC Hydro" so their entity
    ids never change.
    """
    account_name = entry.data.get("account_name")
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=f"BC Hydro {account_name}" if account_name else "BC Hydro",
        manufacturer="BC Hydro",
        model="Energy Monitor",
    )


class BCHydroPeakSaverEventEntity(CoordinatorEntity[BCHydroDataUpdateCoordinator]):
    """An entity following the announced Peak Saver event.

    Its state changes when the event starts and ends, not only when the
    coordinator updates, so it sets a timer for the next of those moments.
    """

    _attr_has_entity_name = True
    _unsub_change: CALLBACK_TYPE | None = None

    def __init__(
        self, coordinator: BCHydroDataUpdateCoordinator, entry: ConfigEntry, key: str
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = device_info(entry)

    @property
    def scheduled(self) -> list[dict[str, Any]] | None:
        """The events last read from the dashboard; None if not enrolled."""
        # None until the first update has finished
        data: dict[str, Any] | None = self.coordinator.data
        if data is None:
            return None
        return (data.get("peak_saver") or {}).get("scheduled")

    @property
    def event(self) -> dict[str, Any] | None:
        """The event that is on now or comes next."""
        return current_or_next_event(self.scheduled or [], dt_util.now())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The event's date, window, start, end, status, target and reward."""
        event = self.event
        if event is None:
            return {}
        return {key: value for key, value in event.items() if key != "state"}

    async def async_added_to_hass(self) -> None:
        """Follow the event from the start."""
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_change)
        self._plan_change()

    @callback
    def _handle_coordinator_update(self) -> None:
        """New data may move the event: plan again, then write the state."""
        self._plan_change()
        super()._handle_coordinator_update()

    @callback
    def _plan_change(self) -> None:
        """Set a timer for the event's next start or end."""
        self._cancel_change()
        event = self.event
        moment = next_change(event, dt_util.now()) if event else None
        if moment is not None:
            self._unsub_change = async_track_point_in_utc_time(
                self.hass, self._at_change, moment
            )

    @callback
    def _at_change(self, _now: datetime) -> None:
        """The event started or ended."""
        self._unsub_change = None
        self._plan_change()
        self.async_write_ha_state()

    @callback
    def _cancel_change(self) -> None:
        """Drop the pending timer, if any."""
        if self._unsub_change is not None:
            self._unsub_change()
            self._unsub_change = None
