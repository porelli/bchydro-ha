"""Peak Saver event binary sensor for BC Hydro."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import BINARY_SENSOR_PEAK_SAVER_EVENT_ACTIVE, PARALLEL_UPDATES  # noqa: F401
from .coordinator import BCHydroDataUpdateCoordinator
from .entity import BCHydroPeakSaverEventEntity
from .peak_saver import event_active


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Peak Saver event binary sensor."""
    coordinator: BCHydroDataUpdateCoordinator = entry.runtime_data
    async_add_entities([BCHydroPeakSaverEventActive(coordinator, entry)])


class BCHydroPeakSaverEventActive(BCHydroPeakSaverEventEntity, BinarySensorEntity):
    """On while a Peak Saver event is on, from its announced start to its end.

    Unknown for a login that is not enrolled in Peak Saver.
    """

    _attr_icon = "mdi:transmission-tower-off"

    def __init__(self, coordinator: BCHydroDataUpdateCoordinator, entry: ConfigEntry) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, entry, BINARY_SENSOR_PEAK_SAVER_EVENT_ACTIVE)

    @property
    def is_on(self) -> bool | None:
        """Whether an event is on at this moment."""
        if self.scheduled is None:
            return None
        event = self.event
        return event is not None and event_active(event, dt_util.now())
