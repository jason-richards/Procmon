"""
Merged Process Monitor + Daily Watcher Service
------------------------------------------------
Combines the functionality of the original app.py (process listing / killing)
and watcher_proc.py (daily time-limit enforcement + history) into a single
FastAPI application. Persistence has been switched from SQLite to a plain
JSON file.

Run with:
    PROCMON_SECRET_TOKEN=some-secret python procmon_service.py
"""

import os
import time
import json
import pwd
import asyncio
import logging
from logging.handlers import RotatingFileHandler
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Depends, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
import psutil
import httpx

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
API_SECRET_TOKEN = os.getenv("PROCMON_SECRET_TOKEN", "CHANGE_ME_IM_NOT_SECURE")
DATA_FILE = os.getenv("PROCMON_DATA_FILE", "procmon_data.json")
POLL_INTERVAL_SECONDS = int(os.getenv("PROCMON_POLL_INTERVAL", "10"))
HOST = os.getenv("PROCMON_HOST", "0.0.0.0")
PORT = int(os.getenv("PROCMON_PORT", "8000"))

# How long to wait after a graceful SIGTERM before escalating to SIGKILL.
KILL_GRACE_PERIOD_SECONDS = float(os.getenv("PROCMON_KILL_GRACE_SECONDS", "5"))

# Since the monitor and watcher now live in the same process, a rule no
# longer has to specify a remote machine -- it defaults to this instance.
# Still overridable per-rule for monitoring other machines.
DEFAULT_MACHINE_URL = os.getenv("PROCMON_SELF_URL", f"http://127.0.0.1:{PORT}")

# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------
LOG_DIR = os.getenv("PROCMON_LOG_DIR", "/var/log/procmon")
LOG_FILE = os.path.join(LOG_DIR, "procmon.log")


def _configure_logging() -> logging.Logger:
    log = logging.getLogger("procmon")
    log.setLevel(logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S %z",
    )

    # Always log to stdout/stderr too, so it still shows up under
    # `journalctl -u procmon` when run via systemd.
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    log.addHandler(stream_handler)

    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        # Rotating so the log file doesn't grow without bound, mirroring the
        # same concern that drove the JSON data file to use bounded/
        # aggregated storage.
        file_handler = RotatingFileHandler(
            LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5
        )
        file_handler.setFormatter(formatter)
        log.addHandler(file_handler)
    except OSError as exc:
        log.warning("Could not open log file %s (%s); logging to stdout only.", LOG_FILE, exc)

    return log


logger = _configure_logging()

if API_SECRET_TOKEN == "CHANGE_ME_IM_NOT_SECURE":
    logger.warning("PROCMON_SECRET_TOKEN is not set. Using an insecure default token.")

security = HTTPBearer()
http_client = httpx.AsyncClient(timeout=httpx.Timeout(5.0, read=KILL_GRACE_PERIOD_SECONDS + 10.0))


# A single asyncio.Lock guards read-modify-write access to the JSON file so
# the background watcher loop and incoming requests don't race each other.
_data_lock = asyncio.Lock()


# --------------------------------------------------------------------------
# JSON "database" helpers
# --------------------------------------------------------------------------
def _default_data() -> dict:
    return {"limits": {}, "usage": {}}


def _load_data() -> dict:
    if not os.path.exists(DATA_FILE):
        return _default_data()
    try:
        with open(DATA_FILE, "r") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return _default_data()
    data.setdefault("limits", {})
    data.setdefault("usage", {})
    return data


def _save_data(data: dict) -> None:
    tmp_path = f"{DATA_FILE}.tmp"
    with open(tmp_path, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, DATA_FILE)  # atomic on POSIX


def init_db() -> None:
    if not os.path.exists(DATA_FILE):
        _save_data(_default_data())


# Which calendar day a usage record belongs to (and therefore when the daily
# quota resets) is a local-time concept, not a UTC one. Using UTC here was a
# bug: for any timezone behind UTC, UTC's date rolls over to "tomorrow" while
# it's still today locally, so the app would appear to reset usage hours
# before the actual local day ended.
#
# Defaults to the system's local timezone. Override explicitly with an IANA
# name (e.g. "America/Los_Angeles") via PROCMON_TIMEZONE if the server's
# system timezone doesn't match the timezone you want quotas measured in.
TIMEZONE_NAME = os.getenv("PROCMON_TIMEZONE")
_LOCAL_TZ = None
if TIMEZONE_NAME:
    try:
        from zoneinfo import ZoneInfo
        _LOCAL_TZ = ZoneInfo(TIMEZONE_NAME)
    except Exception as exc:  # noqa: BLE001 - zoneinfo import or bad tz name
        logger.warning(
            "Invalid PROCMON_TIMEZONE '%s' (%s); falling back to system local time.",
            TIMEZONE_NAME, exc,
        )
        _LOCAL_TZ = None


def local_today_iso() -> str:
    if _LOCAL_TZ is not None:
        return datetime.now(_LOCAL_TZ).date().isoformat()
    # No PROCMON_TIMEZONE configured (or it was invalid): fall back to
    # whatever timezone the host OS is set to.
    return datetime.now().astimezone().date().isoformat()


def local_now() -> datetime:
    """Current time in the same timezone used for day-bucketing (see
    local_today_iso). Still fully timezone-aware (carries a UTC offset in
    its isoformat() output), just expressed in local wall-clock terms so it
    reads consistently alongside the 'date' field it's stored next to."""
    if _LOCAL_TZ is not None:
        return datetime.now(_LOCAL_TZ)
    return datetime.now().astimezone()


def get_rule_key(username: str, process_name: str, machine_url: str) -> str:
    return f"{machine_url.strip('/')}::{username}::{process_name.lower()}"


async def load_all_rules() -> list:
    async with _data_lock:
        data = _load_data()
        return list(data["limits"].values())


async def upsert_rule(rule: "ProcessLimitRule") -> None:
    machine_url = rule.machine_url or DEFAULT_MACHINE_URL
    key = get_rule_key(rule.username, rule.process_name, machine_url)
    async with _data_lock:
        data = _load_data()
        data["limits"][key] = {
            "rule_key": key,
            "username": rule.username,
            "process_name": rule.process_name,
            "cmdline_arg": rule.cmdline_arg,
            "machine_url": machine_url,
            "max_seconds": rule.max_seconds,
        }
        _save_data(data)


def get_usage_key(username: str, process_name: str, machine_url: str, day: str) -> str:
    return f"{day}::{machine_url.strip('/')}::{username}::{process_name.lower()}"


async def increment_daily_usage(
    username: str, process_name: str, pid: int, machine_url: str, seconds: int, was_killed: bool
) -> None:
    """Accumulates elapsed time into a single per-day record (one row per
    user/process/machine/day) instead of appending a brand new row on every
    poll tick. Keeps the JSON file's size bounded by the number of distinct
    tracked processes per day rather than by elapsed wall-clock time."""
    if seconds <= 0 and not was_killed:
        return

    today_iso = local_today_iso()
    key = get_usage_key(username, process_name, machine_url, today_iso)
    async with _data_lock:
        data = _load_data()
        entry = data["usage"].get(key)
        if entry is None:
            entry = {
                "date": today_iso,
                "username": username,
                "process_name": process_name,
                "machine_url": machine_url,
                "total_seconds": 0,
                "was_killed": False,
                "last_pid": pid,
            }
        entry["total_seconds"] += max(seconds, 0)
        entry["was_killed"] = entry["was_killed"] or bool(was_killed)
        entry["last_pid"] = pid
        entry["updated_at"] = local_now().isoformat()
        data["usage"][key] = entry
        _save_data(data)


async def get_historical_seconds_today(username: str, process_name: str, machine_url: str) -> int:
    today_iso = local_today_iso()
    key = get_usage_key(username, process_name, machine_url, today_iso)
    async with _data_lock:
        data = _load_data()
    entry = data["usage"].get(key)
    return entry["total_seconds"] if entry else 0


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
def verify_token(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Validates the incoming token against our secure environment variable."""
    if credentials.credentials != API_SECRET_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API Token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return credentials.credentials


# --------------------------------------------------------------------------
# Misc helpers
# --------------------------------------------------------------------------
def get_human_duration(seconds: float) -> str:
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)


class ProcessLimitRule(BaseModel):
    username: str
    process_name: str
    cmdline_arg: Optional[str] = None  # Optional binary/executable path filter
    machine_url: Optional[str] = None  # Defaults to this instance (DEFAULT_MACHINE_URL)
    max_seconds: int


# --------------------------------------------------------------------------
# Background watcher loop
# --------------------------------------------------------------------------
async def enforce_daily_limits_loop():
    live_tracking_state = {}

    while True:
        try:
            active_rules = await load_all_rules()
            current_active_pids = set()

            for rule in active_rules:
                url = f"{rule['machine_url']}/processes"
                # Rules no longer carry their own api_token; the watcher
                # authenticates using this service's own secret token,
                # passed via the Authorization header on every call.
                headers = {"Authorization": f"Bearer {API_SECRET_TOKEN}"}

                # Build params dynamically. NOTE: /processes expects "cmdline",
                # not "cmdline_arg" -- fixed here (was a bug in the original).
                params = {"username": rule["username"], "name": rule["process_name"]}
                if rule.get("cmdline_arg"):
                    params["cmdline"] = rule["cmdline_arg"]

                try:
                    response = await http_client.get(url, headers=headers, params=params)
                    if response.status_code != 200:
                        continue

                    data = response.json()
                    processes_found = data.get("processes", [])
                    historical_seconds_today = await get_historical_seconds_today(
                        rule["username"], rule["process_name"], rule["machine_url"]
                    )

                    for proc in processes_found:
                        pid = proc["pid"]
                        current_active_pids.add(pid)

                        last_seen_elapsed = live_tracking_state.get(pid, 0)
                        new_delta = proc["elapsed_seconds"] - last_seen_elapsed
                        if new_delta < 0:
                            new_delta = proc["elapsed_seconds"]

                        total_consumed_today = historical_seconds_today + proc["elapsed_seconds"]
                        live_tracking_state[pid] = proc["elapsed_seconds"]

                        if total_consumed_today >= rule["max_seconds"]:
                            # Persist first. The kill sequence (SIGTERM, wait
                            # up to the grace period, then SIGKILL) can take
                            # several seconds, or the request/service itself
                            # could fail or restart mid-flight. Writing the
                            # consumed time now guarantees the daily total
                            # already reflects the cap being hit, so a crash
                            # or restart can't erase that fact and let this
                            # process (or a relaunch of it) rack up extra,
                            # unaccounted runtime before being caught again.
                            if new_delta > 0:
                                await increment_daily_usage(
                                    rule["username"], proc["name"], pid, rule["machine_url"],
                                    new_delta, was_killed=True
                                )

                            kill_url = f"{rule['machine_url']}/kill"
                            kill_params = {"username": rule["username"], "proc": pid}
                            kill_res = await http_client.post(kill_url, headers=headers, params=kill_params)
                            if kill_res.status_code == 200:
                                live_tracking_state.pop(pid, None)
                            else:
                                logger.error(
                                    "Kill request for PID %s (%s/%s) returned status %s; will retry next cycle.",
                                    pid, rule["username"], proc["name"], kill_res.status_code,
                                )
                        else:
                            if new_delta > 0:
                                await increment_daily_usage(
                                    rule["username"], proc["name"], pid, rule["machine_url"],
                                    new_delta, was_killed=False
                                )

                except httpx.RequestError as net_err:
                    logger.error("Connection failed to %s: %s", rule['machine_url'], net_err)

            dead_pids = set(live_tracking_state.keys()) - current_active_pids
            for dead_pid in dead_pids:
                live_tracking_state.pop(dead_pid, None)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.critical("Unhandled exception in watcher loop: %s", e, exc_info=True)

        await asyncio.sleep(POLL_INTERVAL_SECONDS)


# --------------------------------------------------------------------------
# App setup
# --------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    logger.info("Merged Process Monitor + Watcher service initialized.")
    watcher_task = asyncio.create_task(enforce_daily_limits_loop())
    yield
    watcher_task.cancel()
    try:
        await watcher_task
    except asyncio.CancelledError:
        pass
    await http_client.aclose()


app = FastAPI(title="Secure Linux Process Monitor + Daily Watcher Service", lifespan=lifespan)


# --------------------------------------------------------------------------
# Process monitor endpoints (from app.py)
# --------------------------------------------------------------------------
@app.get("/processes", dependencies=[Depends(verify_token)])
def get_user_processes(
    username: str = Query(..., description="The Linux username to filter by"),
    name: str = Query(None, description="Optional string to filter process names by"),
    cmdline: str = Query(None, description="Optional string to filter command line by"),
):
    try:
        pwd.getpwnam(username)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"User '{username}' not found.")

    process_list = []
    current_time = time.time()

    for proc in psutil.process_iter(["pid", "name", "username", "create_time", "cmdline"]):
        try:
            if proc.info["username"] == username:
                proc_name = proc.info["name"] or ""
                if name and name.lower() not in proc_name.lower():
                    continue

                proc_cmdline = " ".join(proc.info["cmdline"] or [])
                if cmdline and cmdline not in proc_cmdline:
                    continue

                elapsed_seconds = current_time - proc.info["create_time"]
                process_list.append({
                    "pid": proc.info["pid"],
                    "name": proc_name,
                    "elapsed_seconds": int(elapsed_seconds),
                    "running_time": get_human_duration(elapsed_seconds),
                })
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    return {"user": username, "total_processes_found": len(process_list), "processes": process_list}


@app.post("/kill", dependencies=[Depends(verify_token)])
def kill_process(
    username: str = Query(..., description="The owner of the process"),
    proc: int = Query(..., description="The Process ID (PID) to terminate"),
    grace_seconds: float = Query(
        None,
        description="Seconds to wait for a graceful exit after SIGTERM before "
                     "escalating to SIGKILL. Defaults to PROCMON_KILL_GRACE_SECONDS.",
    ),
):
    grace_period = KILL_GRACE_PERIOD_SECONDS if grace_seconds is None else grace_seconds

    try:
        target_proc = psutil.Process(proc)
        if target_proc.username() != username:
            raise HTTPException(
                status_code=403,
                detail=f"Permission denied. Process belongs to {target_proc.username()}.",
            )

        proc_name = target_proc.name()

        # Step 1: ask nicely (SIGTERM) and give the process a chance to exit
        # cleanly on its own.
        target_proc.terminate()
        method = "terminate"
        try:
            target_proc.wait(timeout=grace_period)
        except psutil.TimeoutExpired:
            # Step 2: it ignored SIGTERM within the grace period -- escalate
            # to SIGKILL, which the OS can't ignore.
            if target_proc.is_running():
                logger.warning(
                    "PID %s (%s) still alive after %.1fs grace period, escalating to SIGKILL.",
                    proc, proc_name, grace_period,
                )
                target_proc.kill()
                method = "kill"
                try:
                    target_proc.wait(timeout=3)
                except psutil.TimeoutExpired:
                    pass

        return {
            "status": "success",
            "message": f"Stopped {proc} ({proc_name}) via {method}.",
            "method": method,
            "grace_period_seconds": grace_period,
        }

    except psutil.NoSuchProcess:
        raise HTTPException(status_code=404, detail=f"Process ID {proc} does not exist.")
    except psutil.AccessDenied:
        raise HTTPException(status_code=500, detail="Insufficient system privileges.")


# --------------------------------------------------------------------------
# Watcher / limits endpoints (from watcher_proc.py)
# --------------------------------------------------------------------------
@app.post("/limits", dependencies=[Depends(verify_token)])
async def set_process_limit(rule: ProcessLimitRule):
    if rule.max_seconds <= 0:
        raise HTTPException(status_code=400, detail="Time threshold must be greater than 0 seconds.")
    await upsert_rule(rule)
    resolved_url = rule.machine_url or DEFAULT_MACHINE_URL
    return {
        "status": "applied",
        "message": f"Daily cap of {rule.max_seconds}s set for '{rule.process_name}' on {resolved_url}"
                    + (f" (cmdline filter: '{rule.cmdline_arg}')" if rule.cmdline_arg else ""),
    }


@app.get("/limits", dependencies=[Depends(verify_token)])
async def list_active_limits():
    rules = await load_all_rules()
    return {"tracked_rules_count": len(rules), "rules": rules}


@app.get("/history", dependencies=[Depends(verify_token)])
async def get_process_history(
    username: Optional[str] = Query(None),
    process_name: Optional[str] = Query(None),
):
    async with _data_lock:
        data = _load_data()
    records = list(data["usage"].values())
    if username:
        records = [r for r in records if r["username"] == username]
    if process_name:
        records = [r for r in records if process_name.lower() in r["process_name"].lower()]
    records = sorted(records, key=lambda r: r["updated_at"], reverse=True)[:100]
    return {"history": records}


@app.get("/usage/today", dependencies=[Depends(verify_token)])
async def get_today_usage(
    username: Optional[str] = Query(None, description="Filter by Linux username"),
    process_name: Optional[str] = Query(None, description="Filter by process name"),
    machine_url: Optional[str] = Query(None, description="Filter by monitored machine URL"),
):
    """Returns the total cumulative time consumed today, optionally filtered
    by username / process_name / machine_url. With no filters, returns the
    grand total across every tracked process for the current day."""
    today_iso = local_today_iso()
    async with _data_lock:
        data = _load_data()

    records = [r for r in data["usage"].values() if r["date"] == today_iso]
    if username:
        records = [r for r in records if r["username"] == username]
    if process_name:
        records = [r for r in records if process_name.lower() in r["process_name"].lower()]
    if machine_url:
        records = [r for r in records if r["machine_url"] == machine_url.strip("/")]

    total_seconds = sum(r["total_seconds"] for r in records)
    return {
        "date": today_iso,
        "total_seconds": total_seconds,
        "total_time": get_human_duration(total_seconds),
        "breakdown": sorted(records, key=lambda r: r["total_seconds"], reverse=True),
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT)
