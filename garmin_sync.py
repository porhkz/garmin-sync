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
  last_sync.json                                       result of the last run, including anything that failed

Usage:
  python3 garmin_sync.py                    # last 3 days, or back to the last good sync if longer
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
import subprocess
import sys
import time
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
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
DEFAULT_DAYS = 3
RETRY_DAYS = 30  # keep retrying failed data for this long, then give up (use --since to force it)
API_ERRORS = (GarminPersonalApiError, requests.RequestException)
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


def refresh(saved: dict, calls: dict, keys, label: str, failures: list[str]) -> dict:
    """Fetch `keys` using `calls` (name -> function) and merge them into `saved`.

    A failed call keeps the value already saved, and is listed under "failed" so
    a later run retries it.
    """
    data, failed = dict(saved), []
    for key in keys:
        try:
            data[key] = calls[key]()
        except API_ERRORS as exc:
            log.warning("%s %s failed: %s", label, key, exc)
            data.setdefault(key, None)
            failed.append(key)
            failures.append(f"{label}: {key}")
    data["failed"] = failed
    return data


def unfetched(saved: dict, calls: dict) -> list[str]:
    """Names in `calls` that still need fetching."""
    if "failed" in saved:
        return [k for k in calls if k in saved["failed"] or k not in saved]
    return [k for k in calls if saved.get(k) is None]  # file predates "failed": null may be a failure


def read_json(path: Path) -> dict:
    """Saved JSON object, or {} if the file is missing or unreadable."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        log.warning("Ignoring unreadable file %s", path)
        return {}
    return data if isinstance(data, dict) else {}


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


def activity_retry_start(act_dir: Path, start: date) -> date:
    """Move `start` back to the oldest recent activity that is still incomplete."""
    cutoff = date.today() - timedelta(days=RETRY_DAYS)
    for path in sorted(act_dir.glob("*.json")):
        try:
            day = date.fromisoformat(path.name[:10])
        except ValueError:
            continue
        if day >= start:
            break
        if day >= cutoff and (not path.with_suffix(".fit").exists() or read_json(path).get("failed")):
            return day
    return start


def sync_activities(client, start: date, end: date, root: Path, failures: list[str]) -> int:
    act_dir = root / "activities"
    act_dir.mkdir(parents=True, exist_ok=True)
    start = activity_retry_start(act_dir, start)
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
            except (*API_ERRORS, zipfile.BadZipFile) as exc:
                log.warning("FIT download failed for %s: %s", aid, exc)
                failures.append(f"activity {aid}: fit")
            time.sleep(0.5)

        json_path = act_dir / f"{base}.json"
        saved = read_json(json_path)
        calls = {
            "detail": lambda: client.get_activity(aid),
            "workouts": lambda: client.get_activity_workouts(aid),
        }
        if keys := unfetched(saved, calls):
            saved = refresh({"summary": a, **saved}, calls, keys, f"activity {aid}", failures)
            write_json(json_path, saved)

        rows[aid] = csv_row(a, fit_path.name if fit_path.exists() else "",
                            workout_names(saved.get("workouts")))

    with csv_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows.values(), key=lambda r: r.get("startTimeLocal", "")):
            w.writerow(r)
    return new


def sync_wellness(client, start: date, end: date, root: Path, failures: list[str]) -> None:
    w_dir = root / "wellness"
    w_dir.mkdir(parents=True, exist_ok=True)
    today = date.today()
    d = min(start, today - timedelta(days=RETRY_DAYS))
    while d <= end:
        path = w_dir / f"{d.isoformat()}.json"
        # Before the window, only retry failures in files we already have.
        if d >= start or path.exists():
            sync_wellness_day(client, d, today, path, failures)
        d += timedelta(days=1)


def sync_wellness_day(client, d: date, today: date, path: Path, failures: list[str]) -> None:
    calls = {
        "hrv": lambda: client.get_daily_hrv(d),
        "sleep": lambda: client.get_daily_sleep(d),
        "body_battery": lambda: client.get_daily_body_battery(d, d),
        "daily_summary": lambda: client.get_daily_summaries(d, d),
        "stress": lambda: client.get_daily_stress(d, d),
        "heart_rate": lambda: client.get_daily_heart_rate(d),
        "weight": lambda: client.get_weight_measurements(d, d),
        "hydration": lambda: client.get_daily_hydration(d, d),
        "food_log": lambda: client.get_daily_food_logs(d),
    }
    old = read_json(path)
    # Sleep/HRV/body battery finalise the next morning, so re-fetch the last two days,
    # and any day last fetched before it was over (e.g. the Mac was then off for a week).
    fetched_mid_day = old.get("fetched", "")[:10] <= d.isoformat()
    keys = list(calls) if (today - d).days < 2 or fetched_mid_day else unfetched(old, calls)
    if not keys:
        return
    data = refresh(old, calls, keys, f"wellness {d}", failures)
    write_json(path, {**data, "date": d.isoformat(),
                      "fetched": datetime.now().isoformat(timespec="seconds")})
    log.info("wellness %s", d)
    time.sleep(0.5)


def sync_profile(client, root: Path, failures: list[str]) -> None:
    """Thresholds and zones the watch is using (cheap; refreshed every run)."""
    path = root / "profile.json"
    calls = {"settings": client.get_user_profile_settings, "heart_rate_zones": client.get_heart_rate_zones}
    data = refresh(read_json(path), calls, calls, "profile", failures)
    write_json(path, {**data, "fetched": datetime.now().isoformat(timespec="seconds")})


def synced_through(last: dict) -> date | None:
    """Last date with no gaps before it, according to last_sync.json."""
    try:
        if "synced_through" in last:
            return date.fromisoformat(last["synced_through"])
        return date.fromisoformat(last["window"][1])  # written by an older version
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def failure_kinds(failures: list[str]) -> set[str]:
    """{"wellness 2026-12-01: food_log"} -> {"food_log"}"""
    return {f.rsplit(": ", 1)[-1] for f in failures}


def notify(message: str) -> None:
    """Show a macOS notification for scheduled runs (in a terminal the output is enough)."""
    if sys.platform != "darwin" or sys.stderr.isatty():
        return
    script = 'on run argv\ndisplay notification (item 1 of argv) with title "Garmin sync"\nend run'
    try:
        subprocess.run(["osascript", "-e", script, message], timeout=10, check=False, capture_output=True)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Could not show notification: %s", exc)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output folder (default: $GARMIN_SYNC_OUT or My Drive/Ironman)")
    p.add_argument("--days", type=int,
                   help=f"look-back window in days (default {DEFAULT_DAYS}, or back to the last good sync if longer)")
    p.add_argument("--since", type=date.fromisoformat, help="backfill from this date (YYYY-MM-DD)")
    p.add_argument("--no-wellness", action="store_true", help="skip HRV/sleep/body battery")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s")
    if not args.out.is_dir():
        log.error("Output folder not found: %s (is Google Drive for desktop running?)", args.out)
        notify("Output folder not found. Is Google Drive running?")
        return 2

    root = args.out / "garmin"
    root.mkdir(exist_ok=True)
    last = read_json(root / "last_sync.json")
    through = synced_through(last)

    end = date.today()
    start = args.since or end - timedelta(days=(args.days or DEFAULT_DAYS) - 1)
    if through and not args.since and not args.days:
        start = min(start, through)

    failures: list[str] = []
    try:
        token = PersonalApiAuthenticator().obtain_token(resolve_api_key())
        with GarminPersonalApiClient(token.access_token) as client:
            sync_profile(client, root, failures)
            new = sync_activities(client, start, end, root, failures)
            if not args.no_wellness:
                sync_wellness(client, start, end, root, failures)
    except Exception as exc:
        log.exception("Garmin sync FAILED")
        # Keep the previous details, so the next run still resumes from the last good sync.
        write_json(root / "last_sync.json", {
            **last,
            "status": "failed",
            "failed_at": datetime.now().isoformat(timespec="seconds"),
            "error": type(exc).__name__,
        })
        notify(f"Sync failed ({type(exc).__name__}). It will catch up on the next run.")
        return 1

    # Only move forward if this run left no gap after the previous one.
    if not args.no_wellness and (through is None or start <= through):
        through = end
    write_json(root / "last_sync.json", {
        "status": "partial" if failures else "ok",
        "synced_at": datetime.now().isoformat(timespec="seconds"),
        "window": [start.isoformat(), end.isoformat()],
        "synced_through": through.isoformat() if through else None,
        "new_activities": new,
        "failures": failures,
    })
    summary = f"{start} to {end}, {new} new activities"
    if failures:
        print(f"Garmin sync PARTIAL: {summary}, {len(failures)} failed: {'; '.join(failures)}")
        # Failures are retried every run, so only alert when something new breaks.
        if failure_kinds(failures) - failure_kinds(last.get("failures", [])):
            notify(f"{len(failures)} item(s) failed: {', '.join(sorted(failure_kinds(failures)))}. Will retry.")
    else:
        print(f"Garmin sync OK: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
