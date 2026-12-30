"""Read-only aggregation, drill-down and CSV for the private AirSupply archive."""
import csv
import datetime as dt
import io
import math
from collections import defaultdict
from contextlib import closing
import sqlite3

from . import nightly, therapy


def date_arg(value):
    """Strict ISO calendar date, not a timestamp."""
    if not value:
        return None
    day = dt.date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("Dates must be YYYY-MM-DD")
    return day


def select_rows(rows, start=None, end=None):
    lo, hi = date_arg(start), date_arg(end)
    if lo and hi and lo > hi:
        raise ValueError("Start date must not be after end date")
    return [r for r in rows if (not lo or r["night_date"] >= lo.isoformat())
            and (not hi or r["night_date"] <= hi.isoformat())]


def bucket(day, group):
    if group == "week":
        day -= dt.timedelta(days=day.weekday())
    elif group == "month":
        day = day.replace(day=1)
    elif group == "year":
        day = day.replace(month=1, day=1)
    return day.isoformat()


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def summarize(rows):
    usage = [r["usage_seconds"] for r in rows if number(r.get("usage_seconds")) is not None]
    events = [r["recorded_event_count"] for r in rows if number(r.get("recorded_event_count")) is not None]
    result = {"recorded_nights": len(rows), "usage_nights": len(usage), "event_nights": len(events),
              "total_hours": sum(usage)/3600 if usage else None,
              "mean_hours": sum(usage)/3600/len(usage) if usage else None,
              "recorded_events": sum(events) if events else None,
              "mean_events": sum(events)/len(events) if events else None,
              "provisional_nights": sum(bool(r.get("provisional")) for r in rows)}
    for key in ("pressure", "leak"):
        vals = [r[key+"_raw"] for r in rows if isinstance(r.get(key+"_raw"), dict)]
        vals = [v for v in vals if number(v.get("mean")) is not None and number(v.get("samples")) and v["samples"] > 0]
        count = sum(v["samples"] for v in vals)
        result[key+"_sample_count"] = count
        result[key+"_nights"] = len(vals)
        result[key+"_raw_mean"] = sum(v["mean"]*v["samples"] for v in vals)/count if count else None
    return result


def overview(rows, start=None, end=None, group="night"):
    if group not in ("night", "week", "month", "year"):
        raise ValueError("Group must be night, week, month or year")
    selected = select_rows(rows, start, end)
    bins = defaultdict(list)
    for r in selected:
        bins[bucket(dt.date.fromisoformat(r["night_date"]), group)].append(r)
    lo = date_arg(start) or (dt.date.fromisoformat(selected[0]["night_date"]) if selected else None)
    hi = date_arg(end) or (dt.date.fromisoformat(selected[-1]["night_date"]) if selected else None)
    return {"first_night": rows[0]["night_date"] if rows else None,
            "last_night": rows[-1]["night_date"] if rows else None,
            "archive_count": len(rows), "group": group, "start": lo.isoformat() if lo else None,
            "end": hi.isoformat() if hi else None,
            "calendar_nights": (hi-lo).days+1 if lo and hi else 0,
            "summary": summarize(selected),
            "periods": [{"period": key, **summarize(items)} for key, items in sorted(bins.items())]}


def night_detail(archive, address, day):
    date_arg(day)
    r = next((r for r in archive.rows(address) if r["night_date"] == day), None)
    if r is None:
        return None
    detail = {}
    truncated = False
    if archive.details is not None:
        for signal in therapy.NIGHTLY_SIGNALS:
            page = archive.details.page(address, signal, r["window_start"], r["window_end"],
                                        nightly.DETAIL_PAGE_SIZE, 0)
            detail[signal] = page["records"]
            # The fine-grained endpoint can page unusually event-dense nights.
            truncated |= page["next_offset"] is not None
    return {"night": r, "detail": detail, "detail_truncated": truncated,
            "detail_available": archive.details is not None}


NIGHT_COLUMNS = ("night_date", "timezone", "window_start", "window_end", "usage_seconds", "session_count",
                 "recorded_event_count", "provisional", "partial", "pressure_samples", "pressure_raw_mean",
                 "pressure_raw_p95", "pressure_raw_max", "leak_samples", "leak_raw_mean", "leak_raw_p95",
                 "leak_raw_max")


def csv_line(values):
    buf = io.StringIO(newline="")
    # A device-sourced text field must never become a spreadsheet formula.
    csv.writer(buf).writerow([("'" + v) if isinstance(v, str) and v.startswith(("=", "+", "-", "@", "\t", "\r")) else v
                              for v in values])
    return buf.getvalue()


def nightly_csv(rows):
    yield csv_line(NIGHT_COLUMNS)
    for r in rows:
        vals = [r.get(k) for k in NIGHT_COLUMNS[:9]]
        for name in ("pressure", "leak"):
            raw = r.get(name+"_raw") or {}
            vals.extend(raw.get(k) for k in ("samples", "mean", "p95", "max"))
        yield csv_line(vals)


def detail_csv(details, address, start=None, end=None):
    """Keyset pages, no long SQLite read lock during network writes."""
    yield csv_line(("timestamp_utc", "signal", "raw_value", "event"))
    for signal in therapy.NIGHTLY_SIGNALS:
        table, field = ("samples", "value") if signal in (nightly.LEAK, nightly.PRESSURE) else ("events", "kind")
        query = f"SELECT timestamp, {field} FROM {table} WHERE machine=? AND signal=?"
        args = [address, signal]
        for comparator, date in ((">=", start), ("<", end)):
            if date:
                query += f" AND timestamp {comparator} ?"
                args.append(date.isoformat(timespec="microseconds"))
        cursor = None
        while True:
            # Sort by timestamp, then kind for multiple events at one timestamp.
            q, a = query, list(args)
            if cursor:
                q += f" AND (timestamp > ? OR (timestamp = ? AND {field} > ?))"
                a += [cursor[0], cursor[0], cursor[1]]
            with closing(sqlite3.connect(details.path)) as db:
                batch = db.execute(q+f" ORDER BY timestamp, {field} LIMIT 2000", a).fetchall()
            if not batch:
                break
            for stamp, value in batch:
                yield csv_line((stamp, signal, value if table == "samples" else None, value if table == "events" else None))
            cursor = batch[-1]


# Static UI, served inside existing HA ingress; no external dependencies or data.
HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AirSupply · History</title><link rel="stylesheet" href="assets/archive.css"><script defer src="assets/archive.js"></script></head>
<body><main>
<header><div><a class="back" href="./?tab=History">‹ AirSupply</a><h1>Therapy history</h1><p id="archive-meta" class="muted" role="status">Loading archive…</p></div>
<div class="actions"><a id="export-nights" class="button" href="api/archive/export?format=nightly" download>Full nightly CSV</a><a id="export-raw" class="button" href="api/archive/export?format=detail" download>Full raw CSV</a></div></header>
<section class="panel filters" aria-label="History filters">
<div class="presets" role="group" aria-label="Date range"><button data-days="7">7 days</button><button data-days="30">30 days</button><button data-days="90">90 days</button><button data-days="365">1 year</button><button data-days="all">All history</button></div>
<form id="range-form"><label>From <input id="from" type="date" required></label><label>Through <input id="through" type="date" required></label><label>Group by <select id="group"><option value="night">Night</option><option value="week">Week</option><option value="month">Month</option><option value="year">Year</option></select></label><button class="primary" type="submit">Apply</button><a class="button" id="export-range" href="api/archive/export?format=nightly" download>Range CSV</a></form>
<p class="status muted" id="range-status" aria-live="polite"></p></section>
<div id="error" role="alert" hidden></div>
<section class="kpis" aria-label="Selected range totals">
<article class="panel"><div class="label">Recorded nights</div><strong id="nights">—</strong><small id="night-coverage"></small></article>
<article class="panel"><div class="label">Average mask-on time</div><strong id="mean-hours">—</strong><small id="usage-coverage"></small></article>
<article class="panel"><div class="label">Total mask-on time</div><strong id="total-hours">—</strong><small>Estimated from paired records</small></article>
<article class="panel"><div class="label">Recorded respiratory events</div><strong id="events">—</strong><small id="event-coverage">Not AHI</small></article>
</section>
<section class="panel"><div class="section-head"><div><h2>Trends</h2><p class="muted" id="chart-caption"></p></div><label class="metric">Measure <select id="metric"><option value="mean_hours">Mask-on hours</option><option value="mean_events">Recorded events</option><option value="pressure_raw_mean">Pressure (raw)</option><option value="leak_raw_mean">Leak (raw)</option></select></label></div>
<canvas id="trend" aria-label="Trend chart. Values also appear in the table below." role="img"></canvas><p id="trend-selection" aria-live="polite" class="muted"></p></section>
<section class="panel"><div class="section-head"><h2>Period statistics</h2><div class="pager"><button id="prev-page">Previous</button><span id="page-label"></span><button id="next-page">Next</button></div></div>
<div class="scroll"><table><thead><tr><th>Period</th><th>Nights</th><th>Avg usage</th><th>Total usage</th><th>Recorded events</th><th>Pressure raw mean</th><th>Leak raw mean</th></tr></thead><tbody id="periods"></tbody></table></div></section>
<section class="panel" id="night-panel"><div class="section-head"><div><h2>Explore a night</h2><p class="muted">Local morning date · noon to noon</p></div><form id="night-form"><label>Night <input type="date" id="night-date" required></label><button class="primary" type="submit">View</button></form></div>
<p id="night-status" role="status" class="muted">Choose a date or select a night above.</p>
<div id="night-content" hidden><div class="night-summary" id="night-summary"></div>
<h3>Pressure · raw values</h3><canvas id="pressure-chart" role="img" aria-label="Archived pressure samples for this night"></canvas><p class="muted" id="pressure-status"></p>
<h3>Leak · raw values</h3><canvas id="leak-chart" role="img" aria-label="Archived leak samples for this night"></canvas><p class="muted" id="leak-status"></p>
<h3>Recorded respiratory and mask-status markers</h3><div id="night-events" class="scroll markers"><table><thead><tr><th>Local time</th><th>Signal</th><th>Marker</th></tr></thead><tbody id="event-rows"></tbody></table></div><p class="muted" id="event-status"></p></div></section>
<footer>Missing records are not zero usage. Mask-on duration and recorded respiratory events are experimental, not clinically validated usage or AHI. Pressure and leak scales are unverified. The charts are not treatment recommendations.</footer>
</main></body></html>"""
