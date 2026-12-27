# garmin-sync

Copies your Garmin Connect data (activities, FIT files, sleep, HRV, body battery,
stress, heart rate, weight and more) into a folder on your Mac, twice a day.
By default that folder is in Google Drive, so tools like Claude's Google Drive
connector can read your training data.

It uses Garmin's official, read-only
[Personal API](https://github.com/garmin/connect-personal-api-python). It never
writes anything back to your Garmin account.

## What you need

- A Mac (scheduling uses `launchd`)
- Python 3.12 or newer: `brew install python@3.12`
- A Garmin Connect Personal API key. Create one at
  <https://connect.garmin.com/app/settings/personalApiToken>
- Somewhere to put the data, either:
  - [Google Drive for desktop](https://www.google.com/drive/download/) with a
    folder called `Ironman` in **My Drive** (the default), or
  - any folder you like (see [Settings](#settings))

## Install

```bash
git clone https://github.com/porhkz/garmin-sync.git
cd garmin-sync
bash install.sh
```

The installer:

1. Creates a virtual environment in `~/.garmin-sync` and installs the Garmin client.
2. Asks for your API key (hidden input) and saves it to
   `~/.config/garmin/connect-personal-api-key` with `chmod 600`. It only asks the first time.
3. Schedules the sync for 07:45 and 21:15 every day. If your Mac was asleep, the
   missed run happens when it wakes.
4. Backfills the last 30 days.

The scheduled job runs `garmin_sync.py` from the folder you cloned into, so
don't move or delete that folder. After a `git pull`, the next run picks up the
changes. Re-run `bash install.sh` only if `install.sh` or `requirements.txt` changed.

## Settings

Set these when you run the installer:

| Variable | What it does | Default |
| --- | --- | --- |
| `GARMIN_SYNC_OUT` | Folder to write data into | `My Drive/Ironman` in Google Drive |
| `GARMIN_SYNC_SINCE` | Date to backfill from (`YYYY-MM-DD`) | 30 days ago |

For example, to skip Google Drive and backfill from the start of the year:

```bash
mkdir -p ~/Garmin
GARMIN_SYNC_OUT="$HOME/Garmin" GARMIN_SYNC_SINCE=2026-01-01 bash install.sh
```

## Output

Everything goes into a `garmin/` subfolder:

```
garmin/
  activities.csv                 one row per activity: distance, pace, HR, power, training load...
  activities/<date>_<type>_<id>.fit   original FIT file
  activities/<date>_<type>_<id>.json  activity summary, details and linked planned workout
  wellness/YYYY-MM-DD.json       HRV, sleep, body battery, stress, HR, weight, hydration, food log
  profile.json                   HR zones, max/threshold HR and other watch settings
  last_sync.json                 result of the last sync: ok, partial or failed, and what failed
```

The last two days of wellness data are fetched again on every run, because
Garmin finalises sleep and HRV the next morning.

If your Mac has been off for a while, the next scheduled run goes back to the last
good sync, so there are no gaps.

## Everyday use

```bash
# Run a sync now
launchctl kickstart gui/$(id -u)/com.garmin-sync

# Watch the log
tail -f ~/.garmin-sync/sync.log

# Run by hand (backfill, or a different window)
~/.garmin-sync/venv/bin/python garmin_sync.py --since 2026-01-01 -v
~/.garmin-sync/venv/bin/python garmin_sync.py --days 7 --out ~/Garmin -v
```

Run the tests with `~/.garmin-sync/venv/bin/python -m unittest`.

## Uninstall

```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.garmin-sync.plist
rm ~/Library/LaunchAgents/com.garmin-sync.plist
rm -rf ~/.garmin-sync
rm ~/.config/garmin/connect-personal-api-key   # optional: removes your saved key
```

Your synced data stays where it is.

## Troubleshooting

- **"Can't find the Ironman folder"**: Google Drive for desktop isn't running,
  or `My Drive/Ironman` doesn't exist. Create the folder, or set `GARMIN_SYNC_OUT`.
- **Authentication errors**: the key may have been revoked. Create a new one,
  then run `rm ~/.config/garmin/connect-personal-api-key && bash install.sh`.
- **A data type is missing**: if one endpoint fails, the sync keeps any data it
  already had, carries on, and retries on later runs for 30 days. `last_sync.json`
  lists what failed, and you get a macOS notification when something new breaks.
  To retry older data, run by hand with `--since`. Details are in
  `~/.garmin-sync/sync.log`.

## Security

Your API key stays only in `~/.config/garmin/connect-personal-api-key` (or the
`GARMIN_PERSONAL_API_KEY` environment variable). It is never passed on the
command line or written into this repo. The `.gitignore` excludes key files,
`.env` and logs.
