"""Read-only nightly grouping and private local history persistence.

Night labels use the local morning date (noon to noon). Usage is estimated
from matched mask-on/off records, not a validated machine usage report. Raw
pressure/leak scales remain unverified; no AHI is calculated.
"""
from bisect import bisect_right
from contextlib import closing
import datetime as dt
import json
import logging
import math
import os
import sqlite3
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
PAGE_SIZE = 366
DETAIL_PAGE_SIZE = 10000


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
    starts = [start for start, _ in sessions]
    def during_session(when):
        i = bisect_right(starts, when) - 1
        return i >= 0 and when <= sessions[i][1]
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


class DetailArchive:
    """Durable deduplicated timestamps and raw values, separate from pairing data."""

    def __init__(self, path):
        self.path = path
        # A private file at creation, before SQLite opens it; journaling is transactional.
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS samples (
                machine TEXT NOT NULL, signal TEXT NOT NULL, timestamp TEXT NOT NULL,
                value REAL NOT NULL, PRIMARY KEY(machine, signal, timestamp)
            ) WITHOUT ROWID""")
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                machine TEXT NOT NULL, signal TEXT NOT NULL, timestamp TEXT NOT NULL,
                kind TEXT NOT NULL, PRIMARY KEY(machine, signal, timestamp, kind)
            ) WITHOUT ROWID""")

    def insert(self, address, logged):
        chunks = logged.get("chunks") or []
        if not set(therapy.NIGHTLY_SIGNALS) <= therapy.completed_signals(chunks):
            return False
        with closing(sqlite3.connect(self.path)) as db, db:
            for signal in (LEAK, PRESSURE):
                db.executemany("INSERT OR IGNORE INTO samples VALUES (?,?,?,?)",
                    ((address, signal, when.isoformat(timespec="microseconds"), value)
                     for when, value in _samples(chunks, signal)))
            for signal in (STATUS, RESP, "SystemActivityEvents-FrequentActivityEvent"):
                db.executemany("INSERT OR IGNORE INTO events VALUES (?,?,?,?)",
                    ((address, signal, when.isoformat(timespec="microseconds"), kind)
                     for when, kind in _events(chunks, signal)))
        return True

    def coverage(self, address):
        result = {}
        with closing(sqlite3.connect(self.path)) as db:
            for table in ("samples", "events"):
                for signal, count, earliest, latest in db.execute(
                    f"SELECT signal, COUNT(*), MIN(timestamp), MAX(timestamp) FROM {table} WHERE machine=? GROUP BY signal",
                    (address,)):
                    result[signal] = {"count": count, "first": earliest, "last": latest}
        return result

    def page(self, address, signal, start, end, limit, offset):
        if signal not in therapy.NIGHTLY_SIGNALS:
            raise ValueError("Unknown archived signal")
        if not 1 <= limit <= DETAIL_PAGE_SIZE or offset < 0:
            raise ValueError("Invalid detail page size or offset")
        table, field = ("samples", "value") if signal in (LEAK, PRESSURE) else ("events", "kind")
        with closing(sqlite3.connect(self.path)) as db:
            query = f"SELECT timestamp, {field} FROM {table} WHERE machine=? AND signal=?"
            args = [address, signal]
            for comparator, value in ((">=", start), ("<", end)):
                if value:
                    parsed = stamp(value)
                    if parsed is None:
                        raise ValueError("Invalid detail timestamp")
                    query += f" AND timestamp {comparator} ?"
                    args.append(parsed.isoformat(timespec="microseconds"))
            rows = db.execute(query + f" ORDER BY timestamp, {field} LIMIT ? OFFSET ?", (*args, limit+1, offset)).fetchall()
        return {"signal": signal, "records": [{"timestamp": t, field: v} for t, v in rows[:limit]],
                "next_offset": offset+limit if len(rows) > limit else None}

    def forget(self, address):
        with closing(sqlite3.connect(self.path)) as db, db:
            for table in ("samples", "events"):
                db.execute(f"DELETE FROM {table} WHERE machine=?", (address,))


class Archive:
    """Latest complete raw capture and uncapped nightly rows per machine.

    Separate from the pairing store. Atomic writes with mode 0600; never logs
    measurements or keys, and incomplete downloads cannot replace good data.
    """
    def __init__(self, path=None):
        self.path = path or os.environ.get("AIRSUPPLY_HISTORY_STATE") or ARCHIVE_PATH
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict) or not isinstance(data.get("machines"), dict):
                raise ValueError("Invalid private archive")
            self.machines = data["machines"]
            if any(not isinstance(record, dict) for record in self.machines.values()):
                raise ValueError("Invalid private archive record")
        except FileNotFoundError:
            self.machines = {}
        except (OSError, ValueError):
            LOG.warning("Could not read the private nightly history archive")
            self.machines = {}
            self.read_failed = True
        # Do not silently replace an unreadable archive; retry after operator repair.
        self.read_failed = getattr(self, "read_failed", False)
        self.details = None
        try:
            self.details = DetailArchive(os.path.splitext(self.path)[0] + ".sqlite3")
            # Idempotently migrate the latest v1 capture before any newer raw
            # download can replace it. Existing JSON summaries remain untouched.
            for address, record in self.machines.items():
                if record.get("latest"):
                    self.details.insert(address, record["latest"])
        except (OSError, sqlite3.Error, ValueError):
            self.details = None
            LOG.warning("Could not open or migrate private detailed history database")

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
        latest = self.machines.get(address, {}).get("latest")
        return {**latest, "nightly": self.rows(address)} if latest else None

    def coverage(self, address):
        return self.details.coverage(address) if self.details is not None else None

    def metrics(self, address):
        """Only publish durable archive summaries, never an unsaved live capture."""
        rows = self.rows(address)
        if not rows:
            return {}
        last = rows[-1]
        latest = self.machines.get(address, {}).get("latest") or {}
        return {"nightly_date": last["night_date"],
                "nightly_provisional": "provisional" if last.get("provisional") else "closed",
                "nightly_usage_hours": round(last["usage_seconds"] / 3600, 3) if last.get("usage_seconds") is not None else None,
                "nightly_recorded_events": last.get("recorded_event_count"),
                "nightly_session_count": last.get("session_count"),
                "archive_night_count": len(rows),
                "archive_last_sync": latest.get("at_iso")}

    def last_use(self, address):
        return self.machines.get(address, {}).get("last_use")

    def update(self, address, logged, tz, last_use=None):
        # Only retain all-five-signal, complete captures. Never replace a newer
        # successful capture or a complete night with an incomplete one.
        if self.read_failed or self.details is None or not set(therapy.NIGHTLY_SIGNALS) <= therapy.completed_signals(logged.get("chunks") or []):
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
            if existing and not existing.get("provisional"):
                continue
            rows[key] = row
        rows = dict(sorted(rows.items()))
        # Persist all raw timestamped records before replacing latest JSON.
        try:
            if not self.details.insert(address, logged):
                return False
        except (OSError, sqlite3.Error, ValueError):
            LOG.warning("Could not persist detailed history; retaining previous raw capture")
            return False
        snapshot = {k: v for k, v in logged.items() if k != "nightly"}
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
        if self.details is not None:
            try:
                self.details.forget(address)
            except (OSError, sqlite3.Error):
                LOG.warning("Could not remove machine from private detail database")
        if address in self.machines:
            self.machines.pop(address)
            try:
                self._save()
            except OSError:
                LOG.warning("Could not remove machine from the private nightly history archive")
