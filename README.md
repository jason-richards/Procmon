# procmon

A single-process FastAPI service that combines two responsibilities:

1. **Process monitor** — list and kill Linux processes belonging to a given user.
2. **Daily watcher** — enforce a daily runtime cap ("this user may run this process for at
   most N seconds per day") by polling process state and killing processes that go over
   their cap, tracking cumulative usage in a small JSON file.

It's designed to run as a `systemd` service, typically as `root` (it needs to see and kill
processes owned by any Linux user).

---

## Table of contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Endpoints](#endpoints)
  - [`GET /processes`](#get-processes)
  - [`POST /kill`](#post-kill)
  - [`POST /limits`](#post-limits)
  - [`GET /limits`](#get-limits)
  - [`GET /history`](#get-history)
  - [`GET /usage/today`](#get-usagetoday)
- [Data storage](#data-storage)
- [Logging](#logging)
- [Kill behavior (terminate → grace period → kill)](#kill-behavior-terminate--grace-period--kill)
- [Timezones and daily quota resets](#timezones-and-daily-quota-resets)
- [Service management](#service-management)
- [Security notes](#security-notes)

---

## How it works

- Every request must carry `Authorization: Bearer <PROCMON_SECRET_TOKEN>`.
- You register a **limit rule** via `POST /limits` — e.g. "user `alice` may run `ffmpeg` for
  at most 3600 seconds/day."
- A background loop (`enforce_daily_limits_loop`), polling every `PROCMON_POLL_INTERVAL`
  seconds, checks each rule against live process state (via `GET /processes`) plus
  previously-recorded usage for the day. Once a user/process combination hits its cap, the
  loop calls `POST /kill` on the offending PID.
- Usage is written to the JSON data file **before** the kill is attempted (not after), so a
  slow kill, a failed kill request, or a crash/restart of procmon itself can't cause the
  daily total to under-count and quietly let something run over its limit.
- Rules can point at `machine_url` other than the local instance, so one procmon instance
  can enforce limits on remote machines running a compatible `/processes` + `/kill` API.
  The rule's own machine is authenticated using this instance's own
  `PROCMON_SECRET_TOKEN` — rules no longer carry a separate per-rule token.

---

## Requirements

- Python 3.9+ (uses `zoneinfo`)
- `systemd` (for the `install`/service-management Makefile targets)
- Root privileges to install and to run the service (it needs to enumerate/kill processes
  across all users)

Python dependencies (see `requirements.txt`): `fastapi`, `uvicorn`, `pydantic`, `psutil`,
`httpx`, `tzdata`.

---

## Installation

A `Makefile` is provided for both local development and system deployment.

```bash
# Local dev: create .venv and install dependencies
make build
make run              # run in the foreground out of .venv

# System install: deploys to /opt/procmon, sets up systemd, starts the service
sudo make install

# Manage the running service
make status
make logs             # journalctl -u procmon -f
make restart

# Redeploy app code only (keeps config + data)
sudo make reinstall

# Remove the app (keeps data/config/logs)
sudo make uninstall

# Remove everything, including data/logs/config (irreversible)
sudo make purge
```

`sudo make install` sets up:

| Path                              | Purpose                                              |
|------------------------------------|-------------------------------------------------------|
| `/opt/procmon/`                   | App code (`app.py`) + its dedicated virtualenv         |
| `/var/lib/procmon/`                | JSON data file (`procmon_data.json`)                  |
| `/var/log/procmon/`                | Rotating log files                                    |
| `/etc/procmon/procmon.env`         | Config + secret token (generated once, never overwritten by re-running install) |
| `/etc/systemd/system/procmon.service` | systemd unit (regenerated on every install)        |

On first install, `procmon.env` is seeded with a **freshly generated random secret token**
(`openssl rand -hex 32`, or Python's `secrets` module as a fallback). Re-running
`make install` will not touch this file again, so any edits you make (or the token itself)
persist across redeploys.

---

## Configuration

All configuration is via environment variables, normally set in `/etc/procmon/procmon.env`
(loaded by systemd via `EnvironmentFile=`).

| Variable                      | Default                          | Description |
|--------------------------------|-----------------------------------|--------------|
| `PROCMON_SECRET_TOKEN`         | `CHANGE_ME_IM_NOT_SECURE` (⚠️ insecure) | Bearer token required on every request. `make install` auto-generates a real one. |
| `PROCMON_DATA_FILE`            | `procmon_data.json` (cwd)         | Path to the JSON data file. Set to `/var/lib/procmon/procmon_data.json` by the Makefile install. |
| `PROCMON_LOG_DIR`              | `/var/log/procmon`                | Directory for the rotating log file. |
| `PROCMON_TIMEZONE`             | *(unset → system local time)*     | IANA timezone name (e.g. `America/Los_Angeles`) that governs which calendar day usage is filed under, and therefore when the daily quota resets. See [Timezones](#timezones-and-daily-quota-resets). |
| `PROCMON_POLL_INTERVAL`        | `10`                               | Seconds between watcher loop polls. |
| `PROCMON_KILL_GRACE_SECONDS`   | `5`                                | Seconds to wait after SIGTERM before escalating to SIGKILL. Overridable per-call via `/kill`'s `grace_seconds` query param. |
| `PROCMON_HOST`                 | `0.0.0.0`                          | Bind host for the FastAPI/uvicorn server. |
| `PROCMON_PORT`                 | `8000`                             | Bind port. |
| `PROCMON_SELF_URL`             | `http://127.0.0.1:<PROCMON_PORT>` | Default `machine_url` used for limit rules that don't specify one. |

---

## Endpoints

All endpoints require `Authorization: Bearer <PROCMON_SECRET_TOKEN>` unless noted otherwise.

### `GET /processes`

List a user's running processes, optionally filtered by name/cmdline.

**Query parameters**

| Name       | Type   | Required | Description |
|------------|--------|----------|-------------|
| `username` | string | yes      | Linux username to filter by. 404 if the user doesn't exist. |
| `name`     | string | no       | Case-insensitive substring match against the process name. |
| `cmdline`  | string | no       | Substring match against the full command line. |

**Response**

```json
{
  "user": "alice",
  "total_processes_found": 1,
  "processes": [
    {
      "pid": 12345,
      "name": "ffmpeg",
      "elapsed_seconds": 812,
      "running_time": "13m 32s"
    }
  ]
}
```

---

### `POST /kill`

Terminate a process, gracefully. Sends `SIGTERM` first; if the process hasn't exited within
the grace period, escalates to `SIGKILL`. See [Kill behavior](#kill-behavior-terminate--grace-period--kill).

**Query parameters**

| Name            | Type  | Required | Description |
|-----------------|-------|----------|-------------|
| `username`      | string | yes     | Expected owner of the process. 403 if the PID belongs to someone else (guards against PID reuse between when a caller looked up the PID and when it issues the kill). |
| `proc`          | int    | yes     | PID to terminate. |
| `grace_seconds` | float  | no      | Override the grace period for this call. Defaults to `PROCMON_KILL_GRACE_SECONDS`. |

**Response**

```json
{
  "status": "success",
  "message": "Stopped 12345 (ffmpeg) via terminate.",
  "method": "terminate",
  "grace_period_seconds": 5.0
}
```

`method` is `"terminate"` if `SIGTERM` alone was sufficient, or `"kill"` if `SIGKILL` had to
be used after the grace period expired.

**Errors:** `403` (wrong owner), `404` (no such process), `500` (insufficient privileges).

---

### `POST /limits`

Create or update a daily runtime cap for a user/process (upsert, keyed by
`username` + `process_name` + `machine_url`).

**Request body**

```json
{
  "username": "alice",
  "process_name": "ffmpeg",
  "cmdline_arg": null,
  "machine_url": null,
  "max_seconds": 3600
}
```

| Field          | Type            | Required | Description |
|----------------|-----------------|----------|-------------|
| `username`     | string          | yes      | Linux username the rule applies to. |
| `process_name` | string          | yes      | Process name to match (case-insensitive). |
| `cmdline_arg`  | string \| null  | no       | Optional substring filter against the process's command line. |
| `machine_url`  | string \| null  | no       | Machine to monitor. Defaults to this instance (`PROCMON_SELF_URL`). |
| `max_seconds`  | int             | yes      | Daily cap, in seconds. Must be > 0. |

Note: rules no longer include a per-rule `api_token` field — the watcher authenticates to
`machine_url` using this instance's own `PROCMON_SECRET_TOKEN`, passed via the
`Authorization` header, same as every other request.

**Response**

```json
{
  "status": "applied",
  "message": "Daily cap of 3600s set for 'ffmpeg' on http://127.0.0.1:8000"
}
```

**Errors:** `400` if `max_seconds <= 0`.

---

### `GET /limits`

List all currently registered limit rules.

**Response**

```json
{
  "tracked_rules_count": 1,
  "rules": [
    {
      "rule_key": "127.0.0.1:8000::alice::ffmpeg",
      "username": "alice",
      "process_name": "ffmpeg",
      "cmdline_arg": null,
      "machine_url": "http://127.0.0.1:8000",
      "max_seconds": 3600
    }
  ]
}
```

---

### `GET /history`

Returns recorded usage records (most recently updated first, capped at 100), optionally
filtered. Each record is a **per-day aggregate** for a given user/process/machine — not a
raw per-poll-tick log — so the file stays small over time regardless of how long a process
has been running.

**Query parameters**

| Name           | Type   | Required | Description |
|----------------|--------|----------|--------------|
| `username`     | string | no       | Filter by exact username match. |
| `process_name` | string | no       | Case-insensitive substring match. |

**Response**

```json
{
  "history": [
    {
      "date": "2026-07-03",
      "username": "alice",
      "process_name": "ffmpeg",
      "machine_url": "http://127.0.0.1:8000",
      "total_seconds": 3612,
      "was_killed": true,
      "last_pid": 12345,
      "updated_at": "2026-07-03T17:56:17.579904-07:00"
    }
  ]
}
```

---

### `GET /usage/today`

Cumulative time consumed **today** (per the timezone in effect — see
[Timezones](#timezones-and-daily-quota-resets)), optionally filtered. With no filters,
returns the grand total across every tracked process for the current day.

**Query parameters**

| Name           | Type   | Required | Description |
|----------------|--------|----------|--------------|
| `username`     | string | no       | Filter by exact username match. |
| `process_name` | string | no       | Case-insensitive substring match. |
| `machine_url`  | string | no       | Filter by exact monitored machine URL. |

**Response**

```json
{
  "date": "2026-07-03",
  "total_seconds": 3612,
  "total_time": "1h 12s",
  "breakdown": [
    {
      "date": "2026-07-03",
      "username": "alice",
      "process_name": "ffmpeg",
      "machine_url": "http://127.0.0.1:8000",
      "total_seconds": 3612,
      "was_killed": true,
      "last_pid": 12345,
      "updated_at": "2026-07-03T17:56:17.579904-07:00"
    }
  ]
}
```

---

## Data storage

Everything is persisted to a single JSON file (`PROCMON_DATA_FILE`, default
`/var/lib/procmon/procmon_data.json` when installed via the Makefile). Writes are atomic
(written to a `.tmp` file, then `os.replace()`'d into place) and guarded by an `asyncio.Lock`
so the background watcher and incoming requests never race each other.

Structure:

```json
{
  "limits": {
    "<machine_url>::<username>::<process_name>": { "...": "see POST /limits" }
  },
  "usage": {
    "<date>::<machine_url>::<username>::<process_name>": { "...": "see GET /history" }
  }
}
```

`usage` is keyed per **day**, so the file grows with the number of distinct
user/process/machine combinations tracked per day — not with elapsed time or poll count.

---

## Logging

Logging goes through Python's `logging` module (not bare `print()`), so every line is
timestamped and leveled.

- **Format:** `%Y-%m-%d %H:%M:%S %z LEVEL [procmon] message`
- **Destinations:**
  - stdout/stderr — visible via `journalctl -u procmon -f` when run under systemd
  - `PROCMON_LOG_DIR/procmon.log` (default `/var/log/procmon/procmon.log`) — a
    `RotatingFileHandler` capped at 10 MB per file with 5 backups, so the log can't grow
    without bound
- If the log directory can't be created/written to, the app logs a warning and continues
  with stdout-only logging rather than failing to start.

---

## Kill behavior (terminate → grace period → kill)

`POST /kill` (and therefore the watcher, which calls it) never sends `SIGKILL` immediately:

1. Sends `SIGTERM` (`terminate()`), giving the process a chance to exit cleanly.
2. Waits up to `grace_seconds` (default `PROCMON_KILL_GRACE_SECONDS`, 5s).
3. If it's still running, logs a warning and escalates to `SIGKILL`, then waits up to 3 more
   seconds to confirm it actually died.

Because this can take up to `grace_period + 3` seconds, the shared `httpx` client used by
the watcher has a correspondingly longer read timeout so it doesn't time out waiting for a
kill to resolve.

---

## Timezones and daily quota resets

Two different timestamp concerns are handled deliberately differently:

- **Which calendar day a usage record belongs to** (and therefore when the daily quota
  resets) uses **local time** — either the system's local timezone, or an explicit IANA
  zone via `PROCMON_TIMEZONE` (e.g. `America/Los_Angeles`). This matters because using UTC
  here would cause the "day" to roll over hours before local midnight for any timezone
  behind UTC, resetting quotas early.
- **`updated_at`** on each usage record is stamped using that same local time (still fully
  timezone-aware — it carries a UTC offset, e.g. `...-07:00`), so it stays consistent with
  the `date` field it's stored next to rather than disagreeing with it.

Set `PROCMON_TIMEZONE` explicitly if the server's system timezone doesn't match the
timezone you actually want daily quotas measured in.

---

## Service management

Once installed via `sudo make install`:

```bash
make start / stop / restart
make status          # systemctl status procmon
make logs             # journalctl -u procmon -f
make enable / disable # systemd boot-time autostart
```

The systemd unit runs as root by default (see [Security notes](#security-notes)), restarts
automatically on failure, and only grants filesystem write access to the data and log
directories.

---

## Security notes

- Every endpoint requires a valid Bearer token; there is no unauthenticated endpoint.
- `POST /kill` additionally checks that the PID's current owner matches the `username` you
  passed, which guards against a PID being reused by a different user's process between
  when it was looked up and when the kill is issued.
- The service runs as **root** by default because it needs visibility into, and kill rights
  over, processes belonging to any Linux user — this is inherent to what it does, not
  incidental. If you override `SERVICE_USER`/`SERVICE_GROUP` in the Makefile to run as a
  non-root user, be aware that `/processes` and `/kill` will then only work for processes
  visible to/owned by that user.
- `/etc/procmon/procmon.env` (containing the secret token) is written with mode `600`,
  owned by the service user — keep it that way.
