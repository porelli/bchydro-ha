"""Tests for reading Peak Saver results from BC Hydro's timeline."""
from datetime import date
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from homeassistant.core import HomeAssistant

from custom_components.bchydro.api import (
    BCHydroApiClient,
    BCHydroApiError,
    BCHydroConnectionError,
)
from custom_components.bchydro.const import (
    PEAK_SAVER_EVENT_INFO_URL,
    PEAK_SAVER_REWARDS_URL,
    PEAK_SAVER_TIMELINE_URL,
    SENSOR_PEAK_SAVER_RESULT,
    SENSOR_PEAK_SAVER_REWARDS,
)
from custom_components.bchydro.coordinator import BCHydroDataUpdateCoordinator
from custom_components.bchydro.peak_saver import (
    _parse_clock,
    latest_result,
    parse_event_info,
    parse_rewards,
    parse_season,
    parse_timeline,
    parse_window,
    public_event,
    read_timeline,
)
from custom_components.bchydro.sensor import SENSOR_TYPES, _peak_saver_attributes

FIXTURES = Path(__file__).parent / "fixtures"
# The mobile layout (what a browser shows) and the desktop one (what the
# integration receives): both must give the same events
TIMELINE = (FIXTURES / "peak_saver_timeline.html").read_text()
TIMELINE_DESKTOP = (FIXTURES / "peak_saver_timeline_desktop.html").read_text()
LAYOUTS = pytest.mark.parametrize("page", [TIMELINE, TIMELINE_DESKTOP], ids=["mobile", "desktop"])

# getPeakSaverEventInfo.html for the Nov 25 2026 event (account id replaced)
EVENT_INFO = {
    "heading": "Wed, Nov 25, 2026 - 4 p.m. to 6 p.m.",
    "accountId": "1234567",
    "profileId": None,
    "baseLine": "8.40",
    "totalKwh": "2.10",
    "changeInConsumption": -6.30,
    "status": "PASS",
    "consumptionDetails": [
        "Sunday, November 22, 2026 = 9.60 kWh",
        "Monday, November 23, 2026 = 7.80 kWh",
        "Tuesday, November 24, 2026 = 7.80 kWh",
    ],
    "consumptions": [9.60, 7.80, 7.80],
    "creditAmount": 3,
    "savingPercentage": 72,
    "threshold": 20,
}


# peak-saver-rewards-data.html?seasonCode=FY26-27 after two $3 events (ids replaced)
REWARDS = {
    "accountId": "1234567",
    "profileId": "example",
    "seasonCode": "FY26-27",
    "totalRewardsAmount": 6.0,
    "rewards": [
        {
            "type": "REWARD",
            "description": "Event rewards",
            "rewardedDate": None,
            "creditAmount": 6.0,
        }
    ],
}
CURRENT_SEASON = {"code": "FY26-27", "name": "Winter 2026-27"}


def card(date_text: str = "Wednesday, November 25, 2026", body: str = "") -> str:
    return (
        '<div class="ps-event-card">'
        f'<div class="ps-event-date">{date_text}</div>'
        '<div class="ps-event-time">4 p.m. to 6 p.m.</div>'
        f"{body}</div>"
    )


# --- Parsing -----------------------------------------------------------------


@LAYOUTS
def test_parse_timeline_reads_every_card(page: str) -> None:
    events = parse_timeline(page)

    assert len(events) == 5
    nov25 = events[0]
    assert nov25 == {
        "date": "2026-11-25",
        "window": "4 p.m. to 6 p.m.",
        "start": "2026-11-25T16:00:00-07:00",
        "end": "2026-11-25T18:00:00-07:00",
        "season": "FY26-27",
        "status": "Successful",
        "outcome": "success",
        "devices_only": False,
        "reward": 3.0,
        "baseline_kwh": 8.40,
        "actual_kwh": 2.1,
        "change_percent": -75.0,
        "reduction_target_percent": 20.0,
        "event_id": "1000369",
        "account_id": "1234567",
    }

    devices = events[1]
    assert devices["devices_only"] is True
    assert devices["status"] == "Completed"
    assert devices["reward"] is None
    assert devices["baseline_kwh"] is None
    assert devices["event_id"] is None

    failed = events[3]
    assert (failed["status"], failed["outcome"], failed["reward"]) == ("Unsuccessful", "fail", 0.0)
    assert failed["change_percent"] == -18.0

    cancelled = events[4]
    assert (cancelled["status"], cancelled["outcome"]) == ("Cancelled", "cancelled")
    assert cancelled["baseline_kwh"] is None
    assert cancelled["event_id"] is None


def test_parse_timeline_skips_cards_without_a_date() -> None:
    assert parse_timeline(card("Sometime soon")) == []


def test_a_card_without_status_or_season() -> None:
    (event,) = parse_timeline(card())
    assert event["status"] is None
    assert event["outcome"] is None
    assert event["season"] is None


def test_an_increase_is_positive_and_blank_metrics_are_ignored() -> None:
    body = (
        '<div class="psm-metric-row"><div class="psm-metric-row-label">Change</div>'
        '<div class="psm-metric-row-value">5% increase</div></div>'
        '<div class="psm-metric-row"><div class="psm-metric-row-value">orphan</div></div>'
        '<div class="psm-metric-row"><div class="psm-metric-row-label">Actual usage</div>'
        '<div class="psm-metric-row-value">n/a</div></div>'
    )
    (event,) = parse_timeline(card(body=body))
    assert event["change_percent"] == 5.0
    assert event["actual_kwh"] is None


def test_a_status_with_only_its_base_class() -> None:
    (event,) = parse_timeline(card(body='<div class="ps-event-status">Pending</div>'))
    assert event["status"] == "Pending"
    assert event["outcome"] is None


@pytest.mark.parametrize(
    ("window", "start", "end"),
    [
        ("4 p.m. to 6 p.m.", "16:00", "18:00"),
        ("7 a.m. to 10 a.m.", "07:00", "10:00"),
        ("5:30 p.m. to 9 p.m.", "17:30", "21:00"),
        ("11 a.m. to noon", "11:00", "12:00"),
        ("12 a.m. to 1 a.m.", "00:00", "01:00"),
    ],
)
def test_parse_window(window: str, start: str, end: str) -> None:
    first, last = parse_window(date(2026, 11, 25), window)
    assert first is not None and last is not None
    assert (first.strftime("%H:%M"), last.strftime("%H:%M")) == (start, end)
    assert first.utcoffset() == last.utcoffset()


@pytest.mark.parametrize("window", ["all evening", "4 p.m. to later", "", "soon to 6 p.m."])
def test_parse_window_unreadable(window: str) -> None:
    assert parse_window(date(2026, 11, 25), window) == (None, None)


def test_parse_window_past_midnight_ends_next_day() -> None:
    first, last = parse_window(date(2026, 11, 25), "11:30 p.m. to 12:30 a.m.")
    assert first is not None and last is not None
    assert first.date() == date(2026, 11, 25)
    assert last.date() == date(2026, 11, 26)
    assert last.hour == 0 and last.minute == 30


def test_parse_clock_midnight() -> None:
    clock = _parse_clock("midnight")
    assert clock is not None and clock.hour == 0


def test_parse_event_info() -> None:
    assert parse_event_info(EVENT_INFO) == {
        "baseline_days": [
            {"date": "2026-11-22", "kwh": 9.60},
            {"date": "2026-11-23", "kwh": 7.80},
            {"date": "2026-11-24", "kwh": 7.80},
        ],
        "bc_hydro_status": "PASS",
    }


def test_parse_event_info_tolerates_odd_answers() -> None:
    assert parse_event_info(None) == {}
    assert parse_event_info({"consumptionDetails": ["garbage", "Someday = 3 kWh"]}) == {
        "baseline_days": [],
        "bc_hydro_status": None,
    }


@LAYOUTS
def test_parse_season(page: str) -> None:
    assert parse_season(page) == CURRENT_SEASON


def test_read_timeline_gives_events_and_season() -> None:
    events, season = read_timeline(TIMELINE_DESKTOP)
    assert len(events) == 5
    assert season == CURRENT_SEASON


@pytest.mark.parametrize(
    ("page", "season"),
    [
        # The hidden field wins over the picker's order
        (
            '<input id="current-season-code" value=" FY25-26 ">'
            '<select id="event-filter"><option value="FY26-27">Winter 2026-27</option>'
            '<option value="FY25-26">Winter 2025-26</option></select>',
            {"code": "FY25-26", "name": "Winter 2025-26"},
        ),
        # An empty hidden field: the picker's first season, named by its text
        (
            '<input id="current-season-code" value="">'
            '<select id="event-filter"><option value="">All</option>'
            '<option value="FY24-25">Winter 2024-25</option></select>',
            {"code": "FY24-25", "name": "Winter 2024-25"},
        ),
        # A season the picker does not name, and a picker option without a name
        ('<input id="current-season-code" value="FY27-28">', {"code": "FY27-28", "name": "FY27-28"}),
        ('<select id="event-filter"><option value="FY23-24"></option></select>', {"code": "FY23-24", "name": "FY23-24"}),
        # The "Join Peak Saver" page: no season at all
        ("<html>Join Peak Saver</html>", None),
        ('<input id="current-season-code">', None),
    ],
)
def test_parse_season_cases(page: str, season: dict[str, str] | None) -> None:
    assert parse_season(page) == season


def test_parse_rewards() -> None:
    assert parse_rewards(REWARDS) == {
        "total": 6.0,
        "rewards": [
            {"type": "REWARD", "description": "Event rewards", "date": None, "amount": 6.0}
        ],
    }


def test_parse_rewards_lists_only_credits() -> None:
    info = {
        "rewards": [
            {"type": "REWARD", "description": "Event rewards", "creditAmount": 0.1},
            {"type": "BONUS", "description": "Season bonus", "rewardedDate": "2027-04-01", "creditAmount": "0.2"},
            {"type": "REF", "description": "Referral", "creditAmount": 0},
            {"type": "REWARD", "description": "Adjustment", "creditAmount": -3},
            {"type": "REWARD", "description": "Pending", "creditAmount": None},
            {"type": "REWARD", "description": "Garbled", "creditAmount": "n/a"},
            "not an entry",
        ]
    }

    rewards = parse_rewards(info)

    assert rewards is not None
    assert rewards["total"] == 0.3
    assert [(r["type"], r["date"], r["amount"]) for r in rewards["rewards"]] == [
        ("REWARD", None, 0.1),
        ("BONUS", "2027-04-01", 0.2),
    ]


def test_parse_rewards_tolerates_odd_answers() -> None:
    assert parse_rewards(None) is None
    assert parse_rewards([]) is None
    assert parse_rewards({}) == {"total": 0.0, "rewards": []}
    assert parse_rewards({"rewards": None}) == {"total": 0.0, "rewards": []}


@LAYOUTS
def test_latest_result_ignores_device_cards(page: str) -> None:
    events = parse_timeline(page)
    latest = latest_result(events)
    assert latest is not None and latest["event_id"] == "1000369"
    assert latest_result([e for e in events if e["devices_only"]]) is None


def test_latest_result_falls_back_to_the_date() -> None:
    events = [
        {"devices_only": False, "start": None, "date": "2026-11-19"},
        {"devices_only": False, "start": None, "date": "2026-11-25"},
    ]
    assert latest_result(events) == events[1]


def test_public_event_drops_portal_ids() -> None:
    event = parse_timeline(TIMELINE)[0]
    shown = public_event(event)
    assert "event_id" not in shown and "account_id" not in shown
    assert shown["status"] == "Successful"


# --- API ---------------------------------------------------------------------


def response(status: int = 200, text: str = "", url: str = PEAK_SAVER_TIMELINE_URL) -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.url = url
    resp.text = AsyncMock(return_value=text)
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


@pytest.fixture
async def client() -> BCHydroApiClient:
    session = MagicMock(spec=aiohttp.ClientSession)
    api = BCHydroApiClient("user@example.com", "pw", session=session)
    api._authenticated = True
    api.authenticate = AsyncMock(return_value=True)  # type: ignore[method-assign]
    return api


async def test_get_timeline(client: BCHydroApiClient) -> None:
    client._provided_session.get.return_value = response(text=TIMELINE)  # type: ignore[union-attr]

    assert await client.get_peak_saver_timeline() == TIMELINE
    client.authenticate.assert_not_called()  # type: ignore[attr-defined]


async def test_get_timeline_logs_in_first(client: BCHydroApiClient) -> None:
    client._authenticated = False
    client._provided_session.get.return_value = response(text=TIMELINE)  # type: ignore[union-attr]

    await client.get_peak_saver_timeline()
    client.authenticate.assert_awaited_once()  # type: ignore[attr-defined]


async def test_get_timeline_logs_in_again_when_the_session_expired(
    client: BCHydroApiClient,
) -> None:
    client._provided_session.get.side_effect = [  # type: ignore[union-attr]
        response(text="<html>login</html>", url="https://app.bchydro.com/BCHCustomerPortal/web/login.html"),
        response(text=TIMELINE),
    ]

    assert await client.get_peak_saver_timeline() == TIMELINE
    client.authenticate.assert_awaited_once()  # type: ignore[attr-defined]


async def test_get_timeline_gives_up_after_one_new_login(client: BCHydroApiClient) -> None:
    client._provided_session.get.side_effect = [response(status=401), response(status=403)]  # type: ignore[union-attr]

    with pytest.raises(BCHydroApiError, match="right after logging in"):
        await client.get_peak_saver_timeline()


async def test_get_timeline_server_error(client: BCHydroApiClient) -> None:
    client._provided_session.get.return_value = response(status=503)  # type: ignore[union-attr]

    with pytest.raises(BCHydroConnectionError, match="status 503"):
        await client.get_peak_saver_timeline()


async def test_get_timeline_network_error(client: BCHydroApiClient) -> None:
    client._provided_session.get.side_effect = aiohttp.ClientError("down")  # type: ignore[union-attr]

    with pytest.raises(BCHydroConnectionError, match="Network error"):
        await client.get_peak_saver_timeline()


async def test_get_timeline_without_a_session() -> None:
    api = BCHydroApiClient("user@example.com", "pw")
    api._authenticated = True

    with pytest.raises(BCHydroApiError, match="Session not initialized"):
        await api.get_peak_saver_timeline()


async def test_get_event_info(client: BCHydroApiClient) -> None:
    import json

    get = client._provided_session.get  # type: ignore[union-attr]
    get.return_value = response(text=json.dumps(EVENT_INFO), url=PEAK_SAVER_EVENT_INFO_URL)

    assert await client.get_peak_saver_event_info("1234567", "1000369") == EVENT_INFO
    assert get.call_args.kwargs["params"] == {"accountId": "1234567", "eventId": "1000369"}


async def test_get_event_info_not_json(client: BCHydroApiClient) -> None:
    client._provided_session.get.return_value = response(  # type: ignore[union-attr]
        text="<html>oops</html>", url=PEAK_SAVER_EVENT_INFO_URL
    )

    with pytest.raises(BCHydroApiError, match="not JSON"):
        await client.get_peak_saver_event_info("1234567", "1000369")


async def test_get_rewards(client: BCHydroApiClient) -> None:
    import json

    get = client._provided_session.get  # type: ignore[union-attr]
    get.return_value = response(text=json.dumps(REWARDS), url=PEAK_SAVER_REWARDS_URL)

    assert await client.get_peak_saver_rewards("FY26-27") == REWARDS
    assert get.call_args.args[0] == PEAK_SAVER_REWARDS_URL
    assert get.call_args.kwargs["params"] == {"seasonCode": "FY26-27"}


async def test_get_rewards_not_json(client: BCHydroApiClient) -> None:
    # What BC Hydro sends without a season code: its "service unavailable" page
    client._provided_session.get.return_value = response(  # type: ignore[union-attr]
        text="<html>Service unavailable</html>",
        url="https://app.bchydro.com/BCHCustomerPortal/web/service_unavailable.html",
    )

    with pytest.raises(BCHydroApiError, match="rewards were not JSON"):
        await client.get_peak_saver_rewards("FY26-27")


# --- Coordinator ---------------------------------------------------------------


@pytest.fixture
def coordinator(hass: HomeAssistant, mock_config_entry) -> BCHydroDataUpdateCoordinator:
    api = MagicMock()
    api.get_peak_saver_timeline = AsyncMock(return_value=TIMELINE)
    api.get_peak_saver_event_info = AsyncMock(return_value=EVENT_INFO)
    api.get_peak_saver_rewards = AsyncMock(return_value=REWARDS)
    api.get_peak_saver_dashboard = AsyncMock(return_value="")
    return BCHydroDataUpdateCoordinator(hass, api, mock_config_entry)


async def test_coordinator_reads_results_and_baseline_days(
    coordinator: BCHydroDataUpdateCoordinator,
) -> None:
    result = await coordinator._fetch_peak_saver()

    assert result["latest"]["date"] == "2026-11-25"
    assert result["details"]["baseline_days"][0] == {"date": "2026-11-22", "kwh": 9.60}
    coordinator.client.get_peak_saver_event_info.assert_awaited_once_with("1234567", "1000369")

    # The details of a finished event never change: not asked for again
    await coordinator._fetch_peak_saver()
    coordinator.client.get_peak_saver_event_info.assert_awaited_once()


async def test_coordinator_keeps_the_last_result_when_the_timeline_fails(
    coordinator: BCHydroDataUpdateCoordinator,
) -> None:
    first = await coordinator._fetch_peak_saver()
    coordinator.client.get_peak_saver_timeline.side_effect = BCHydroConnectionError("down")

    assert await coordinator._fetch_peak_saver() is first


async def test_coordinator_warns_once_while_the_timeline_keeps_failing(
    coordinator: BCHydroDataUpdateCoordinator, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.bchydro.coordinator")
    coordinator.client.get_peak_saver_timeline.side_effect = BCHydroApiError("no access")

    for _ in range(3):
        await coordinator._fetch_peak_saver()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "Failed to get Peak Saver results" in warnings[0].getMessage()
    assert sum("Still failing" in r.getMessage() for r in caplog.records) == 2

    # Once it works again, a later failure is reported again
    coordinator.client.get_peak_saver_timeline.side_effect = None
    await coordinator._fetch_peak_saver()
    assert any("available again" in r.getMessage() for r in caplog.records)
    coordinator.client.get_peak_saver_timeline.side_effect = BCHydroApiError("no access")
    await coordinator._fetch_peak_saver()
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


async def test_coordinator_without_event_details(
    coordinator: BCHydroDataUpdateCoordinator,
) -> None:
    coordinator.client.get_peak_saver_event_info.side_effect = BCHydroApiError("no")

    result = await coordinator._fetch_peak_saver()

    assert result["latest"]["status"] == "Successful"
    assert result["details"] == {}


async def test_coordinator_does_not_ask_details_for_events_without_results(
    coordinator: BCHydroDataUpdateCoordinator,
) -> None:
    coordinator.client.get_peak_saver_timeline.return_value = card(
        body='<div class="ps-event-status cancelled">Cancelled</div>'
        '<div class="ps-inline-baseline-calculation" data-account-id="1" data-event-id="2"></div>'
    )

    result = await coordinator._fetch_peak_saver()

    assert result["latest"]["status"] == "Cancelled"
    coordinator.client.get_peak_saver_event_info.assert_not_called()


async def test_coordinator_not_enrolled(coordinator: BCHydroDataUpdateCoordinator) -> None:
    coordinator.client.get_peak_saver_timeline.return_value = "<html>Join Peak Saver</html>"

    result = await coordinator._fetch_peak_saver()

    assert result == {
        "events": [],
        "latest": None,
        "details": {},
        "season": None,
        "rewards": None,
        "scheduled": None,
    }
    description = next(d for d in SENSOR_TYPES if d.key == SENSOR_PEAK_SAVER_RESULT)
    assert description.value_fn({"peak_saver": result}) == "Not enrolled"
    assert description.attr_fn({"peak_saver": result}) == {}  # type: ignore[misc]
    # No season to ask the rewards for
    coordinator.client.get_peak_saver_rewards.assert_not_called()
    coordinator.client.get_peak_saver_dashboard.assert_not_called()
    rewards = next(d for d in SENSOR_TYPES if d.key == SENSOR_PEAK_SAVER_REWARDS)
    assert rewards.value_fn({"peak_saver": result}) is None


async def test_coordinator_reads_the_season_rewards(
    coordinator: BCHydroDataUpdateCoordinator,
) -> None:
    result = await coordinator._fetch_peak_saver()

    assert result["season"] == CURRENT_SEASON
    assert result["rewards"]["total"] == 6.0
    coordinator.client.get_peak_saver_rewards.assert_awaited_once_with("FY26-27")

    # Rewards can change after any event: asked for on every update
    await coordinator._fetch_peak_saver()
    assert coordinator.client.get_peak_saver_rewards.await_count == 2


@pytest.mark.parametrize(
    "failure",
    [
        {"side_effect": BCHydroApiError("rewards were not JSON")},
        {"return_value": ["not", "an", "object"]},
    ],
    ids=["error", "odd-answer"],
)
async def test_coordinator_keeps_the_season_rewards_when_they_fail(
    coordinator: BCHydroDataUpdateCoordinator, failure: dict
) -> None:
    first = await coordinator._fetch_peak_saver()
    coordinator.client.get_peak_saver_rewards.configure_mock(**failure)

    result = await coordinator._fetch_peak_saver()

    assert result["rewards"] == first["rewards"]
    assert result["rewards"]["total"] == 6.0


async def test_coordinator_does_not_keep_last_seasons_rewards(
    coordinator: BCHydroDataUpdateCoordinator,
) -> None:
    await coordinator._fetch_peak_saver()
    coordinator.client.get_peak_saver_timeline.return_value = TIMELINE.replace(
        '<option value="FY26-27" label="Winter 2026-27"></option>',
        '<option value="FY27-28" label="Winter 2027-28"></option>'
        '<option value="FY26-27" label="Winter 2026-27"></option>',
    )
    coordinator.client.get_peak_saver_rewards.side_effect = BCHydroConnectionError("down")

    result = await coordinator._fetch_peak_saver()

    assert result["season"] == {"code": "FY27-28", "name": "Winter 2027-28"}
    assert result["rewards"] is None


async def test_coordinator_first_rewards_failure_leaves_them_unknown(
    coordinator: BCHydroDataUpdateCoordinator,
) -> None:
    coordinator.client.get_peak_saver_rewards.side_effect = BCHydroConnectionError("down")

    result = await coordinator._fetch_peak_saver()

    assert result["latest"]["status"] == "Successful"
    assert result["rewards"] is None


# --- Sensor ------------------------------------------------------------------


@LAYOUTS
def test_sensor_shows_the_latest_result(page: str) -> None:
    events = parse_timeline(page)
    data = {
        "peak_saver": {
            "events": events,
            "latest": latest_result(events),
            "details": parse_event_info(EVENT_INFO),
        }
    }
    description = next(d for d in SENSOR_TYPES if d.key == SENSOR_PEAK_SAVER_RESULT)

    assert description.value_fn(data) == "Successful"
    attrs = description.attr_fn(data)  # type: ignore[misc]
    assert attrs["reward"] == 3.0
    assert attrs["baseline_kwh"] == 8.40
    assert attrs["baseline_days"][2] == {"date": "2026-11-24", "kwh": 7.80}
    assert "account_id" not in attrs
    # Household results only, newest first
    assert [e["date"] for e in attrs["recent_events"]] == [
        "2026-11-25",
        "2026-11-19",
        "2026-02-19",
        "2025-12-11",
    ]
    assert all("event_id" not in e for e in attrs["recent_events"])


def test_sensor_without_peak_saver_data() -> None:
    description = next(d for d in SENSOR_TYPES if d.key == SENSOR_PEAK_SAVER_RESULT)

    assert description.value_fn({}) is None
    assert _peak_saver_attributes({}) == {}
    assert _peak_saver_attributes({"peak_saver": {"latest": None}}) == {}
    only_latest = {"peak_saver": {"latest": parse_timeline(TIMELINE)[0]}}
    assert _peak_saver_attributes(only_latest)["recent_events"] == []


def test_rewards_sensor() -> None:
    data = {"peak_saver": {"season": CURRENT_SEASON, "rewards": parse_rewards(REWARDS)}}
    description = next(d for d in SENSOR_TYPES if d.key == SENSOR_PEAK_SAVER_REWARDS)

    assert description.native_unit_of_measurement == "$"
    assert description.device_class == "monetary"
    assert description.value_fn(data) == 6.0
    assert description.attr_fn(data) == {  # type: ignore[misc]
        "season": "FY26-27",
        "season_name": "Winter 2026-27",
        "rewards": [
            {"type": "REWARD", "description": "Event rewards", "date": None, "amount": 6.0}
        ],
    }


def test_rewards_sensor_before_the_first_reward() -> None:
    """Enrolled, nothing earned yet this season: $0, not unknown."""
    data = {"peak_saver": {"season": CURRENT_SEASON, "rewards": parse_rewards({"rewards": []})}}
    description = next(d for d in SENSOR_TYPES if d.key == SENSOR_PEAK_SAVER_REWARDS)

    assert description.value_fn(data) == 0.0
    assert description.attr_fn(data)["rewards"] == []  # type: ignore[misc]


def test_rewards_sensor_without_rewards() -> None:
    description = next(d for d in SENSOR_TYPES if d.key == SENSOR_PEAK_SAVER_REWARDS)

    assert description.value_fn({}) is None
    assert description.attr_fn({}) == {}  # type: ignore[misc]
    assert description.attr_fn({"peak_saver": {"season": None, "rewards": None}}) == {}  # type: ignore[misc]


def test_desktop_device_cards_read_their_inner_status() -> None:
    devices = parse_timeline(TIMELINE_DESKTOP)[1]
    assert devices["devices_only"] is True
    assert (devices["status"], devices["outcome"]) == ("Completed", "success")


def test_a_card_whose_only_status_wraps_itself_has_none() -> None:
    """Defensive: never pick a wrapper without its own status."""
    from bs4 import BeautifulSoup

    from custom_components.bchydro.peak_saver import _status

    soup = BeautifulSoup(card(), "html.parser")
    assert _status(soup.select_one(".ps-event-card")) is None
