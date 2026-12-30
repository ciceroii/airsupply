"""Synthetic regressions for the observed AirMini LoggedData record shape."""
import asyncio
import csv
import datetime
import io
import unittest

from airsupply import entities, export, therapy, views

LEAK = "TherapyOneMinutePeriodic-Leak"
PRESSURE = "TherapyOneMinutePeriodic-InspiratoryPressure"
STATUS = "UsageEvents-TherapyStatusEvent"
RESP = "TherapyEvents-RespiratoryEvent"
START = "2026-01-01T00:00:47.660Z"


def chunk(*records):
    return {"jsonrpc": "2.0", "method": "LoggedData", "params": {"logStreamId": 7, "data": list(records)}}


def periodic(signal, values, complete=False, start=START):
    return {"complete": complete, "dataId": signal, "periodic": {"interval": 60.0, "startTime": start, "values": values}}


def events(signal, records, complete=True):
    return {"complete": complete, "dataId": signal, "events": records}


def ev(kind, timestamp=START):
    return {"event": kind, "time": timestamp}


class NestedLoggedData(unittest.TestCase):
    def setUp(self):
        self.chunks = [
            chunk(periodic(LEAK, [0.1, 0.2], False), periodic(PRESSURE, [8.0, 10.0], True)),
            chunk(periodic(LEAK, [0.3], True, "2026-01-02T00:00:47.660Z")),
            chunk(events(STATUS, [ev("MaskOn"), ev("MaskOff", "2026-01-01T00:05:00Z")])),
            chunk(events(RESP, [ev("HypopneaStart"), ev("HypopneaEnd", "2026-01-01T00:02:00Z"), ev("HypopneaEnd", "2026-01-01T00:02:00Z"), ev("CentralApneaEnd", "2026-01-01T00:04:00Z")])),
        ]

    def test_nested_records_summary(self):
        summary = therapy.summarize_logged_data(self.chunks, (LEAK, PRESSURE, STATUS, RESP))
        self.assertTrue(summary["complete"])
        self.assertEqual(4, summary["chunk_count"])
        self.assertEqual(5, summary["sample_count"])
        self.assertEqual({LEAK: 3, PRESSURE: 2}, summary["sample_counts"])
        self.assertEqual(2, summary["respiratory_events"])
        self.assertEqual({"Hypopnea": 1, "CentralApnea": 1}, summary["event_counts"])
        self.assertEqual(3, summary["respiratory_event_records"])
        self.assertEqual(2, summary["therapy_status_records"])
        self.assertAlmostEqual(0.2, summary["leak_raw_average"])
        self.assertAlmostEqual(9.0, summary["pressure_raw_average"])
        self.assertNotIn("leak_average", summary)
        self.assertNotIn("pressure_average", summary)
        state = entities.state({}, None, logged_summary=summary)
        self.assertEqual(2, state["respiratory_events"])
        self.assertNotIn("leak_average", state)
        self.assertNotIn("pressure_average", state)

    def test_partial_or_missing_respiratory_stream_is_unknown_not_zero(self):
        data = [chunk(periodic(LEAK, [0.1], True), events(RESP, [ev("HypopneaEnd")], False))]
        summary = therapy.summarize_logged_data(data, (LEAK, RESP, PRESSURE))
        self.assertFalse(summary["complete"])
        self.assertIsNone(summary["respiratory_events"])
        self.assertEqual(sorted([PRESSURE, RESP]), summary["missing_completion_signals"])
        self.assertNotIn("respiratory_events", entities.state({}, None, logged_summary=summary))
        self.assertIsNone(therapy.summarize_logged_data([], (RESP,))["respiratory_events"])
        self.assertEqual(0, therapy.summarize_logged_data([chunk(events(RESP, []))], (RESP,))["respiratory_events"])

    def test_all_signals_have_independent_completion(self):
        self.assertEqual({PRESSURE}, therapy.completed_signals(self.chunks[:1]))
        self.assertEqual({LEAK, PRESSURE, STATUS, RESP}, therapy.completed_signals(self.chunks))
        self.assertFalse(therapy.is_stream_end(self.chunks[0]))

    def test_collector_waits_for_each_signal(self):
        from test_export import _ensure_dbus_next
        _ensure_dbus_next()
        from airsupply.controller import _LoggedCollector

        async def collect():
            collector = _LoggedCollector([LEAK, PRESSURE])
            collector.add(self.chunks[0])
            self.assertFalse(collector._done.is_set())
            collector.add(self.chunks[1])
            self.assertTrue(collector._done.is_set())
            self.assertEqual(self.chunks[:2], await collector.wait(idle=0.01))
            partial = _LoggedCollector([LEAK, PRESSURE])
            partial.add(self.chunks[0])
            self.assertEqual([self.chunks[0]], await partial.wait(idle=0.001))
            self.assertFalse(partial._done.is_set())
        asyncio.run(collect())

    def test_csv_preserves_raw_samples_times_and_gaps(self):
        rows = list(csv.DictReader(io.StringIO(export.build_csv_export({"chunks": self.chunks}))))
        self.assertEqual(11, len(rows))
        leak = [row for row in rows if row["signal"] == LEAK]
        self.assertEqual(["0.1", "0.2", "0.3"], [row["raw_value"] for row in leak])
        self.assertEqual(["2026-01-01T00:00:47.660000Z", "2026-01-01T00:01:47.660000Z", "2026-01-02T00:00:47.660000Z"], [row["timestamp"] for row in leak])
        self.assertEqual("MaskOn", next(row["event"] for row in rows if row["signal"] == STATUS))
        with self.assertRaisesRegex(ValueError, "Use CSV or JSON"):
            export.build_edf_export("Synthetic", {"chunks": self.chunks})

    def test_invalid_sample_does_not_shift_later_sample_times(self):
        data = [chunk(periodic(LEAK, [0.1, None, 0.3], True))]
        rows = list(csv.DictReader(io.StringIO(export.build_csv_export({"chunks": data}))))
        self.assertEqual(2, len(rows))
        self.assertEqual("2026-01-01T00:02:47.660000Z", rows[1]["timestamp"])

    def test_view_marks_unknown_and_disables_misleading_edf(self):
        data = [chunk(periodic(LEAK, [0.0], True))]
        html = views._render_history_panel(None, {"chunks": data, "summary": therapy.summarize_logged_data(data, (LEAK, RESP))})
        self.assertIn("Unknown (not confirmed)", html)
        self.assertIn("unit unverified", html)
        self.assertIn("Export CSV", html)
        self.assertNotIn("Export EDF+ (OSCAR)", html)

    def test_default_window_is_seven_days(self):
        now = datetime.datetime(2026, 1, 8, 0, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual("2026-01-01T00:00:00.000Z", therapy.recent_history_start(now))


if __name__ == "__main__":
    unittest.main()
