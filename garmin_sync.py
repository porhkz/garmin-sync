#!/usr/bin/env python3
"""Sync Garmin Connect data into a folder (by default My Drive/Ironman in Google Drive).

Uses Garmin's official Personal API (read-only) via the
garmin-connect-personal-api-python package. Writes into a folder that
Google Drive for desktop syncs, so Claude can read it with the Drive connector.

Output (under <out>/garmin/):
  activities/YYYY-MM-DD_HHMM_<type>_<activityId>.fit   original FIT file
  activities/YYYY-MM-DD_HHMM_<type>_<activityId>.json  activity summary/details
  activities.csv                                       one row per activity (easy to scan)
  wellness/YYYY-MM-DD.json                             HRV, sleep, body battery, daily summary,
                                                       stress, all-day HR (resting HR), weight,
                                                       hydration, food log
  profile.json                                         watch settings: HR zones, max/LT HR, VO2 max etc.

Usage:
  python3 garmin_sync.py                    # last 3 days (default, for the daily job)
  python3 garmin_sync.py --since 2026-11-02 # backfill
  python3 garmin_sync.py --days 7 --out "/path/to/Ironman"

The output folder defaults to $GARMIN_SYNC_OUT, else My Drive/Ironman in the
first Google Drive for desktop account found.

The Garmin API key is read from ~/.config/garmin/connect-personal-api-key
(chmod 600) or the GARMIN_PERSONAL_API_KEY environment variable. Never pass it
on the command line or paste it anywhere else.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import re
import sys
import time
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

from garmin_personal_api import (
    GarminPersonalApiClient,
    GarminPersonalApiError,
    PersonalApiAuthenticator,
    resolve_api_key,
)



def default_out() -> Path:
    """$GARMIN_SYNC_OUT, else the first Google Drive for desktop account's My Drive/Ironman."""
    if env := os.environ.get("GARMIN_SYNC_OUT"):
        return Path(env).expanduser()
    drives = sorted((Path.home() / "Library/CloudStorage").glob("GoogleDrive-*/My Drive/Ironman"))
    return drives[0] if drives else Path.home() / "Library/CloudStorage/GoogleDrive/My Drive/Ironman"


DEFAULT_OUT = default_out()
CSV_FIELDS = [
    "activityId", "date", "startTimeLocal", "type", "name", "distance_km", "duration_min",
    "moving_min", "avgHR", "maxHR", "avgPower", "normPower", "avgSpeed_kmh", "pace_min_per_km",
    "pace_min_per_100m", "elevGain_m", "aerobicTE", "anaerobicTE", "trainingLoad", "calories",
    "plannedWorkout", "file",
]
log = logging.getLogger("garmin_sync")


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "activity").lower()).strip("-") or "activity"


def fmt_pace(sec_per_unit: float | None) -> str:
    if not sec_per_unit or sec_per_unit <= 0:
        return ""
    m, s = divmod(round(sec_per_unit), 60)
    return f"{m}:{s:02d}"


def workout_names(workouts) -> str:
    """Best-effort name(s) of the planned workout(s) linked to an activity."""
    if isinstance(workouts, dict):
        workouts = workouts.get("workouts") or workouts.get("data") or [workouts]
    names = []
    for w in workouts or []:
        if isinstance(w, dict):
            n = w.get("workoutName") or w.get("name") or (w.get("workout") or {}).get("workoutName")
            if n:
                names.append(str(n))
    return " | ".join(dict.fromkeys(names))


def csv_row(a: dict, fname: str, planned: str = "") -> dict:
    dist = a.get("distance") or 0.0          # metres
    dur = a.get("duration") or 0.0           # seconds
    moving = a.get("movingDuration") or dur
    speed = a.get("averageSpeed") or 0.0     # m/s
    type_key = (a.get("activityType") or {}).get("typeKey", "")
    is_swim = "swim" in type_key
    start = a.get("startTimeLocal", "")
    return {
        "activityId": a.get("activityId"),
        "date": start[:10],
        "startTimeLocal": start,
        "type": type_key,
        "name": a.get("activityName", ""),
        "distance_km": round(dist / 1000, 3) if dist else "",
        "duration_min": round(dur / 60, 1) if dur else "",
        "moving_min": round(moving / 60, 1) if moving else "",
        "avgHR": a.get("averageHR", ""),
        "maxHR": a.get("maxHR", ""),
        "avgPower": a.get("avgPower", ""),
        "normPower": a.get("normPower", ""),
        "avgSpeed_kmh": round(speed * 3.6, 2) if speed else "",
        "pace_min_per_km": "" if is_swim else fmt_pace(1000 / speed if speed else None),
        "pace_min_per_100m": fmt_pace(100 / speed if speed else None) if is_swim else "",
        "elevGain_m": a.get("elevationGain", ""),
        "aerobicTE": a.get("aerobicTrainingEffect", ""),
        "anaerobicTE": a.get("anaerobicTrainingEffect", ""),
        "trainingLoad": a.get("activityTrainingLoad", ""),
        "calories": a.get("calories", ""),
        "plannedWorkout": planned,
        "file": fname,
    }


def call(fn, *args, **kwargs):
    """Call an endpoint; log and return None on failure so one bad endpoint doesn't stop the sync."""
    try:
        return fn(*args, **kwargs)
    except GarminPersonalApiError as exc:
        log.warning("%s failed: %s", getattr(fn, "__name__", fn), exc)
        return None


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str))
    tmp.replace(path)


def list_activities(client: GarminPersonalApiClient, start: date, end: date) -> list[dict]:
    out, offset, page = [], 0, 50
    while True:
        batch = client.search_activities(start=offset, limit=page, start_date=start, end_date=end) or []
        out.extend(batch)
        if len(batch) < page:
            return out
        offset += page


def sync_activities(client, start: date, end: date, root: Path) -> int:
    act_dir = root / "activities"
    act_dir.mkdir(parents=True, exist_ok=True)
    csv_path = root / "activities.csv"
    rows: dict[str, dict] = {}
    if csv_path.exists():
        with csv_path.open(newline="") as f:
            rows = {r["activityId"]: r for r in csv.DictReader(f)}

    new = 0
    for a in list_activities(client, start, end):
        aid = str(a.get("activityId"))
        type_key = (a.get("activityType") or {}).get("typeKey", "activity")
        st = a.get("startTimeLocal", "")
        stamp = st[:10] + "_" + st[11:16].replace(":", "") if len(st) >= 16 else "unknown"
        base = f"{stamp}_{slug(type_key)}_{aid}"
        fit_path = act_dir / f"{base}.fit"

        if not fit_path.exists():
            try:
                raw = client.download_activity(aid)
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    member = next((n for n in zf.namelist() if n.lower().endswith(".fit")), None)
                    if member is None:
                        raise GarminPersonalApiError(f"no .fit in download: {zf.namelist()}")
                    fit_path.write_bytes(zf.read(member))
                new += 1
                log.info("saved %s", fit_path.name)
            except (GarminPersonalApiError, zipfile.BadZipFile) as exc:
                log.warning("FIT download failed for %s: %s", aid, exc)
            time.sleep(0.5)

        json_path = act_dir / f"{base}.json"
        saved = json.loads(json_path.read_text()) if json_path.exists() else {}
        if "workouts" not in saved:  # new file, or saved before the planned-workout link existed
            saved = {
                "summary": a,
                "detail": saved.get("detail") or call(client.get_activity, aid),
                "workouts": call(client.get_activity_workouts, aid),
            }
            write_json(json_path, saved)

        rows[aid] = csv_row(a, fit_path.name if fit_path.exists() else "",
                            workout_names(saved.get("workouts")))

    with csv_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows.values(), key=lambda r: r.get("startTimeLocal", "")):
            w.writerow(r)
    return new


def sync_wellness(client, start: date, end: date, root: Path, refresh_days: int = 2) -> None:
    w_dir = root / "wellness"
    w_dir.mkdir(parents=True, exist_ok=True)
    today = date.today()
    d = start
    while d <= end:
        path = w_dir / f"{d.isoformat()}.json"
        # Recent days get re-fetched (sleep/HRV/body battery finalise the next morning);
        # older files are topped up once if they predate the extra data sets.
        old = json.loads(path.read_text()) if path.exists() else {}
        if not old or (today - d).days < refresh_days or "stress" not in old:
            write_json(path, {
                "date": d.isoformat(),
                "fetched": datetime.now().isoformat(timespec="seconds"),
                "hrv": call(client.get_daily_hrv, d),
                "sleep": call(client.get_daily_sleep, d),
                "body_battery": call(client.get_daily_body_battery, d, d),
                "daily_summary": call(client.get_daily_summaries, d, d),
                "stress": call(client.get_daily_stress, d, d),
                "heart_rate": call(client.get_daily_heart_rate, d),
                "weight": call(client.get_weight_measurements, d, d),
                "hydration": call(client.get_daily_hydration, d, d),
                "food_log": call(client.get_daily_food_logs, d),
            })
            log.info("wellness %s", d)
            time.sleep(0.5)
        d += timedelta(days=1)


def sync_profile(client, root: Path) -> None:
    """Thresholds and zones the watch is using (cheap; refreshed every run)."""
    write_json(root / "profile.json", {
        "fetched": datetime.now().isoformat(timespec="seconds"),
        "settings": call(client.get_user_profile_settings),
        "heart_rate_zones": call(client.get_heart_rate_zones),
    })


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output folder (default: $GARMIN_SYNC_OUT or My Drive/Ironman)")
    p.add_argument("--days", type=int, default=3, help="look-back window in days (default 3)")
    p.add_argument("--since", type=date.fromisoformat, help="backfill from this date (YYYY-MM-DD)")
    p.add_argument("--no-wellness", action="store_true", help="skip HRV/sleep/body battery")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s")
    if not args.out.is_dir():
        log.error("Output folder not found: %s (is Google Drive for desktop running?)", args.out)
        return 2

    end = date.today()
    start = args.since or end - timedelta(days=args.days - 1)
    root = args.out / "garmin"
    root.mkdir(exist_ok=True)

    token = PersonalApiAuthenticator().obtain_token(resolve_api_key())
    with GarminPersonalApiClient(token.access_token) as client:
        sync_profile(client, root)
        new = sync_activities(client, start, end, root)
        if not args.no_wellness:
            sync_wellness(client, start, end, root)

    write_json(root / "last_sync.json", {
        "synced_at": datetime.now().isoformat(timespec="seconds"),
        "window": [start.isoformat(), end.isoformat()],
        "new_activities": new,
    })
    print(f"Garmin sync OK: {start} to {end}, {new} new activities")
    return 0


if __name__ == "__main__":
    sys.exit(main())
