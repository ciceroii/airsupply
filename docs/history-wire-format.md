# AirMini history wire format (development)

This patch targets AirSupply v0.9.0. The observed firmware sends one or more records in `params.data`. Each record contains its own `dataId` and `complete` flag. Periodic recordings have a `periodic` object with `startTime`, `interval` (seconds), and `values`; event recordings have an `events` array with `event` and `time`.

## Behaviour changes

- A sync without `from_iso` requests a rolling seven days. An explicitly supplied timestamp is still respected.
- Completion is tracked per requested signal, rather than treating the first completed signal as the entire stream. Timeout returns the captured records with unconfirmed completion marked.
- The summary counts numeric readings rather than packets; a missing or incomplete nested respiratory stream is unknown, not zero. Known event end markers are counted once per unique event type and timestamp. This is not a validated AHI calculation.
- Timestamped CSV retains original signal IDs, timestamps, intervals, raw values and event markers. Gaps are not interpolated. JSON remains the lossless record.
- Nested pressure and leak values have unverified physical units; raw summaries are displayed without units and are not published to existing HA sensors with physical-unit labels. The old legacy flat-input parsing remains available.
- EDF export for the timestamped format is deliberately rejected until its sample intervals, gaps, channel units and event timing can be implemented correctly. CSV and JSON remain available.

## Testing

Run the upstream Python suite inside a development environment with the requirements installed and Rust library built:

```sh
PYTHONPATH=airsupply/src:airsupply/tests python -m unittest discover -s airsupply/tests
```

The regression fixtures in `test_logged_wire_format.py` are synthetic; no real patient records, serial numbers, authentication secrets or Bluetooth addresses belong in the repository. The original uploaded data can be replayed privately to compare sample counts and timestamps, but must not be committed.

## Still to do before a release

1. Verify pressure/leak units and event semantics against documented firmware or a trusted device report. Validate sessions, nightly boundary, and usage denominator before deriving AHI.
2. Implement correct discontinuous EDF+ output for the timestamped format, or leave it unavailable until verified.
3. Investigate the separate firmware `GetHistory` InvalidObject result without changing any therapy settings.
4. Run the full build and exercise the patched add-on with a real machine in a backed-up, isolated test installation. Confirm the pairing store, distinct add-on identity and normal MQTT discovery before switching production over.
