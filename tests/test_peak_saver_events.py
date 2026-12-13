"""Tests for announced Peak Saver events.

BC Hydro shows an event on the Peak Saver dashboard from its announcement,
about a day ahead, until it ends; the timeline only lists it afterwards, as
"Results pending". These cover reading the dashboard, the coordinator's fetch,
the next-event sensor and the event-active binary sensor.
"""
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import aiohttp
from freezegun.api import FrozenDateTimeFactory
import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.bchydro.api import BCHydroApiClient, BCHydroConnectionError
from custom_components.bchydro.binary_sensor import (
    BCHydroPeakSaverEventActive,
    async_setup_entry as async_setup_binary_sensors,
)
from custom_components.bchydro.const import PEAK_SAVER_DASHBOARD_URL
from custom_components.bchydro.coordinator import BCHydroDataUpdateCoordinator
from custom_components.bchydro.peak_saver import (
    current_or_next_event,
    event_active,
    next_change,
    parse_scheduled_events,
    parse_timeline,
)
from custom_components.bchydro.sensor import BCHydroPeakSaverNextEvent

FIXTURES = Path(__file__).parent / "fixtures"
SCHEDULED = (FIXTURES / "peak_saver_dashboard_scheduled.html").read_text()
IN_PROGRESS = (FIXTURES / "peak_saver_dashboard_in_progress.html").read_text()
PENDING = (FIXTURES / "peak_saver_timeline_pending.html").read_text()
# Names the season, so the coordinator knows the login is enrolled
TIMELINE = (FIXTURES / "peak_saver_timeline_desktop.html").read_text()

BC = ZoneInfo("America/Vancouver")
BEFORE = datetime(2026, 12, 11, 16, 0, tzinfo=BC)
START = datetime(2026, 12, 11, 17, 0, tzinfo=BC)
DURING = datetime(2026, 12, 11, 18, 0, tzinfo=BC)
END = datetime(2026, 12, 11, 20, 0, tzinfo=BC)
START_MS, END_MS = 1797033600000, 1797044400000

# The Dec 11 2026 event as the dashboard announced it on Dec 10
EVENT = {
    "date": "2026-12-11",
    "window": "5 p.m. to 8 p.m.",
    "start": "2026-12-11T17:00:00-07:00",
    "end": "2026-12-11T20:00:00-07:00",
    "status": "Scheduled",
    "state": "scheduled",
    "reduction_target_percent": 20.0,
    "reward": 3.0,
}
RUNNING = {**EVENT, "status": "In progress", "state": "in-progress"}


def card(
    date: str = "Friday, December 11, 2026",
    window: str = "5 p.m. to 8 p.m. (PT)",
    frame: str | None = "scheduled",
    countdown: tuple[object, object] | None = None,
    details: str = "",
) -> str:
    """A scheduled-event card like the dashboard's, with the parts asked for."""
    status = (
        f'<span class="peak-saver-event-{frame}-frame">'
        f'<span class="peak-saver-event-status-text">{frame}</span></span>'
        if frame
        else ""
    )
    timer = (
        '<div class="peak-saver-scheduled-event-countdown" '
        f'data-countdown-target-ms="{countdown[0]}" data-event-end-ms="{countdown[1]}"></div>'
        if countdown
        else ""
    )
    return (
        '<div class="peak-saver-scheduled-event-card">'
        f'<div class="peak-saver-scheduled-event-date"><span>{date}</span>{status}</div>'
        f'<div class="peak-saver-scheduled-event-time">{window}</div>'
        f"{details}{timer}</div>"
    )


# --- Reading the dashboard -----------------------------------------------------


def test_a_scheduled_event() -> None:
    assert parse_scheduled_events(SCHEDULED) == [EVENT]


def test_an_event_in_progress() -> None:
    assert parse_scheduled_events(IN_PROGRESS) == [RUNNING]


def test_no_event_announced() -> None:
    assert parse_scheduled_events('<div class="peak-saver-dashboard"></div>') == []


@pytest.mark.parametrize(
    "page",
    [card(date="Sometime soon"), card().replace("peak-saver-scheduled-event-date", "other")],
    ids=["unreadable", "missing"],
)
def test_events_without_a_date_are_skipped(page: str) -> None:
    assert parse_scheduled_events(page) == []


def test_times_from_the_countdown_when_the_window_is_unreadable() -> None:
    (event,) = parse_scheduled_events(card(window="All evening", countdown=(START_MS, END_MS)))
    assert (event["start"], event["end"]) == (EVENT["start"], EVENT["end"])


def test_a_running_events_countdown_gives_no_start() -> None:
    """During the event the countdown counts to the end: no start in it."""
    (event,) = parse_scheduled_events(card(window="All evening", countdown=(END_MS, END_MS)))
    assert (event["start"], event["end"]) == (None, EVENT["end"])


def test_the_window_wins_over_the_countdown() -> None:
    (event,) = parse_scheduled_events(card(countdown=(START_MS + 60_000, END_MS + 60_000)))
    assert (event["start"], event["end"]) == (EVENT["start"], EVENT["end"])


@pytest.mark.parametrize("countdown", [None, ("soon", "")], ids=["none", "garbled"])
def test_no_times_at_all(countdown: tuple[object, object] | None) -> None:
    (event,) = parse_scheduled_events(card(window="All evening", countdown=countdown))
    assert (event["start"], event["end"]) == (None, None)


def test_a_card_without_status_or_details() -> None:
    details = (
        '<div class="peak-saver-scheduled-event-detail">'
        '<div class="peak-saver-scheduled-event-value">orphan</div></div>'
    )
    (event,) = parse_scheduled_events(card(frame=None, details=details))
    assert event["state"] is None
    assert event["status"] is None
    assert event["reduction_target_percent"] is None
    assert event["reward"] is None


def test_a_cancelled_frame_is_read_as_such() -> None:
    (event,) = parse_scheduled_events(card(frame="cancelled"))
    assert event["state"] == "cancelled"


def test_the_timeline_lists_a_finished_event_as_pending() -> None:
    (event,) = parse_timeline(PENDING)
    assert event["date"] == "2026-12-11"
    assert (event["start"], event["end"]) == (EVENT["start"], EVENT["end"])
    assert (event["status"], event["outcome"]) == ("Results pending", "pending")
    assert event["reduction_target_percent"] == 20.0
    assert event["reward"] is None
    assert event["baseline_kwh"] is None
    assert event["event_id"] is None


# --- Which event, and whether it is on -------------------------------------------


def test_current_or_next_event() -> None:
    later = {**EVENT, "date": "2026-12-12", "start": "2026-12-12T07:00:00-07:00", "end": "2026-12-12T09:00:00-07:00"}
    cancelled = {**EVENT, "state": "cancelled", "start": "2026-12-11T09:00:00-07:00"}
    no_times = {**EVENT, "start": None, "end": None}

    assert current_or_next_event([], BEFORE) is None
    # The earliest that has not ended, cancelled ones left out
    assert current_or_next_event([later, cancelled, EVENT], BEFORE) == EVENT
    assert current_or_next_event([later, EVENT], DURING) == EVENT
    assert current_or_next_event([later, EVENT], END) == later
    assert current_or_next_event([EVENT], END) is None
    # An event without times is kept, after those with a start
    assert current_or_next_event([no_times, EVENT], BEFORE) == EVENT
    assert current_or_next_event([no_times], END) == no_times


@pytest.mark.parametrize(
    ("now", "active"),
    [(BEFORE, False), (START, True), (DURING, True), (END, False)],
)
def test_event_active_by_its_times(now: datetime, active: bool) -> None:
    assert event_active(EVENT, now) is active


def test_event_active_without_times_follows_bc_hydro() -> None:
    assert event_active({**RUNNING, "start": None}, BEFORE) is True
    assert event_active({**EVENT, "end": None}, DURING) is False


def test_next_change() -> None:
    assert next_change(EVENT, BEFORE) == START
    assert next_change(EVENT, DURING) == END
    assert next_change(EVENT, END) is None
    assert next_change({**RUNNING, "start": None}, DURING) == END


# --- API -------------------------------------------------------------------------


async def test_get_dashboard() -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    resp = MagicMock(status=200, url=PEAK_SAVER_DASHBOARD_URL)
    resp.text = AsyncMock(return_value=SCHEDULED)
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    session.get.return_value = resp
    api = BCHydroApiClient("user@example.com", "pw", session=session)
    api._authenticated = True

    assert await api.get_peak_saver_dashboard() == SCHEDULED
    assert session.get.call_args.args[0] == PEAK_SAVER_DASHBOARD_URL


# --- Coordinator -----------------------------------------------------------------


@pytest.fixture
def coordinator(hass: HomeAssistant, mock_config_entry) -> BCHydroDataUpdateCoordinator:
    api = MagicMock()
    api.get_peak_saver_timeline = AsyncMock(return_value=TIMELINE)
    api.get_peak_saver_event_info = AsyncMock(return_value={})
    api.get_peak_saver_rewards = AsyncMock(return_value={"rewards": []})
    api.get_peak_saver_dashboard = AsyncMock(return_value=SCHEDULED)
    return BCHydroDataUpdateCoordinator(hass, api, mock_config_entry)


async def test_coordinator_reads_the_announced_event(
    coordinator: BCHydroDataUpdateCoordinator,
) -> None:
    result = await coordinator._fetch_peak_saver()

    assert result["scheduled"] == [EVENT]
    coordinator.client.get_peak_saver_dashboard.assert_awaited_once()


async def test_coordinator_keeps_the_last_events_when_the_dashboard_fails(
    coordinator: BCHydroDataUpdateCoordinator,
) -> None:
    await coordinator._fetch_peak_saver()
    coordinator.client.get_peak_saver_dashboard.side_effect = BCHydroConnectionError("down")

    result = await coordinator._fetch_peak_saver()

    assert result["scheduled"] == [EVENT]


async def test_coordinator_first_dashboard_failure_leaves_events_unknown(
    coordinator: BCHydroDataUpdateCoordinator,
) -> None:
    coordinator.client.get_peak_saver_dashboard.side_effect = BCHydroConnectionError("down")

    result = await coordinator._fetch_peak_saver()

    assert result["scheduled"] is None
    assert result["season"] is not None


# --- Entities --------------------------------------------------------------------


def peak_saver_data(scheduled: list[dict] | None) -> dict:
    return {"profile": {}, "peak_saver": {"scheduled": scheduled}}


@pytest.fixture
def stub() -> MagicMock:
    """A coordinator that never refreshes on its own: only the event's times move the state."""
    stub = MagicMock()
    stub.async_add_listener.return_value = lambda: None
    return stub


async def added(entity, hass: HomeAssistant):
    """The entity as Home Assistant would have it, with its state writes recorded."""
    entity.hass = hass
    entity.entity_id = "binary_sensor.bc_hydro_peak_saver_event_active"
    entity.async_write_ha_state = MagicMock()
    await entity.async_added_to_hass()
    return entity


async def test_binary_sensor_setup(hass: HomeAssistant, coordinator, mock_config_entry) -> None:
    mock_config_entry.runtime_data = coordinator
    add = MagicMock()

    await async_setup_binary_sensors(hass, mock_config_entry, add)

    (entities,) = add.call_args.args
    assert [type(entity) for entity in entities] == [BCHydroPeakSaverEventActive]


async def test_the_event_turns_on_and_off_on_time(
    hass: HomeAssistant,
    stub: MagicMock,
    mock_config_entry,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(BEFORE)
    stub.data = peak_saver_data([EVENT])
    active = await added(BCHydroPeakSaverEventActive(stub, mock_config_entry), hass)
    next_event = await added(BCHydroPeakSaverNextEvent(stub, mock_config_entry), hass)

    assert active.is_on is False
    assert next_event.device_class == SensorDeviceClass.TIMESTAMP
    assert next_event.native_value == START
    assert next_event.extra_state_attributes == {k: v for k, v in EVENT.items() if k != "state"}
    assert active.unique_id == f"{mock_config_entry.entry_id}_peak_saver_event_active"

    freezer.move_to(START)
    async_fire_time_changed(hass, START)
    await hass.async_block_till_done()
    assert active.is_on is True
    active.async_write_ha_state.assert_called_once()
    assert next_event.native_value == START

    freezer.move_to(END)
    async_fire_time_changed(hass, END)
    await hass.async_block_till_done()
    assert active.is_on is False
    assert active.async_write_ha_state.call_count == 2
    # Over: the dashboard may still list it until the next update, but it is gone here
    assert next_event.native_value is None
    assert next_event.extra_state_attributes == {}
    assert active._unsub_change is None


async def test_an_update_moves_the_timer(
    hass: HomeAssistant,
    stub: MagicMock,
    mock_config_entry,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(BEFORE)
    stub.data = peak_saver_data([])
    active = await added(BCHydroPeakSaverEventActive(stub, mock_config_entry), hass)
    assert active.is_on is False
    assert active._unsub_change is None

    stub.data = peak_saver_data([EVENT])
    active._handle_coordinator_update()
    assert active._unsub_change is not None
    active.async_write_ha_state.assert_called_once()

    # Removing the entity drops the pending timer
    active._call_on_remove_callbacks()
    assert active._unsub_change is None
    async_fire_time_changed(hass, START)
    await hass.async_block_till_done()
    active.async_write_ha_state.assert_called_once()


async def test_a_running_event_without_a_start(
    hass: HomeAssistant,
    stub: MagicMock,
    mock_config_entry,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(DURING)
    stub.data = peak_saver_data([{**RUNNING, "start": None}])
    active = await added(BCHydroPeakSaverEventActive(stub, mock_config_entry), hass)
    next_event = await added(BCHydroPeakSaverNextEvent(stub, mock_config_entry), hass)

    assert active.is_on is True
    assert next_event.native_value is None
    assert next_event.extra_state_attributes["status"] == "In progress"
    # Cancel the timers for the event's end, as removing the entities does
    active._cancel_change()
    next_event._cancel_change()


@pytest.mark.parametrize("data", [None, peak_saver_data(None)], ids=["no-data", "not-enrolled"])
async def test_unknown_when_not_enrolled(
    hass: HomeAssistant,
    stub: MagicMock,
    mock_config_entry,
    data: dict | None,
) -> None:
    stub.data = data
    active = await added(BCHydroPeakSaverEventActive(stub, mock_config_entry), hass)
    next_event = await added(BCHydroPeakSaverNextEvent(stub, mock_config_entry), hass)

    assert active.is_on is None
    assert next_event.native_value is None
    assert next_event.extra_state_attributes == {}
