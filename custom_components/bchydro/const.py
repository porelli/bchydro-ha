"""Constants for the BC Hydro integration."""
import json
from pathlib import Path

DOMAIN = "bchydro"

# The integration's version, from its manifest, so it never goes stale
VERSION: str = json.loads((Path(__file__).parent / "manifest.json").read_text())["version"]
# How the integration identifies itself to BC Hydro: name and version, so that
# BC Hydro can tell releases apart
USER_AGENT = f"bchydro-ha/{VERSION}"
# Optional replacement for USER_AGENT, set in the setup form or Configure
CONF_USER_AGENT = "user_agent"
USER_AGENT_MAX_LENGTH = 256

# API endpoints
BASE_URL = "https://app.bchydro.com"
LOGIN_PAGE_URL = f"{BASE_URL}/BCHCustomerPortal/web/login.html"
LOGIN_URL = f"{BASE_URL}/sso/UI/Login"
LOGIN_GOTO_URL = f"{BASE_URL}:443/BCHCustomerPortal/web/login.html"
ACCOUNT_PROFILE_URL = f"{BASE_URL}/evportlet/web/account-profile-data.html"
# Lists every account the login has access to, and switches the active one.
# A login with several accounts has no account selected after signing in, so the
# data endpoints answer with HTML instead of JSON until one is chosen.
ACCOUNT_LIST_URL = f"{BASE_URL}/BCHCustomerPortal/web/profileContractAccounts.html"
ACCOUNT_SELECT_URL = f"{BASE_URL}/BCHCustomerPortal/web/accountsOverview.html"
CONSUMPTION_DATA_URL = f"{BASE_URL}/evportlet/web/consumption-data.html"
GLOBAL_DATA_URL = f"{BASE_URL}/evportlet/web/global-data.html"
# Peak Saver: the event timeline (server-rendered HTML) and the JSON with the
# days an event's baseline was averaged from
PEAK_SAVER_TIMELINE_URL = f"{BASE_URL}/BCHCustomerPortal/web/peak-saver-timeline.html"
PEAK_SAVER_EVENT_INFO_URL = f"{BASE_URL}/BCHCustomerPortal/web/getPeakSaverEventInfo.html"
# Announced and running events (the timeline only lists past ones)
PEAK_SAVER_DASHBOARD_URL = f"{BASE_URL}/BCHCustomerPortal/web/peak-saver-program.html"
# The season's rewards (JSON); needs the season code from the timeline
PEAK_SAVER_REWARDS_URL = f"{BASE_URL}/BCHCustomerPortal/web/peak-saver-rewards-data.html"

# Configuration
CONF_USERNAME = "username"
CONF_PASSWORD = "password"

# BC Hydro's days follow BC's clock, whatever time zone Home Assistant runs in
BC_TIME_ZONE = "America/Vancouver"
# The time zone of the home. BC Hydro writes each reading in the home's local
# clock time but always attaches BC's UTC offset, so for the East Kootenay,
# which keeps Alberta time, the offset is an hour wrong (issue #7: a heat pump
# measured in Home Assistant used more than the whole house in one hour).
CONF_HOME_TIME_ZONE = "home_time_zone"
HOME_TZ_BC = "bc"
HOME_TZ_ALBERTA = "alberta"
HOME_TIME_ZONES = {HOME_TZ_BC: BC_TIME_ZONE, HOME_TZ_ALBERTA: "America/Edmonton"}
#: The UTC offsets BC and Alberta have kept since March 8 2026. Time zone data
#: older than that change still moves both clocks back in November.
PERMANENT_UTC_OFFSET_HOURS = {HOME_TZ_BC: -7, HOME_TZ_ALBERTA: -6}
#: Repairs issue raised while the system's time zone data predates that change
STALE_TIME_ZONE_DATA_ISSUE = "stale_time_zone_data"
# Recorded in the entry once its statistics follow a home time zone
APPLIED_HOME_TIME_ZONE = "applied_home_time_zone"

# A day with at least this many hours of readings is complete (23 allows a
# spring-forward day, should BC ever change clocks again)
MIN_HOURS_IN_DAY = 23

# Update schedule. "daily" checks from a time of day until that day's data
# arrives; "interval" polls every update_interval minutes.
CONF_UPDATE_MODE = "update_mode"
CONF_DAILY_CHECK_TIME = "daily_check_time"
# Minutes between checks while the day's data is missing; 0 = no retries
CONF_DAILY_RETRY = "daily_retry_minutes"
CONF_UPDATE_INTERVAL = "update_interval"
UPDATE_MODE_DAILY = "daily"
UPDATE_MODE_INTERVAL = "interval"
DEFAULT_DAILY_CHECK_TIME = "08:00:00"

# Update interval
UPDATE_INTERVAL_MINUTES = 60

# BC Hydro ends a login after under an hour without requests, and after about two
# hours regardless. A cheap request this often stretches each login to that limit,
# so the hourly refresh needs a fresh password login (each of which counts against
# BC Hydro's bot scoring) only about every two hours instead of every hour.
KEEPALIVE_INTERVAL_MINUTES = 20
# Keepalives only help when refreshes are closer together than a login lasts
KEEPALIVE_MAX_UPDATE_INTERVAL_MINUTES = 120

# Limit concurrent updates to avoid overwhelming the API
PARALLEL_UPDATES = 1

# Sensor types
SENSOR_CONSUMPTION_TO_DATE = "consumption_to_date"
SENSOR_COST_TO_DATE = "cost_to_date"
SENSOR_ESTIMATED_CONSUMPTION = "estimated_consumption"
SENSOR_ESTIMATED_COST = "estimated_cost"
SENSOR_YESTERDAY_CONSUMPTION = "yesterday_consumption"
SENSOR_YESTERDAY_COST = "yesterday_cost"
SENSOR_RATE_PLAN = "rate_plan"
SENSOR_BILLING_PERIOD_START = "billing_period_start"
SENSOR_DAYS_IN_BILLING_PERIOD = "days_in_billing_period"
SENSOR_BILLING_PERCENTAGE = "billing_percentage"
SENSOR_DATA_ARRIVAL_TIME = "data_arrival_time"
SENSOR_PEAK_SAVER_RESULT = "peak_saver_result"
SENSOR_PEAK_SAVER_REWARDS = "peak_saver_rewards"
SENSOR_PEAK_SAVER_NEXT_EVENT = "peak_saver_next_event"
BINARY_SENSOR_PEAK_SAVER_EVENT_ACTIVE = "peak_saver_event_active"

# Attributes
ATTR_ACCOUNT_ID = "account_id"
ATTR_ACCOUNT_NUMBER = "account_number"
ATTR_PROFILE_ID = "profile_id"
ATTR_RATE_CATEGORY = "rate_category"
ATTR_RATE_GROUP = "rate_group"
ATTR_ACCOUNT_TYPE = "account_type"
ATTR_BILLING_START = "billing_start"
ATTR_BILLING_END = "billing_end"
ATTR_DAYS_IN_BILLING_PERIOD = "days_in_billing_period"
ATTR_LAST_UPDATE = "last_update"
ATTR_DAILY_CONSUMPTION = "daily_consumption"
