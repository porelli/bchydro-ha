"""Read Peak Saver event results from BC Hydro's timeline page.

The timeline (BCHCustomerPortal/web/peak-saver-timeline.html) is rendered on
BC Hydro's side: every event is a ``.ps-event-card`` holding its date, time
window, status, reward and the baseline/actual usage BC Hydro judged it by.
A second request (getPeakSaverEventInfo.html) returns the days the baseline
was averaged from, which the page only loads when an event is expanded.

BC Hydro serves two layouts of the page: a mobile one (``psm-*`` classes) to
browsers carrying its BCHydroMobile cookie, and a desktop one (``ps-metric``,
``ps-event-reward``) to everything else, which is what this integration gets.
Both are read.

Each event has one card for the household's result and, when smart devices
are enrolled, extra "Completed / Devices only" cards for the same window. The
device cards carry no result of their own and are marked ``devices_only``.

The timeline also names the current season (``FY26-27``), the code the
season's rewards are asked for with (peak-saver-rewards-data.html).
Logins that are not enrolled get the "Join Peak Saver" page instead, which
names no season.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
import logging
import re
from typing import Any
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Tag

from .const import BC_TIME_ZONE

_LOGGER = logging.getLogger(__name__)

#: How many recent household events the sensor lists in its attributes
RECENT_EVENTS = 10

_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_TIME = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\.?", re.IGNORECASE)


def _text(node: Tag | None) -> str:
    """Whitespace-normalised text of a node, or "" if it is missing."""
    if node is None:
        return ""
    return " ".join(node.get_text(" ", strip=True).split())


def _number(text: str) -> float | None:
    """First number in text ("$3", "8.40 kWh", "75% decrease"), if any."""
    match = _NUMBER.search(text.replace(",", ""))
    return float(match.group()) if match else None


def _parse_clock(text: str) -> time | None:
    """Parse "4 p.m.", "5:30 a.m." or "noon" into a time."""
    text = text.strip().lower()
    if text == "noon":
        return time(12)
    if text == "midnight":
        return time(0)
    match = _TIME.fullmatch(text)
    if not match:
        return None
    hour = int(match.group(1)) % 12
    if match.group(3).lower() == "p":
        hour += 12
    return time(hour, int(match.group(2) or 0))


def parse_window(day: date, window: str) -> tuple[datetime | None, datetime | None]:
    """Turn "4 p.m. to 6 p.m." on a day into BC-time start and end datetimes."""
    parts = re.split(r"\s+to\s+", window.strip(), maxsplit=1)
    if len(parts) != 2:
        return None, None
    start, end = _parse_clock(parts[0]), _parse_clock(parts[1])
    if start is None or end is None:
        return None, None
    zone = ZoneInfo(BC_TIME_ZONE)
    begins = datetime.combine(day, start, tzinfo=zone)
    ends = datetime.combine(day, end, tzinfo=zone)
    if ends <= begins:
        # "11:30 p.m. to 12:30 a.m." ends on the next day
        ends = datetime.combine(day + timedelta(days=1), end, tzinfo=zone)
    return begins, ends


#: (metric, its label, its value) in the mobile and the desktop layout
_METRIC_LAYOUTS = (
    (".psm-metric-row", ".psm-metric-row-label", ".psm-metric-row-value"),
    (".ps-metric", ".ps-metric-label", ".ps-metric-value"),
)
#: Where the reward is, most detailed first, in either layout
_REWARD_SELECTORS = (
    ".psm-reward-value",
    ".ps-event-reward",
    ".psm-event-header-reward",
    ".ps-event-header-reward",
)


def _metrics(card: Tag) -> dict[str, str]:
    """The card's "label: value" metric rows, keyed by lower-case label."""
    rows: dict[str, str] = {}
    for metric_sel, label_sel, value_sel in _METRIC_LAYOUTS:
        for metric in card.select(metric_sel):
            label = _text(metric.select_one(label_sel)).lower()
            if label:
                rows[label] = _text(metric.select_one(value_sel))
    return rows


def _status(card: Tag) -> Tag | None:
    """The status element; the desktop device cards nest one inside another."""
    for node in card.select(".ps-event-status"):
        if node.select_one(".ps-event-status") is None:
            return node
    return None


def _reward_text(card: Tag) -> str:
    """Text holding the reward ("$3", "Reward: $3"), or "" if there is none."""
    for selector in _REWARD_SELECTORS:
        text = _text(card.select_one(selector))
        if text:
            return text
    return ""


def _parse_card(card: Tag) -> dict[str, Any] | None:
    """One event card as a dict, or None if it has no readable date."""
    date_text = _text(card.select_one(".ps-event-date"))
    try:
        day = datetime.strptime(date_text, "%A, %B %d, %Y").date()
    except ValueError:
        _LOGGER.debug("Skipping Peak Saver card with unreadable date %r", date_text)
        return None
    window = _text(card.select_one(".ps-event-time"))
    start, end = parse_window(day, window)

    status_node = _status(card)
    classes = [str(c) for c in status_node.get("class") or []] if status_node else []
    outcome = next((c for c in classes if c != "ps-event-status"), None)

    reward_text = _reward_text(card)
    metrics = _metrics(card)
    change_text = metrics.get("change", "")
    change = _number(change_text)
    if change is not None and "decrease" in change_text.lower():
        change = -change

    calc = card.select_one(".ps-inline-baseline-calculation")
    season = next(
        (str(c) for c in card.get("class") or [] if re.fullmatch(r"FY[\w-]+", str(c))),
        None,
    )

    return {
        "date": day.isoformat(),
        "window": window,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "season": season,
        "status": _text(status_node) or None,
        "outcome": outcome,
        "devices_only": card.select_one(".ps-device-only") is not None,
        "reward": _number(reward_text) if reward_text else None,
        "baseline_kwh": _number(metrics.get("baseline usage", "")),
        "actual_kwh": _number(metrics.get("actual usage", "")),
        "change_percent": change,
        "reduction_target_percent": _number(metrics.get("reduction target", "")),
        # Needed to ask for the baseline days; not shown in the sensor
        "event_id": str(calc.get("data-event-id")) if calc and calc.get("data-event-id") else None,
        "account_id": str(calc.get("data-account-id")) if calc and calc.get("data-account-id") else None,
    }


def _soup(page: str | BeautifulSoup) -> BeautifulSoup:
    """The page parsed once: the timeline is large (about 480 kB)."""
    return page if isinstance(page, BeautifulSoup) else BeautifulSoup(page, "html.parser")


def parse_timeline(page: str | BeautifulSoup) -> list[dict[str, Any]]:
    """Every event card on the timeline page, newest first as BC Hydro lists them."""
    events: list[dict[str, Any]] = []
    for card in _soup(page).select(".ps-event-card"):
        event = _parse_card(card)
        if event is not None:
            events.append(event)
    return events


def parse_season(page: str | BeautifulSoup) -> dict[str, str] | None:
    """The current season: its code (for the rewards request) and its name.

    The desktop page names it in a hidden ``#current-season-code``; otherwise it
    is the first season in the picker. None when the page has neither, as the
    "Join Peak Saver" page that logins which are not enrolled get.
    """
    soup = _soup(page)
    names: dict[str, str] = {}
    for option in soup.select("#event-filter option"):
        code = str(option.get("value") or "").strip()
        if code:
            names.setdefault(code, str(option.get("label") or _text(option) or code))
    hidden = soup.select_one("#current-season-code")
    code = str(hidden.get("value") or "").strip() if hidden else ""
    code = code or next(iter(names), "")
    if not code:
        return None
    return {"code": code, "name": names.get(code, code)}


def read_timeline(page_html: str) -> tuple[list[dict[str, Any]], dict[str, str] | None]:
    """The timeline's events and current season, parsing the page once."""
    soup = _soup(page_html)
    return parse_timeline(soup), parse_season(soup)


def _amount(value: Any) -> float | None:
    """A credit amount as a number, or None if it is not one."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_rewards(info: Any) -> dict[str, Any] | None:
    """The useful part of peak-saver-rewards-data.html's JSON answer.

    Like BC Hydro's Rewards page, only credits above zero are listed and the
    total is their sum. None if the answer is not BC Hydro's usual object.
    """
    if not isinstance(info, dict):
        return None
    rewards: list[dict[str, Any]] = []
    for entry in info.get("rewards") or []:
        if not isinstance(entry, dict):
            continue
        amount = _amount(entry.get("creditAmount"))
        if amount is None or amount <= 0:
            continue
        rewards.append(
            {
                "type": entry.get("type"),
                "description": entry.get("description"),
                "date": entry.get("rewardedDate"),
                "amount": amount,
            }
        )
    return {"total": round(float(sum(r["amount"] for r in rewards)), 2), "rewards": rewards}


def parse_event_info(info: Any) -> dict[str, Any]:
    """The useful part of getPeakSaverEventInfo.html's JSON answer."""
    if not isinstance(info, dict):
        return {}
    days: list[dict[str, Any]] = []
    for entry in info.get("consumptionDetails") or []:
        label, _, value = str(entry).partition("=")
        try:
            day = datetime.strptime(label.strip(), "%A, %B %d, %Y").date().isoformat()
        except ValueError:
            continue
        days.append({"date": day, "kwh": _number(value)})
    return {
        "baseline_days": days,
        "bc_hydro_status": info.get("status"),
    }


def household_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Events judged on the household's usage: device-only cards left out."""
    return [event for event in events if not event["devices_only"]]


def latest_result(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The most recent household event, by start (or date when unparsed)."""
    household = household_events(events)
    if not household:
        return None
    return max(household, key=lambda event: event["start"] or event["date"])


def public_event(event: dict[str, Any]) -> dict[str, Any]:
    """An event without the portal ids, for sensor attributes."""
    return {
        key: value
        for key, value in event.items()
        if key not in ("event_id", "account_id")
    }
