# Testing AirSupply Development

Repository URL: `https://github.com/ciceroii/airsupply#ha-dev`.

1. Back up the original AirSupply app in Home Assistant, including its app data. The backup may contain pairing keys; keep it private and local.
2. Add this repository under Settings → Apps → App store → Repositories, then install **AirSupply Development**. The Supervisor builds the image locally from the pinned upstream v0.9.0 image. The build runs the history and export regression tests.
3. Keep **Start on boot** off, **Watchdog** off, and `publish_mqtt: false`. The development app is a different slug and uses separate private data. It does not automatically import pairing credentials from the original.
4. When the AirMini is in standby and not in use for therapy, stop the original AirSupply app and disable its watchdog while testing. Start the development app. Only one app may connect to the AirMini at a time. If the existing Bluetooth bond is present, the development app may still require machine authentication; re-pairing can invalidate the original app's key. Keep the original backup rather than copying or sharing secrets.
5. Open the development app's Ingress page. Add/connect the machine as needed, then request a history sync and check completion of all five signals, CSV timestamps, and received event records. Nightly recorded history groups mask-on/off pairs by the local morning date; the current noon-to-noon window is provisional until closed. The parser does not calculate AHI yet; leak and pressure units are still unverified. EDF export of nested timestamped data is intentionally unavailable; use CSV/JSON.
6. Stop the development app before restarting the original. Re-pair the original if required. Keep the development app stopped when not testing.
7. Only enable `publish_mqtt` after validating a controlled cutover: it uses the same MQTT device/topic identifiers as the original to preserve entity IDs, so the original must remain stopped. Do not enable both publishers together.

The development app never sends therapy-control commands. Do not rely on experimental statistics for clinical treatment decisions.

## Build and source

The Supervisor builds the Dockerfile in this directory from `ghcr.io/ananthb/airsupply:v0.9.0`, using the upstream native Bluetooth protocol library and Python dependencies. The seven modules in `overlay/` are byte-for-byte copies of the patched files in `airsupply/src/airsupply/` on this branch. The regression fixtures are synthetic. The build compiles Python, verifies the native library can load, and executes the bundled tests before an image is installed.

The packaging layout and AppArmor/run scripts are adapted from [ananthb/hass-addons](https://github.com/ananthb/hass-addons) under AGPL-3.0-only; see `LICENSE` in this directory. The application overlay and tests derive from [ananthb/airsupply](https://github.com/ananthb/airsupply) under GPL-3.0-only and retain that license (repository root `LICENSE`).

## Nightly collection (dev.2)

`auto_history` defaults to true. The existing read schedule checks the latest recorded therapy-use time after a successful fresh Standby read. A new use triggers a read-only seven-day sync, skipping the unsupported settings-history operation; partial downloads are retried at most hourly. A provisional local-noon window is refreshed after noon. Active therapy, explicit release and live streaming prevent automatic history sync. Set `history_timezone` to an IANA zone (default `Pacific/Auckland`). The date is the morning date, not the calendar date therapy started. Daytime use in the noon-to-noon period is included.

The latest complete raw capture and uncapped nightly rows per machine are stored separately from pairing keys in the private app data volume (`airsupply-history.json`, mode 0600). Incomplete downloads cannot replace a successful archive, and an unmatched mask-on/off or clipped start of the night is not treated as a complete night's usage. A successful day may be provisional until noon. The archive survives app updates. The compact ingress endpoint `/api/nightly?limit=14` returns archived rows without raw waveforms; JSON export includes the rows.

Recorded mask-on duration and classified recorded terminal events are experimental, not an official therapy-use total or AHI. Compare them with the official machine report before interpreting them clinically. Raw mean/p95/peak values remain unit-unverified and are not published as physical measurements. If publishing is enabled after controlled cutover, four extra MQTT sensors publish the latest recorded night, mask-on hours estimate, recorded event count, and provisional/closed status. MQTT is still off by default.

## Long-term archive (dev.3)

The nightly JSON archive no longer expires at 366 nights. The latest complete raw capture is still kept for the existing export UI, but the minute samples and observed event markers are additionally stored indefinitely in a private SQLite file `/data/airsupply-history.sqlite3` (0600). Existing summaries, pairing, and the latest complete capture are retained; on startup the latest dev.2 capture is imported idempotently. Each complete subsequent capture adds timestamped rows deduplicated per machine and signal. Closed nightly summaries are preserved, while provisional nights can be refreshed. A failed or incomplete pull cannot replace the good raw capture. Older raw data not present in the latest dev.2 capture must be downloaded again from the device if still available.

`GET /api/nightly?limit=366&offset=0` is paginated newest-first by page (chronological rows inside each page), with a total count, first/last date, and per-signal detail coverage. `GET /api/archive/detail?signal=TherapyOneMinutePeriodic-Leak&limit=1000&offset=0` pages archived records chronologically. Optional `start` (inclusive) and `end` (exclusive) are ISO 8601 timestamps. All these endpoints remain private Home Assistant ingress routes. Raw numeric values are not verified clinical units; no AHI is computed.

Explicit longer history requests are read-only and have a bounded timeout scaled to the requested time span, up to ten minutes; the automatic routine still requests seven days. Firmware retention and maximum recoverable duration must be measured, and historical data can only be backfilled if still on the machine. This SQLite archive stores the observed timestamps, values and event names, not every original protocol packet or any live high-frequency stream.

## Historical dashboard (dev.4)

From **History → Explore historical archive**, choose a range and grouping (night/week/month/year). Usage is an experimental estimate; periods include recorded nights only, and missing dates are not treated as zero use. Period mean pressure/leak is weighted by recorded sample count and has unverified units. Recorded events are not AHI. Night drill-down displays UTC-stored timestamps in the archived night's local time zone, marks gaps in raw samples and lists raw respiratory/mask-status markers. Full nightly and raw CSV exports use the persistent archive, not just the last Bluetooth pull; a range CSV exports the current date selection. CSV raw records are sorted by signal and timestamp, and all-history raw export includes any old device-clock markers outside valid nightly windows. Exports are streamed without a long-lived SQLite read lock.

Private ingress endpoints: `GET /api/archive/overview?start=2026-01-01&end=2026-12-31&group=month`, `GET /api/archive/night?date=2026-12-31`, `GET /api/archive/export?format=nightly` or `format=detail`. Range bounds are inclusive local morning dates; optional address scopes the archive to a known machine. Empty nightly measures are unknown.

MQTT discovery includes the existing four nightly sensors plus recorded session count, archive night count and most recent successful sync timestamp. Only durable archive summaries are published. They are available after app startup even if the machine is out of range; live status remains disconnected until a fresh successful read. Publishing remains opt-in and reuses the original AirSupply MQTT identifiers. Stop the original app and disable its automatic startup/watchdog before enabling the development publisher. No historical rows are written to HA Recorder retroactively, and unverified raw values are not given clinical units.
