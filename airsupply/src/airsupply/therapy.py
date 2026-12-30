"""AirMini logged-data, history, and live-stream signal helpers.

Pure data: protocol signal names, defensive summarizers for `LoggedData`
notification chunks, and sample extractors for `StreamData` notifications.
"""

import datetime
import math
import time

# Earliest timestamp accepted by AirMini firmware for full history.
TIME_EPOCH = "2008-01-01T00:00:00.000Z"

# Firmware cap per GetLoggedData RPC call (exceeding it returns -11002).
MAX_SIGNALS_PER_REQUEST = 6

# Default nightly summary signals (5 <= MAX_SIGNALS_PER_REQUEST, fits in one batch).
NIGHTLY_SIGNALS = (
    "TherapyOneMinutePeriodic-Leak",
    "TherapyOneMinutePeriodic-InspiratoryPressure",
    "UsageEvents-TherapyStatusEvent",
    "TherapyEvents-RespiratoryEvent",
    "SystemActivityEvents-FrequentActivityEvent",
)

# Default live-stream signals for StartStream.
STREAM_SIGNALS = (
    "InspiratoryPressure-50hz",
    "MaskPressure-100hz",
    "Leak-TwoSecond",
    "RemainingRampTime",
)

DEFAULT_SAMPLE_INTERVAL_MS = 40
DEFAULT_REPORT_INTERVAL_MS = 200

RESPIRATORY_EVENTS = (
    "Hypopnea",
    "ObstructiveApnea",
    "CentralApnea",
    "Apnea",
    "Rera",
)


def batches(signals, size=MAX_SIGNALS_PER_REQUEST):
    """Split a sequence of signal IDs into device-sized batches."""
    seq = list(signals)
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def is_stream_end(payload):
    """True if a LoggedData notification explicitly signals end-of-stream."""
    if not isinstance(payload, dict):
        return False
    params = payload.get("params") if isinstance(payload.get("params"), dict) else payload
    for key in ("eof", "complete", "isLast", "done", "endOfData"):
        if params.get(key) is True:
            return True
    return False


def _numbers(values):
    out = []
    if isinstance(values, (int, float)) and not isinstance(values, bool):
        out.append(float(values))
    elif isinstance(values, list):
        for item in values:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                out.append(float(item))
            elif isinstance(item, dict):
                for k in ("value", "val", "v", "reading"):
                    v = item.get(k)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        out.append(float(v))
                        break
    return out


def recent_history_start(now=None, days=7):
    """Bound routine syncs, while still accepting an explicit full-history date."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return (now.astimezone(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def logged_records(chunks):
    """Yield (record, nested) for legacy and observed AirMini wire shapes."""
    for chunk in chunks or ():
        if not isinstance(chunk, dict):
            continue
        params = chunk.get("params") if isinstance(chunk.get("params"), dict) else chunk
        data = params.get("data")
        if not (params.get("dataId") or params.get("signal")) and isinstance(data, list):
            for record in data:
                if isinstance(record, dict) and (record.get("dataId") or record.get("signal")):
                    yield record, True
        else:
            yield params, False


def has_nested_logged_data(chunks):
    return any(nested for _, nested in logged_records(chunks))


def completed_signals(chunks):
    return {str(record.get("dataId") or record.get("signal"))
            for record, _ in logged_records(chunks)
            if record.get("complete") is True and (record.get("dataId") or record.get("signal"))}


def periodic_values(record):
    """Return the raw periodic payload, retaining its original interval and times."""
    periodic = record.get("periodic")
    return periodic if isinstance(periodic, dict) else None


def record_items(record):
    periodic = periodic_values(record)
    if periodic is not None:
        return periodic.get("values")
    for key in ("samples", "data", "events", "values", "records"):
        if key in record:
            return record[key]
    return record.get("value")


def parse_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.tzinfo is not None else None
    except ValueError:
        return None


def finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def summarize_logged_data(chunks, requested_signals=None):
    """Report received data without inventing units, completeness, or AHI.

    The observed firmware nests a signal ID, periodic samples and timestamped
    events inside params.data. Each signal has its own completion marker. Flat
    legacy records retain their existing summary keys for compatibility; nested
    measurements remain explicitly raw until firmware units are verified.
    """
    chunks = chunks or ()
    event_counts = {}
    seen_events = set()
    samples = {}
    complete_ids = completed_signals(chunks)
    seen_ids = set()
    nested_signals = set()
    event_records = 0
    status_records = 0
    has_25hz = False
    for record, nested in logged_records(chunks):
        data_id = str(record.get("dataId") or record.get("signal") or "")
        if not data_id:
            continue
        seen_ids.add(data_id)
        if nested:
            nested_signals.add(data_id)
        if "Diagnostic25HzPeriodic" in data_id:
            has_25hz = True
        items = record_items(record)
        if "RespiratoryEvent" in data_id:
            entries = items if isinstance(items, list) else ([record] if "event" in record else [])
            for ev in entries:
                kind = (ev.get("event") or ev.get("type") or ev.get("name")) if isinstance(ev, dict) else ev
                if not isinstance(kind, str) or not kind:
                    continue
                stamp = ev.get("time") if isinstance(ev, dict) else None
                if nested and stamp:
                    event_key = (data_id, kind, stamp)
                    if event_key in seen_events:
                        continue
                    seen_events.add(event_key)
                event_records += 1
                if nested:
                    # Count only known terminal events or canonical single events,
                    # not starts, unknown markers, or unverified event durations.
                    kind = kind[:-3] if kind.endswith("End") else kind
                    if kind not in RESPIRATORY_EVENTS:
                        continue
                event_counts[kind] = event_counts.get(kind, 0) + 1
            continue
        if "TherapyStatusEvent" in data_id:
            status_records += len(items) if isinstance(items, list) else 0
            continue
        nums = [v for v in _numbers(items) if finite_number(v)]
        if nums:
            samples.setdefault(data_id, []).extend(nums)

    requested = set(requested_signals or ())
    resp_ids = {sig for sig in seen_ids | requested if "RespiratoryEvent" in sig}
    resp_complete = bool(resp_ids) and all(
        sig in seen_ids and (sig not in nested_signals or sig in complete_ids)
        for sig in resp_ids
    )
    out = {
        "chunk_count": len(chunks),
        "sample_count": sum(map(len, samples.values())),
        "sample_counts": {sig: len(values) for sig, values in samples.items()},
        "has_25hz": has_25hz,
        "respiratory_event_records": event_records,
        "therapy_status_records": status_records,
        "respiratory_events": sum(event_counts.values()) if resp_complete else None,
        "event_counts": event_counts if resp_complete else {},
        "completed_signals": sorted(complete_ids),
        "missing_completion_signals": sorted(requested - complete_ids),
        "complete": (requested <= complete_ids) if requested else None,
    }
    # Do not silently mix unverified physical units with existing HA entities.
    for label, matches in (
        ("leak", [sig for sig in samples if "Leak" in sig]),
        ("pressure", [sig for sig in samples if "Pressure" in sig and "BlowerPressure" not in sig]
                     or [sig for sig in samples if "BlowerPressure" in sig]),
    ):
        if not matches:
            continue
        vals = [value for sig in matches for value in samples[sig]]
        if any(sig in nested_signals for sig in matches):
            out[label + "_raw_average"] = round(sum(vals) / len(vals), 6)
            out[label + "_raw_max"] = round(max(vals), 6)
        else:
            out[label + "_average"] = round(sum(vals) / len(vals), 2)
            out[label + "_max"] = round(max(vals), 2)
    return out


def extract_stream_sample(payload):
    """Extract normalized live metrics from a StreamData notification."""
    params = payload.get("params") if isinstance(payload, dict) and isinstance(payload.get("params"), dict) else (payload if isinstance(payload, dict) else {})
    sample = {"at": time.time(), "raw": payload}

    def _apply(signal_name, raw_val):
        nums = _numbers(raw_val)
        if not nums:
            return
        latest = round(nums[-1], 2)
        if "InspiratoryPressure" in signal_name:
            sample["live_pressure"] = latest
        elif "MaskPressure" in signal_name:
            sample["live_mask_pressure"] = latest
        elif "Leak" in signal_name:
            sample["live_leak"] = latest
        elif "RemainingRampTime" in signal_name:
            sample["remaining_ramp_time"] = latest

    # Shape 1: {"dataId": "...", "values": [...]}
    if isinstance(params.get("dataId"), str):
        val = params.get("values") if "values" in params else params.get("value")
        _apply(params["dataId"], val)

    # Shape 2: {"data": [{"dataId": "...", "values": [...]}, ...]}
    if isinstance(params.get("data"), list):
        for entry in params["data"]:
            if isinstance(entry, dict) and isinstance(entry.get("dataId"), str):
                val = entry.get("values") if "values" in entry else entry.get("value")
                _apply(entry["dataId"], val)

    # Shape 3: direct keyed fields like {"InspiratoryPressure-50hz": 8.4, ...}
    for sig in STREAM_SIGNALS:
        if sig in params:
            _apply(sig, params[sig])

    return sample
