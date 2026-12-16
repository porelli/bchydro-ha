# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.6.0-beta1] - 2026-12-16

Pre-release, offered by HACS only with pre-releases turned on.

### Added
- *User agent* option, in the setup form and on the first Configure screen: how
  the integration identifies itself to BC Hydro. Empty (the default) keeps
  `bchydro-ha/<version>`. Since December 16, BC Hydro resets every connection
  whose user agent contains `bchydro-ha` (#15). Only printable ASCII is
  accepted, up to 256 characters; the diagnostics show the user agent in use.

## [0.5.0] - 2026-12-13

### Added
- **Peak Saver next event** sensor and **Peak Saver event active** binary
  sensor. BC Hydro shows an announced event (about a day ahead) on the Peak
  Saver dashboard until it ends; the timeline only lists it afterwards. The
  dashboard is now read with each update, with the same login (one more
  page, accounts enrolled in Peak Saver only). The sensor gives the start of
  the event that is on now or comes next, with its end, status, target and
  reward; the binary sensor is on from the start to the end and switches at
  those times without waiting for an update. Times come from the date and the
  window, or from the page's countdown when the text cannot be read (its text
  versions carry a "PST" label on UTC-7 times and are not used).

### Changed
- The README lists **Results pending**, the Peak Saver result BC Hydro shows
  after an event until it has judged it.
- When BC Hydro turns the login away while the integration starts (#12), it
  still starts, with the sensors unavailable, and signs in again at the next
  scheduled check (on the daily schedule, the hourly retry). Before, the
  failed start made Home Assistant retry it, and so sign in, every ten
  minutes, about 144 times a day. The outage is still counted and reported in
  Repairs as before.

## [0.4.2] - 2026-12-09

### Added
- Ukrainian translation (#11).

### Changed
- The integration identifies itself to BC Hydro as `bchydro-ha/<version>`
  (for example `bchydro-ha/0.4.2`), the usual name/version form, read from
  the manifest so it always matches the installed release. Earlier versions
  sent the project's address, which BC Hydro has refused since December 8
  2026 by resetting the connection (#12).
- A login BC Hydro cuts off is reported as BC Hydro refusing logins, not as
  BC Hydro being unreachable.

### Fixed
- An outage that never ends is no longer hidden. When it started is now
  remembered across setup retries and restarts: before, a setup that kept
  failing started the count again on every retry, so the Repairs notice never
  appeared. After 3 hours the notice is a warning, after a day an error, and
  the log gets an ERROR line once a day while it lasts.

## [0.4.1] - 2026-12-03

### Added
- A Repairs warning when the system's time zone data is older than BC's
  change to permanent UTC-7 (March 2026). Such data still moves BC and Alberta
  back an hour in November, so the daily figures land an hour off. It names
  the offsets found and clears once the data is updated and the integration is
  set up again.

### Fixed
- History whose hourly values do not match its running totals (as some
  statistics import tools leave it; the Energy dashboard reads only the totals)
  no longer shows wrong usage after the 30-day rebuild or a time zone move. An
  hour BC Hydro no longer reports keeps the usage its total shows, and moving
  to BC time no longer puts a large jump at the start of the history (#10).
- Homes set to Alberta time read each reading's time from BC Hydro's own offset
  plus one hour, and moving the history uses that fixed hour, instead of
  looking both up in this system's time zone data. In 0.4.0, time zone data
  older than March 2026 left every Alberta reading an hour late while the
  history still moved.
- Dates computed in BC time used a fixed UTC-8, which BC has not used since it
  stayed on UTC-7 in March 2026: a billing date BC Hydro gives without a time
  showed an hour off, and data requests carried the wrong offset. They now use
  BC's time zone, with the offset BC had on that date.

## [0.4.0] - 2026-12-03

### Added
- *Your home's time zone* option: **BC time** (default) or **Alberta time
  (East Kootenay)**. BC Hydro writes each reading in the home's local clock
  time but always attaches BC's UTC offset, so in the East Kootenay, which
  keeps Alberta time, readings showed an hour late (#7: a heat pump measured in
  Home Assistant used more than the whole house in one hour). With Alberta time
  selected, BC Hydro's times are read as Alberta time. Changing the setting
  moves the recorded history once, by one hour, and changing it back moves it
  back; each hour keeps its reading and running total exactly as stored, so
  the Energy dashboard's totals are unchanged. The daily figures follow the
  home's days.
- **Peak Saver rewards** sensor: what the current Peak Saver season has earned
  so far, the total on BC Hydro's Peak Saver Rewards page (event rewards plus
  any bonus or referral credits), with each credit as an attribute. Read with
  the timeline: one small JSON request per update, for the season the timeline
  names. A failed read keeps the season's last total; accounts not enrolled in
  Peak Saver leave it unknown.

### Removed
- The *Daily figures follow* option added in 0.3.1. It was based on a wrong
  reading of #7: for East Kootenay homes, choosing "Home Assistant's time zone"
  made the daily figures worse. *Your home's time zone* fixes the actual cause.
  If you changed it, nothing needs doing: the setting is simply ignored.

## [0.3.1] - 2026-12-01

### Added
- *Daily figures follow* option: the daily sensors ("yesterday" and the daily
  breakdown) can use Home Assistant's time zone instead of BC Hydro's days.
  BC Hydro labels and totals days in BC time (UTC-7); the East Kootenay keeps
  Alberta time (UTC-6 all year), so its local days are an hour off BC Hydro's
  (#7). The default stays BC Hydro's days, which match the portal and the bill.
  Readings are never moved.

### Fixed
- Hours BC Hydro marks as ESTIMATED were left out of the Energy dashboard.
  BC Hydro estimates a reading when the meter did not report, and often keeps
  the estimate (it bills on it); since 0.2.1 the statistics rebuild only took
  ACTUAL hours, so on estimated days the dashboard showed a fraction of the
  real use (on one account 108 hours, 32.67 kWh over Nov 21-30 2026; Nov 27
  showed 0.13 kWh instead of 5.96). Estimated readings are now recorded and
  replaced when BC Hydro finalizes them; the first import after updating fills
  in the last 30 days.
- The diagnostics' `latest_hourly` showed BC Hydro's trailing INVALID padding
  instead of the newest real readings; it now lists the newest readings and
  how many padding hours follow them.

## [0.3.0] - 2026-11-29

### Added
- Energy sent to the grid, for net metering accounts: BC Hydro's hourly
  consumption answer already carried it as a GENERATION tier. It is recorded as
  the `bchydro:energy_generation` statistic (one per account), ready for the
  Energy dashboard's "Return to grid", and follows BC Hydro's corrections over
  the same 30-day window as consumption, using the same rewrite code. Same
  request, no extra load on BC Hydro. Accounts without generation get no
  statistic.
- **Peak Saver result** sensor: BC Hydro's verdict on the latest Peak Saver
  event (Successful, Unsuccessful, Cancelled), with the reward, baseline,
  actual usage, change, target, the days the baseline was averaged from, and
  the last 10 results. Read from the Peak Saver timeline once per update, in
  either the desktop or the mobile layout BC Hydro serves; the baseline days
  are fetched once per event. "Devices only" cards are left out of the result.
  Accounts with no Peak Saver event show "Not enrolled". Failures never hold
  back the consumption data, and a timeline that keeps failing is logged as a
  warning once, then at debug level until it works again.

### Changed
- **Breaking:** the sensors no longer carry the `account_id`,
  `account_number` and `profile_id` attributes. State attributes reach every
  Home Assistant user, the recorder, backups and voice or AI assistants, and
  these identify the customer to BC Hydro. Diagnostics already redacted them.
  `account_type` and `last_update` stay. Templates or automations that read
  those attributes need updating.

## [0.2.2] - 2026-11-18

### Fixed
- "Yesterday consumption" could show a single hour instead of the whole day
  (1.68 kWh for a home using about 63 kWh a day, #6). Since 0.2.1 days were
  grouped in Home Assistant's time zone; with Home Assistant set to a zone east
  of BC, BC Hydro's last hour formed a day of its own. Days now always follow BC
  time, and "yesterday" is the latest complete day.
- The morning check now retries when BC Hydro is slow. While it publishes the
  day's data (around 8:00 BC) requests took 25-90 s and some timed out; the
  check was then treated as done, so that day was missing from the Energy
  dashboard until the next morning. Consumption requests now get 120 s, and a
  check whose data or statistics did not come through is retried at the
  configured retry interval.
- A failed fetch no longer blanks "yesterday" until the retry: the last good
  daily figures are kept.
- Re-authenticating an entry that was removed in the meantime now stops with a
  message; it used to accept the password and show the same form again.

### Added
- The diagnostics download now includes the Home Assistant and BC time zones,
  the update schedule state, the newest days with their hour counts and BC
  Hydro's newest hourly labels, so a report like #6 can be checked from one
  file. Personal details stay redacted.

### Changed
- The test suite covers every line and branch of the integration, and CI plus
  a pre-push hook fail any change that lowers coverage below 100%. Unreachable
  code found along the way was removed.

## [0.2.1] - 2026-11-09

### Fixed
- Energy dashboard figures now follow BC Hydro's corrections. BC Hydro revises
  data it already published, sometimes weeks later: it relabelled the hours
  around its November 2026 clock change (BC itself stayed on UTC-7), and
  revised whole days of readings by up to 4.8 kWh. The integration never
  updated an hour once recorded, so those days stayed wrong. Every import now
  rebuilds the last 30 days from BC Hydro's current data, writing only from the
  first hour that differs. On one account this brought every day from Oct 20
  to Nov 8 in line with BC Hydro's own daily totals (13 of 20 before); the
  first import after updating repairs existing history the same way.
- Daily figures (yesterday's consumption and cost, the daily breakdown) follow
  BC's clock again. BC Hydro labels its data -08:00 while BC is at UTC-7, so
  since November 1 days were split at 1 AM and "yesterday" was an hour short.
- The *Rate plan* sensor showed "unknown" on every account: it read a field BC
  Hydro does not send. It now shows the plan BC Hydro reports (for example
  "Residential tiered rate"), with the plan code in its attributes.

## [0.2.0] - 2026-11-09

### Added
- A daily update schedule, now the default. BC Hydro publishes usage once a
  day, usually in the morning, so instead of polling around the clock the
  integration checks from a configurable *daily check time* (8:00 by default),
  checks again while that day's data is missing (every hour by default, from
  every 15 minutes to every 3 hours, or not until the next day), then waits for
  the next morning.
  Most days that is one login instead of about twelve, which also makes BC
  Hydro's bot protection less likely to turn the integration away.
- A *Data arrival time* diagnostic sensor showing when data usually arrives for
  your account (typical, earliest and latest time over the last 30 days). It is
  most precise with checks at most two hours apart, as on the daily schedule's
  retries or hourly polling. When the data is always already there at the check,
  it shows when it was ready by (for example "≤08:00"), a sign the check time
  can move earlier. The same summary appears in the options form.

### Changed
- Existing installations move to the daily schedule unless they had set an
  update interval other than the 60-minute default; fixed-interval polling stays
  available under the integration's options.
- The 20-minute keepalive only runs with fixed-interval polling faster than two
  hours, where it can still spare a login; on the daily schedule every check
  signs in afresh anyway.

## [0.1.1] - 2026-11-08

### Fixed
- The integration no longer goes offline about two hours after starting until
  Home Assistant is restarted. BC Hydro ends every login after roughly two
  hours, even an active one; signing in again reused the expired session's
  cookies, which BC Hydro answers with "invalid username or password" and then
  with its login page on every later attempt. Each login now starts from a
  clean session, so the integration recovers on its own at the next refresh.

### Added
- A repair issue under Settings > System > Repairs when BC Hydro data has not
  updated for three hours, showing how long and the last error. It clears
  itself on the next successful update. Previously an outage only showed as
  unavailable sensors and log warnings, which is easy to miss.

### Changed
- Corrected the 0.1.0 notes: the keepalive cannot hold a login beyond BC
  Hydro's two-hour limit, so the integration signs in roughly every two hours
  (about 12 logins a day, down from about 72 before 0.1.0), not once per
  restart.

## [0.1.0] - 2026-11-04

### Fixed
- Stop the repeated re-authentication prompts caused by BC Hydro's invisible
  reCAPTCHA. The integration previously logged in on every request (~72 logins
  a day), which tripped BC Hydro's bot scoring; the resulting bounce back to the
  reCAPTCHA page was then misread as a wrong password and, after three bounces,
  forced a re-authentication.
- A genuinely wrong password (now returned as HTTP 401) is correctly surfaced
  for re-authentication instead of being retried indefinitely as a network
  error.

### Added
- Reuse of a single authenticated session across requests, with a 20-minute
  keepalive that holds one login across the hourly refresh (roughly one login
  per restart instead of ~72 a day).
- A distinct `BCHydroLoginBlockedError` for transient bot-protection blocks,
  which are retried and never trigger re-authentication.
- `tests/test_session_reuse.py` covering session reuse, login classification,
  error-page handling, and the keepalive.

### Changed
- Reworded the "temporarily blocked" message in all 16 languages so it no longer
  blames the user's password for a temporary bot block.
- Relaxed the `beautifulsoup4` requirement from `==4.12.3` to `>=4.12.0` so it
  follows the version Home Assistant bundles. A strict pin is rejected by
  hassfest and can conflict with other integrations.
