"""Read-only nightly grouping and private local history persistence.

Night labels use the local morning date (noon to noon). Usage is estimated
from matched mask-on/off records, not a validated machine usage report. Raw
pressure/leak scales remain unverified; no AHI is calculated.
"""
import datetime as dt
import json
import logging
import math
import os
import tempfile
from zoneinfo import ZoneInfo

from . import therapy

LOG = logging.getLogger("airsupply.nightly")
UTC = dt.timezone.utc
STATUS = "UsageEvents-TherapyStatusEvent"
RESP = "TherapyEvents-RespiratoryEvent"
LEAK = "TherapyOneMinutePeriodic-Leak"
PRESSURE = "TherapyOneMinutePeriodic-InspiratoryPressure"
ARCHIVE_PATH = "/data/airsupply-history.json"
MAX_NIGHTS = 366


def zone(name=None):
    return ZoneInfo(name or os.environ.get("AIRSUPPLY_HISTORY_TIMEZONE") or "UTC")


def morning_date(stamp, tz):
    local = stamp.astimezone(tz)
    return local.date() + dt.timedelta(days=int(local.hour >= 12))


def bounds(day, tz):
    return tuple(dt.datetime.combine(d, dt.time(12), tz).astimezone(UTC)
                 for d in (day - dt.timedelta(days=1), day))


def stamp(value):
    parsed = therapy.parse_timestamp(value)
    return parsed.astimezone(UTC) if parsed else None


def _events(chunks, signal):
    result = set()
    for record, _ in therapy.logged_records(chunks):
        if record.get("dataId") != signal:
            continue
        entries = record.get("events")
        if isinstance(entries, list):
            for item in entries:
                if not isinstance(item, dict):
                    continue
                when, kind = stamp(item.get("time")), item.get("event") or item.get("type")
                if when is not None and isinstance(kind, str):
                    result.add((when, kind))
    return sorted(result)


def _samples(chunks, signal):
    by_time = {}
    for record, _ in therapy.logged_records(chunks):
        if record.get("dataId") != signal:
            continue
        p = therapy.periodic_values(record) or {}
        start, interval, values = stamp(p.get("startTime")), p.get("interval"), p.get("values")
        if start is None or not therapy.finite_number(interval) or interval <= 0 or not isinstance(values, list):
            continue
        for i, value in enumerate(values):
            if therapy.finite_number(value):
                by_time[start + dt.timedelta(seconds=i * interval)] = value
    return sorted(by_time.items())


def summarize(logged, tz):
    """Group timestamped events and samples; never impute missing time/events."""
    chunks = logged.get("chunks") or []
    since, until = stamp(logged.get("from_iso")), stamp(logged.get("at_iso"))
    if since is None or until is None or until <= since:
        return []
    complete = therapy.completed_signals(chunks)
    if STATUS not in complete:
        return []  # incomplete status stream cannot establish nightly usage
    rows, sessions, uncertain = {}, [], set()
    def row(day):
        return rows.setdefault(day, {"night_date": day.isoformat(), "paired_mask_on_seconds": 0.0,
                                     "session_count": 0, "events": {}, "leak": [], "pressure": []})
    def affected(start, end):
        day = morning_date(start, tz)
        # Clip to the requested window; a malformed old marker cannot expand history.
        while bounds(day, tz)[0] < end:
            if bounds(day, tz)[1] > since:
                uncertain.add(day)
                row(day)
            day += dt.timedelta(days=1)
    on = None
    for when, kind in _events(chunks, STATUS):
        if not since <= when <= until:
            continue
        if kind == "MaskOn":
            if on is not None:
                affected(on, when)
            on = when
        elif kind == "MaskOff":
            if on is None:
                day = morning_date(when, tz)
                uncertain.add(day)
                row(day)
            elif when > on:
                sessions.append((on, when))
            on = None
        elif kind == "PowerOff" and on is not None:
            affected(on, when)
            on = None
    if on is not None:
        affected(on, until)
    for start, end in sessions:
        day = morning_date(start, tz)
        while bounds(day, tz)[0] < end:
            lo, hi = bounds(day, tz)
            seconds = (min(end, hi) - max(start, lo)).total_seconds()
            if seconds > 0:
                target = row(day)
                target["paired_mask_on_seconds"] += seconds
                target["session_count"] += 1
            day += dt.timedelta(days=1)
    def during_session(when):
        return any(start <= when <= end for start, end in sessions)
    if RESP in complete:
        for when, kind in _events(chunks, RESP):
            # Count each observed terminal/canonical apnea/hypopnea marker once.
            kind = kind[:-3] if kind.endswith("End") else kind
            if kind not in therapy.RESPIRATORY_EVENTS or not during_session(when):
                continue
            day = morning_date(when, tz)
            if day in rows:
                events = rows[day]["events"]
                events[kind] = events.get(kind, 0) + 1
    for signal, name in [(LEAK, "leak"), (PRESSURE, "pressure")]:
        if signal in complete:
            for when, value in _samples(chunks, signal):
                day = morning_date(when, tz)
                if day in rows and during_session(when):
                    rows[day][name].append(value)
    out = []
    for day, r in sorted(rows.items()):
        lo, hi = bounds(day, tz)
        r["timezone"] = tz.key
        r["window_start"] = lo.isoformat()
        r["window_end"] = hi.isoformat()
        r["provisional"] = until < hi
        r["partial"] = since > lo or day in uncertain
        r["usage_seconds"] = round(r["paired_mask_on_seconds"], 3) if not r["partial"] and r["session_count"] else None
        r["paired_mask_on_seconds"] = round(r["paired_mask_on_seconds"], 3)
        # No zero count or medical index if the status or event stream is incomplete.
        r["recorded_event_count"] = sum(r["events"].values()) if RESP in complete and r["usage_seconds"] is not None else None
        r["event_counts"] = r.pop("events") if r["recorded_event_count"] is not None else None
        for name in ("leak", "pressure"):
            values = sorted(r.pop(name))
            r[name + "_raw"] = ({"samples": len(values), "mean": round(sum(values)/len(values), 6),
                                 "p95": values[math.ceil(0.95 * len(values)) - 1], "max": values[-1]}
                                if values else None)
        out.append(r)
    return out


def standby_last_use(reading):
    """Allow auto-history after a successful fresh standby read only."""
    results = (reading or {}).get("results") or {}
    settings, metrics = results.get("Settings") or {}, results.get("MachineMetrics") or {}
    if not settings.get("ok") or not metrics.get("ok"):
        return None
    if (settings.get("value") or {}).get("FGState") != "Standby":
        return None
    value = ((metrics.get("value") or {}).get("MachineMetrics") or {}).get("LastTherapyUseDateTime")
    time = stamp(value)
    return time.isoformat() if time else None


class Archive:
    """Latest complete raw capture + up to 366 nightly rows per machine.

    Separate from the pairing store. Atomic writes with mode 0600; never logs
    measurements or keys, and incomplete downloads cannot replace good data.
    """
    def __init__(self, path=None):
        self.path = path or os.environ.get("AIRSUPPLY_HISTORY_STATE") or ARCHIVE_PATH
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            self.machines = data.get("machines", {}) if isinstance(data, dict) else {}
            if not isinstance(self.machines, dict):
                self.machines = {}
        except FileNotFoundError:
            self.machines = {}
        except (OSError, ValueError):
            LOG.warning("Could not read the private nightly history archive")
            self.machines = {}

    def _save(self):
        directory = os.path.dirname(self.path) or "."
        fd, name = tempfile.mkstemp(prefix=".airsupply-history-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "machines": self.machines}, handle, separators=(",", ":"), allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def rows(self, address):
        return sorted(self.machines.get(address, {}).get("nights", {}).values(), key=lambda r: r["night_date"])

    def latest(self, address):
        return self.machines.get(address, {}).get("latest")

    def last_use(self, address):
        return self.machines.get(address, {}).get("last_use")

    def update(self, address, logged, tz, last_use=None):
        # Only retain all-five-signal, complete captures. Never replace a newer
        # successful capture or a complete night with an incomplete one.
        if not set(therapy.NIGHTLY_SIGNALS) <= therapy.completed_signals(logged.get("chunks") or []):
            return False
        record = self.machines.get(address, {})
        previous = record.get("latest") or {}
        at = stamp(logged.get("at_iso"))
        if at is None or (stamp(previous.get("at_iso")) is not None and at < stamp(previous["at_iso"])):
            return False
        rows = dict(record.get("nights", {}))
        for row in summarize(logged, tz):
            if row["usage_seconds"] is None:
                continue
            key = row["night_date"]
            existing = rows.get(key)
            if existing and not existing.get("provisional") and row.get("provisional"):
                continue
            rows[key] = row
        rows = dict(sorted(rows.items())[-MAX_NIGHTS:])
        # Keep only one recent complete raw export; no unbounded waveform archive.
        snapshot = {**logged, "nightly": list(rows.values())}
        record = {"latest": snapshot, "nights": rows, "last_use": last_use or record.get("last_use")}
        old = self.machines.get(address)
        self.machines[address] = record
        try:
            self._save()
        except (OSError, ValueError):
            if old is None:
                self.machines.pop(address, None)
            else:
                self.machines[address] = old
            LOG.warning("Could not save the private nightly history archive")
            return False
        return True

    def forget(self, address):
        if address in self.machines:
            self.machines.pop(address)
            try:
                self._save()
            except OSError:
                LOG.warning("Could not remove machine from the private nightly history archive")
