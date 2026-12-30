"""Synthetic nightly/session, persistence and automatic sync regressions."""
import datetime as dt
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from airsupply import entities, nightly, therapy, views

TZ = nightly.zone("Pacific/Auckland")
SIGNALS = therapy.NIGHTLY_SIGNALS
STATUS, RESP, LEAK, PRESSURE = nightly.STATUS, nightly.RESP, nightly.LEAK, nightly.PRESSURE


def ev(kind, when):
    return {"event": kind, "time": when}


def events(signal, values, complete=True):
    return {"dataId": signal, "complete": complete, "events": values}


def samples(signal, start, values):
    return {"dataId": signal, "complete": True, "periodic": {"startTime": start, "interval": 60, "values": values}}


def capture(status=None, respiratory=None, since="2026-01-01T00:00:00+13:00", at="2026-01-03T08:00:00+13:00", complete=True):
    status = status if status is not None else [ev("MaskOn", "2026-01-02T22:00:00+13:00"), ev("MaskOff", "2026-01-03T06:00:00+13:00")]
    respiratory = respiratory if respiratory is not None else [ev("HypopneaEnd", "2026-01-03T00:30:00+13:00")]
    records = [events(STATUS, status, complete), events(RESP, respiratory),
               samples(LEAK, "2026-01-02T22:00:00+13:00", [0.12, 0.42, 0.02]),
               samples(PRESSURE, "2026-01-02T22:00:00+13:00", [8, 9, 10]),
               events("SystemActivityEvents-FrequentActivityEvent", [])]
    chunks = [{"params": {"data": records}}]
    return {"from_iso": since, "at_iso": at, "chunks": chunks, "signals": list(SIGNALS),
            "summary": therapy.summarize_logged_data(chunks, SIGNALS)}


class NightlyTests(unittest.TestCase):
    def test_night_uses_mask_pair_and_terminal_event_not_sample_count(self):
        r, = nightly.summarize(capture(), TZ)
        self.assertEqual("2026-01-03", r["night_date"])
        self.assertEqual(8 * 3600, r["usage_seconds"])
        self.assertEqual(1, r["session_count"])
        self.assertEqual(1, r["recorded_event_count"])
        self.assertEqual({"Hypopnea": 1}, r["event_counts"])
        self.assertTrue(r["provisional"])
        self.assertFalse(r["partial"])
        self.assertEqual(3, r["pressure_raw"]["samples"])
        self.assertEqual(10, r["pressure_raw"]["p95"])
        self.assertNotIn("ahi", r)

    def test_duplicate_and_outside_session_event_markers(self):
        resp = [ev("HypopneaStart", "2026-01-03T00:30:00+13:00"),
                ev("HypopneaEnd", "2026-01-03T00:31:00+13:00"),
                ev("HypopneaEnd", "2026-01-02T11:31:00Z"),  # same UTC timestamp
                ev("CentralApneaEnd", "2026-01-03T07:00:00+13:00")]
        r, = nightly.summarize(capture(respiratory=resp), TZ)
        self.assertEqual(1, r["recorded_event_count"])

    def test_dst_uses_elapsed_utc_time(self):
        c = capture(status=[ev("MaskOn", "2026-04-04T22:00:00+13:00"), ev("MaskOff", "2026-04-05T06:00:00+12:00")],
                    respiratory=[], since="2026-04-04T00:00:00+13:00", at="2026-04-05T13:00:00+12:00")
        r, = nightly.summarize(c, TZ)
        self.assertEqual(9 * 3600, r["usage_seconds"])
        self.assertEqual(25 * 3600, (nightly.stamp(r["window_end"])-nightly.stamp(r["window_start"])).total_seconds())
        self.assertFalse(r["provisional"])

    def test_multiple_sessions_and_cross_noon(self):
        c = capture(status=[ev("MaskOn", "2026-01-02T11:30:00+13:00"), ev("MaskOff", "2026-01-02T12:30:00+13:00"),
                            ev("MaskOn", "2026-01-02T22:00:00+13:00"), ev("MaskOff", "2026-01-03T06:00:00+13:00")])
        first, second = nightly.summarize(c, TZ)
        self.assertEqual(1800, first["usage_seconds"])
        self.assertEqual(8.5 * 3600, second["usage_seconds"])
        self.assertEqual(2, second["session_count"])

    def test_clipped_window_and_unpaired_status_not_reported_as_total(self):
        r, = nightly.summarize(capture(since="2026-01-02T20:00:00+13:00"), TZ)
        self.assertIsNone(r["usage_seconds"])
        self.assertIsNone(r["recorded_event_count"])
        self.assertTrue(r["partial"])
        r, = nightly.summarize(capture(status=[ev("MaskOn", "2026-01-02T22:00:00+13:00")]), TZ)
        self.assertIsNone(r["usage_seconds"])
        self.assertIsNone(r["recorded_event_count"])
        self.assertEqual([], nightly.summarize(capture(complete=False), TZ))

    def test_missing_respiratory_completion_not_zero(self):
        c = capture(respiratory=[])
        c["chunks"][0]["params"]["data"][1]["complete"] = False
        r, = nightly.summarize(c, TZ)
        self.assertEqual(8 * 3600, r["usage_seconds"])
        self.assertIsNone(r["recorded_event_count"])
        r, = nightly.summarize(capture(respiratory=[]), TZ)
        self.assertEqual(0, r["recorded_event_count"])

    def test_archive_retains_good_rows_and_watermark_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.json")
            a = nightly.Archive(path)
            self.assertTrue(a.update("synthetic-machine", capture(), TZ, "2026-01-02T17:00:00+00:00"))
            self.assertEqual(0o600, os.stat(path).st_mode & 0o777)
            a = nightly.Archive(path)
            self.assertEqual("2026-01-02T17:00:00+00:00", a.last_use("synthetic-machine"))
            self.assertEqual(8 * 3600, a.rows("synthetic-machine")[0]["usage_seconds"])
            self.assertFalse(a.update("synthetic-machine", capture(complete=False), TZ, "new"))
            self.assertTrue(a.update("synthetic-machine", capture(since="2026-01-02T20:00:00+13:00", at="2026-01-03T09:00:00+13:00"), TZ))
            self.assertEqual(8 * 3600, a.rows("synthetic-machine")[0]["usage_seconds"])
            self.assertEqual(1, len(a.rows("synthetic-machine")))
            self.assertIsNotNone(a.latest("synthetic-machine"))
            a.forget("synthetic-machine")
            self.assertIsNone(nightly.Archive(path).latest("synthetic-machine"))

    def test_v1_migration_and_idempotent_detail_storage(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.json")
            old = capture()
            day = nightly.summarize(old, TZ)[0]
            with open(path, "w") as handle:
                json.dump({"version": 1, "machines": {"synthetic": {"latest": old,
                    "nights": {day["night_date"]: day}, "last_use": "retained"}}}, handle)
            a = nightly.Archive(path)
            self.assertEqual("retained", a.last_use("synthetic"))
            self.assertEqual(3, a.coverage("synthetic")[LEAK]["count"])
            self.assertEqual(3, nightly.Archive(path).coverage("synthetic")[LEAK]["count"])
            self.assertEqual(0o600, os.stat(a.details.path).st_mode & 0o777)
            self.assertTrue(a.update("synthetic", old, TZ))
            self.assertEqual(3, a.coverage("synthetic")[PRESSURE]["count"])
            self.assertFalse(a.update("synthetic", capture(complete=False), TZ))
            self.assertEqual(3, a.coverage("synthetic")[PRESSURE]["count"])
            first = a.details.page("synthetic", PRESSURE, None, None, 2, 0)
            self.assertEqual(2, len(first["records"]))
            self.assertEqual(2, first["next_offset"])
            nxt = a.details.page("synthetic", PRESSURE, None, None, 2, first["next_offset"])
            self.assertEqual(10, nxt["records"][0]["value"])
            self.assertIsNone(nxt["next_offset"])
            filtered = a.details.page("synthetic", PRESSURE, "2026-01-02T22:01:00+13:00",
                                      "2026-01-02T22:02:00+13:00", 10, 0)
            self.assertEqual([9], [r["value"] for r in filtered["records"]])
            self.assertEqual({}, a.coverage("different-machine"))
            a.forget("synthetic")
            self.assertEqual({}, a.coverage("synthetic"))

    def test_over_year_and_old_detail_remains_after_rolling_capture(self):
        start = dt.datetime(2024, 1, 1, 22, tzinfo=TZ)
        status = []
        for i in range(400):
            on = start + dt.timedelta(days=i)
            status.extend([ev("MaskOn", on.isoformat()), ev("MaskOff", (on+dt.timedelta(hours=6)).isoformat())])
        old = capture(status=status, respiratory=[], since="2023-12-31T00:00:00+13:00", at="2025-02-08T13:00:00+13:00")
        old["chunks"][0]["params"]["data"][2] = samples(LEAK, start.isoformat(), [1, 2, 3])
        with tempfile.TemporaryDirectory() as tmp:
            a = nightly.Archive(os.path.join(tmp,"history.json"))
            self.assertTrue(a.update("synthetic", old, TZ))
            self.assertEqual(400, len(a.rows("synthetic")))
            self.assertTrue(a.update("synthetic", capture(), TZ))
            a = nightly.Archive(a.path)
            self.assertEqual(401, len(a.rows("synthetic")))
            self.assertEqual(6, a.coverage("synthetic")[LEAK]["count"])
            self.assertEqual("2024-01-02", a.rows("synthetic")[0]["night_date"])

    def test_invalid_archive_not_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.json")
            with open(path, "w") as handle:
                handle.write("invalid history")
            a = nightly.Archive(path)
            self.assertFalse(a.update("synthetic", capture(), TZ))
            with open(path) as handle:
                self.assertEqual("invalid history", handle.read())

    def test_only_fresh_standby_read_with_last_use_can_trigger_sync(self):
        reading = {"results": {"Settings": {"ok": True, "value": {"FGState": "Standby"}}, "MachineMetrics": {"ok": True, "value": {"MachineMetrics": {"LastTherapyUseDateTime": "2026-01-03T06:00:00+13:00"}}}}}
        self.assertEqual("2026-01-02T17:00:00+00:00", nightly.standby_last_use(reading))
        reading["results"]["Settings"]["value"]["FGState"] = "Therapy"
        self.assertIsNone(nightly.standby_last_use(reading))
        self.assertIsNone(nightly.standby_last_use({}))

    def test_view_and_mqtt_have_separate_mask_on_and_event_count_sensors(self):
        c = capture(); c["nightly"] = nightly.summarize(c, TZ)
        html = views._render_history_panel(None, c)
        self.assertIn("Nightly recorded history", html)
        self.assertIn("8 h 00 min", html)
        self.assertIn("not AHI", html)
        doc = entities.state({}, None, logged_summary={"nightly_date": "2026-01-03", "nightly_usage_hours": 8, "nightly_recorded_events": 1})
        self.assertEqual(8, doc["nightly_usage_hours"])
        self.assertEqual(1, doc["nightly_recorded_events"])
        self.assertNotIn("ahi", doc)

    def test_long_history_timeout_is_bounded(self):
        from test_export import _ensure_dbus_next
        _ensure_dbus_next()
        from airsupply import controller
        now = dt.datetime(2026,12,31, tzinfo=dt.timezone.utc)
        self.assertEqual(30, controller.logged_data_timeout("2026-12-24T00:00:00Z", now))
        self.assertGreater(controller.logged_data_timeout("2026-07-01T00:00:00Z", now), 90)
        self.assertEqual(600, controller.logged_data_timeout("2008-01-01T00:00:00Z", now))

    def test_auto_history_watermark_and_retry_throttle(self):
        from test_export import _ensure_dbus_next
        _ensure_dbus_next()
        from airsupply import controller
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"AIRSUPPLY_HISTORY_STATE": os.path.join(tmp, "history.json")}):
                c = controller.Controller(bus=None, version="dev")
                self.assertFalse(c._history_due("synthetic", None))
                self.assertTrue(c._history_due("synthetic", "2026-01-02T17:00:00+00:00"))
                c._auto_history_attempts["synthetic"] = controller.time.monotonic()
                self.assertFalse(c._history_due("synthetic", "2026-01-02T17:00:00+00:00"))
                c._auto_history_attempts.clear()
                self.assertTrue(c.nightly_archive.update("synthetic", capture(at="2026-01-03T13:00:00+13:00"), TZ, "2026-01-02T17:00:00+00:00"))
                self.assertFalse(c._history_due("synthetic", "2026-01-02T17:00:00+00:00"))


if __name__ == "__main__":
    unittest.main()
