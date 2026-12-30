## 0.9.0-dev.4

- Add interactive historical dashboard with date range, aggregation and nightly drill-down, streamed full/range CSV exports, and durable archive MQTT sensors.

## 0.9.0-dev.3

- Retain nightly summaries indefinitely, migrate previous raw capture into private deduplicated SQLite history, page historical samples/events, and scale long-download deadlines.

# 0.9.0-dev.2

- Group recorded mask-on sessions and respiratory event markers by local morning date (noon-to-noon).
- Store up to 366 nightly summaries and the most recent complete capture privately in the app data volume.
- Automatically sync after a new standby-confirmed last-use timestamp, retry incomplete captures no more than hourly, and close provisional windows after noon.
- Add a compact read-only `/api/nightly?limit=14` endpoint and opt-in MQTT nightly date, mask-on hours estimate, recorded events, and window status.
- No validated AHI, pressure or leak units; no therapy-control commands.

# 0.9.0-dev.1

- Isolated manual-start development app with MQTT disabled by default.
- Decode nested AirMini logged data and preserve raw timestamps in CSV.
- Track per-signal completion and use a seven-day default history window.
- Withhold unverified physical-unit metrics and timestamped EDF exports.
