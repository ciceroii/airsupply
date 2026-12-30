"""Synthetic archive dashboards, CSV and API tests (no live device required)."""
import csv
import datetime as dt
import io
import os
import tempfile
import unittest
from types import SimpleNamespace

from airsupply import archive_view, entities, nightly, views
from test_nightly import TZ, capture, ev, samples, LEAK, PRESSURE
from test_export import _ensure_dbus_next

ADDRESS = "00:00:00:00:00:01"


def rows():
    return [
        {"night_date": "2025-12-31", "usage_seconds": 6*3600, "recorded_event_count": None,
         "pressure_raw": {"samples": 2, "mean": 4}, "session_count": 1},
        {"night_date": "2026-01-01", "usage_seconds": 8*3600, "recorded_event_count": 0,
         "pressure_raw": {"samples": 6, "mean": 8}, "session_count": 2},
        {"night_date": "2026-01-03", "usage_seconds": 4*3600, "recorded_event_count": 3,
         "provisional": True, "session_count": 1},
    ]


class ArchiveStatsTests(unittest.TestCase):
    def test_range_and_weighted_metrics(self):
        o = archive_view.overview(rows(), "2025-12-31", "2026-01-03", "week")
        self.assertEqual(4, o["calendar_nights"])
        self.assertEqual(3, o["summary"]["recorded_nights"])
        self.assertEqual(6, o["summary"]["mean_hours"])
        self.assertEqual(18, o["summary"]["total_hours"])
        self.assertEqual(2, o["summary"]["event_nights"])
        self.assertEqual(1.5, o["summary"]["mean_events"])
        self.assertEqual(7, o["summary"]["pressure_raw_mean"])
        self.assertIsNone(o["summary"]["leak_raw_mean"])
        self.assertEqual(1, o["summary"]["provisional_nights"])
        self.assertEqual("2025-12-29", o["periods"][0]["period"])
        self.assertEqual(2, len(archive_view.overview(rows(), group="year")["periods"]))
        self.assertEqual(2, len(archive_view.overview(rows(), group="month")["periods"]))

    def test_invalid_or_empty_range(self):
        with self.assertRaises(ValueError):
            archive_view.overview(rows(), "2026-02-01", "2026-01-01")
        with self.assertRaises(ValueError):
            archive_view.overview(rows(), "20260101")
        with self.assertRaises(ValueError):
            archive_view.overview(rows(), group="quarter")
        empty = archive_view.overview(rows(), "2026-02-01", "2026-02-02")
        self.assertEqual(2, empty["calendar_nights"])
        self.assertEqual(0, empty["summary"]["recorded_nights"])
        self.assertIsNone(empty["summary"]["mean_hours"])
        self.assertIsNone(empty["summary"]["recorded_events"])

    def test_nightly_csv_distinguishes_zero_unknown(self):
        records=list(csv.DictReader(io.StringIO("".join(archive_view.nightly_csv(rows())))))
        self.assertEqual("", records[0]["recorded_event_count"])
        self.assertEqual("0", records[1]["recorded_event_count"])
        self.assertEqual("8", records[1]["pressure_raw_mean"])
        self.assertEqual("", records[2]["pressure_raw_mean"])
        self.assertEqual("'=test", next(csv.reader(io.StringIO(archive_view.csv_line(["=test"]))))[0])
        self.assertIn("Explore historical archive", views._render_history_panel(None, None))

    def test_raw_export_pages_without_duplicate_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            a=nightly.Archive(os.path.join(tmp,"archive.json"))
            c=capture()
            # Multiple pages and duplicate marker times with different kinds.
            c["chunks"][0]["params"]["data"][2]=samples(LEAK, "2026-01-02T22:00:00+13:00", list(range(4100)))
            self.assertTrue(a.update(ADDRESS,c,TZ))
            raw=list(csv.DictReader(io.StringIO("".join(archive_view.detail_csv(a.details,ADDRESS)))))
            leaked=[r for r in raw if r["signal"]==LEAK]
            self.assertEqual(4100,len(leaked))
            self.assertEqual(4100,len(set(x["timestamp_utc"] for x in leaked)))
            detail=archive_view.night_detail(a,ADDRESS,"2026-01-03")
            self.assertEqual("2026-01-03",detail["night"]["night_date"])
            self.assertGreater(len(detail["detail"][LEAK]),0)
            self.assertLess(len(detail["detail"][LEAK]),4100)
            self.assertIsNone(archive_view.night_detail(a,ADDRESS,"2026-01-01"))
            self.assertEqual({},a.metrics("other"))
            metrics=a.metrics(ADDRESS)
            self.assertEqual(1,metrics["archive_night_count"])
            self.assertEqual(1,metrics["nightly_session_count"])
            state=entities.state({},None,False,logged_summary=metrics)
            self.assertEqual(8,state["nightly_usage_hours"])
            self.assertEqual(1,state["archive_night_count"])
            self.assertIn("archive_last_sync",state)
            self.assertNotIn("ahi",state)


class ArchiveHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _ensure_dbus_next()
        from airsupply.web import make_app
        from aiohttp.test_utils import TestClient, TestServer
        self.tmp=tempfile.TemporaryDirectory()
        self.a=nightly.Archive(os.path.join(self.tmp.name,"archive.json"))
        self.a.update(ADDRESS,capture(),TZ)
        ctl=SimpleNamespace(nightly_archive=self.a,selected=ADDRESS,history_zone=TZ,
                            machines=lambda:[{"address":ADDRESS}])
        self.client=TestClient(TestServer(make_app(ctl)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def test_archive_api_and_exports(self):
        res=await self.client.get("/archive")
        self.assertEqual(200,res.status)
        self.assertIn("assets/archive.js",await res.text())
        res=await self.client.get("/assets/archive.js")
        self.assertEqual(200,res.status)
        res=await self.client.get("/api/archive/overview?group=month")
        report=await res.json()
        self.assertEqual(1,report["archive_count"])
        self.assertEqual("2026-01-01",report["periods"][0]["period"])
        self.assertEqual(TZ.key,report["timezone"])
        res=await self.client.get("/api/archive/night?date=2026-01-03")
        detail=await res.json()
        self.assertEqual(3,len(detail["detail"][PRESSURE]))
        for path in ("/api/archive/overview?address=missing","/api/archive/night?date=2026-01-02"):
            res=await self.client.get(path)
            self.assertEqual(404,res.status)
        res=await self.client.get("/api/archive/overview?group=bogus")
        self.assertEqual(400,res.status)
        res=await self.client.get("/api/archive/export?format=nightly")
        self.assertEqual(200,res.status)
        self.assertTrue(res.headers["Content-Disposition"].startswith("attachment"))
        nightly_rows=list(csv.DictReader(io.StringIO(await res.text())))
        self.assertEqual(1,len(nightly_rows))
        res=await self.client.get("/api/archive/export?format=detail&start=2026-01-03&end=2026-01-03")
        raw=list(csv.DictReader(io.StringIO(await res.text())))
        self.assertEqual(3,len([r for r in raw if r["signal"]==PRESSURE]))
        self.assertTrue(all(r["timestamp_utc"].endswith("+00:00") for r in raw))
        res=await self.client.get("/api/archive/export?format=notvalid")
        self.assertEqual(400,res.status)


if __name__=="__main__":
    unittest.main()
