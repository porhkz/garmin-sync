"""Offline tests using a fake Garmin client: python -m unittest"""
import io
import json
import logging
import sys
import tempfile
import unittest
import zipfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import requests

import garmin_sync as gs

TODAY = date.today()


def ago(days):
    return TODAY - timedelta(days=days)


class FakeClient:
    def __init__(self, broken=(), activities=()):
        self.broken, self.activities, self.calls = set(broken), list(activities), []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __getattr__(self, name):
        def endpoint(*args, **kwargs):
            self.calls.append((name, args))
            if name in self.broken:
                raise gs.GarminPersonalApiError("HTTP 500")
            if name == "search_activities":
                lo, hi = kwargs["start_date"].isoformat(), kwargs["end_date"].isoformat()
                return [a for a in self.activities if lo <= a["startTimeLocal"][:10] <= hi]
            if name == "download_activity":
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as zf:
                    zf.writestr("a.fit", b"fit")
                return buf.getvalue()
            return {"from": name}
        return endpoint


class SyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.root = self.out / "garmin"
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def run_sync(self, client, *args):
        with mock.patch.object(gs, "PersonalApiAuthenticator"), \
             mock.patch.object(gs, "resolve_api_key"), \
             mock.patch.object(gs, "GarminPersonalApiClient", return_value=client), \
             mock.patch.object(gs, "notify") as self.notify, \
             mock.patch.object(gs.time, "sleep"), \
             mock.patch("builtins.print"), \
             mock.patch.object(sys, "argv", ["garmin_sync.py", "--out", str(self.out), *args]):
            return gs.main()

    def put(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def get(self, name):
        return json.loads((self.root / name).read_text())

    def put_day(self, d, fetched, **extra):
        keys = ("hrv", "sleep", "body_battery", "daily_summary", "stress", "heart_rate",
                "weight", "hydration", "food_log")
        self.put(f"wellness/{d}.json",
                 {"date": str(d), "fetched": f"{fetched}T21:15:00", **dict.fromkeys(keys, "old"), **extra})

    def test_resumes_from_old_format_last_sync(self):
        self.put("last_sync.json", {"window": [str(ago(12)), str(ago(10))]})
        self.put_day(ago(10), ago(10))  # fetched before the day was over
        self.run_sync(FakeClient())
        self.assertEqual(len(list((self.root / "wellness").glob("*.json"))), 11)
        self.assertEqual(self.get(f"wellness/{ago(10)}.json")["sleep"], {"from": "get_daily_sleep"})
        self.assertEqual(self.get("last_sync.json")["synced_through"], str(TODAY))

    def test_short_manual_run_does_not_hide_gap(self):
        self.put("last_sync.json", {"window": [str(ago(12)), str(ago(10))]})
        self.run_sync(FakeClient(), "--days", "1")
        self.assertEqual(self.get("last_sync.json")["synced_through"], str(ago(10)))

    def test_first_run_without_wellness_is_not_marked_synced(self):
        self.run_sync(FakeClient(), "--no-wellness")
        self.assertIsNone(gs.synced_through(self.get("last_sync.json")))

    def test_failure_keeps_data_then_retries_only_what_failed(self):
        self.put_day(TODAY, TODAY)
        self.assertEqual(self.run_sync(FakeClient(broken=["get_daily_sleep"])), 0)
        day = self.get(f"wellness/{TODAY}.json")
        self.assertEqual((day["sleep"], day["failed"]), ("old", ["sleep"]))
        last = self.get("last_sync.json")
        self.assertEqual(last["status"], "partial")
        self.assertIn(f"wellness {TODAY}: sleep", last["failures"])
        self.notify.assert_called_once()
        self.run_sync(FakeClient(broken=["get_daily_sleep"]))
        self.notify.assert_not_called()  # same problem, no second alert

        self.put_day(ago(8), ago(7), failed=["sleep"])
        client = FakeClient()
        self.run_sync(client)
        day = self.get(f"wellness/{ago(8)}.json")
        self.assertEqual((day["sleep"], day["hrv"], day["failed"]), ({"from": "get_daily_sleep"}, "old", []))
        self.assertNotIn(("get_daily_hrv", (ago(8),)), client.calls)
        self.assertEqual(self.get("last_sync.json")["status"], "ok")

    def test_old_null_is_retried(self):
        self.put_day(ago(8), ago(7), food_log=None)
        self.run_sync(FakeClient())
        self.assertEqual(self.get(f"wellness/{ago(8)}.json")["food_log"], {"from": "get_daily_food_logs"})

    def test_failed_fit_is_retried_outside_window(self):
        act = {"activityId": 1, "startTimeLocal": f"{ago(8)} 07:00:00", "activityType": {"typeKey": "running"}}
        self.run_sync(FakeClient(broken=["download_activity"], activities=[act]), "--days", "10")
        self.assertIn("activity 1: fit", self.get("last_sync.json")["failures"])
        self.run_sync(FakeClient(activities=[act]))
        self.assertTrue((self.root / f"activities/{ago(8)}_0700_running_1.fit").exists())

    def test_aborted_run_is_reported_and_does_not_advance(self):
        self.put("last_sync.json", {"window": [str(ago(5)), str(ago(4))]})
        client = FakeClient()
        client.search_activities = mock.Mock(side_effect=requests.ConnectionError)
        self.assertEqual(self.run_sync(client), 1)
        last = self.get("last_sync.json")
        self.assertEqual((last["status"], last["error"]), ("failed", "ConnectionError"))
        self.assertEqual(gs.synced_through(last), ago(4))
        self.notify.assert_called_once()


if __name__ == "__main__":
    unittest.main()
