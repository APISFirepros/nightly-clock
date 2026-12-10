"""Nightly clock: starts phases of a private relay workflow at fixed Eastern times.

GitHub's schedule: crons run hours late, so this repo keeps time with environment
WAIT TIMERS instead (free on public repos; no runner minutes while waiting):
each clock run waits on clock-wait-240 / clock-wait-60 / clock-wait-10, starts any
phase that is due, then dispatches the next clock run with the longest wait that
doesn't overshoot the next phase.

Phases (Eastern): caches 11:00 PM, reports 4:00 AM, morning 7:00 AM. Each starts
once: a phase already started since its start time is skipped.

Env: TARGET_TOKEN (secret: fine-grained PAT, Actions read/write on the target repo),
     TARGET_REPO, TARGET_WORKFLOW, SELF_TOKEN (GITHUB_TOKEN), GITHUB_REPOSITORY,
     WAIT_ENV, TICKED_AT, MODE (clock | keepalive)
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
WAITS = {"clock-wait-240": 240, "clock-wait-60": 60, "clock-wait-10": 10}
# phase: (start hour, start minute, minutes after start it may still begin)
PHASE_AT = {"caches": (23, 0, 180), "reports": (4, 0, 150), "morning": (7, 0, 75)}
SELF = os.environ.get("GITHUB_REPOSITORY", "")
TARGET = os.environ.get("TARGET_REPO", "")
TARGET_WF = os.environ.get("TARGET_WORKFLOW", "")


def api(repo, token, method, path, body=None):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "nightly-clock"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code >= 500 and attempt < 4:
                time.sleep(15 * (attempt + 1)); continue
            raise RuntimeError(f"{method} {path.split('?')[0]}: HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError):
            if attempt < 4:
                time.sleep(15 * (attempt + 1)); continue
            raise


def self_api(method, path, body=None):
    return api(SELF, os.environ["SELF_TOKEN"], method, path, body)


def target_api(method, path, body=None):
    return api(TARGET, os.environ["TARGET_TOKEN"], method, path, body)


def phase_start(phase, now):
    h, m, _ = PHASE_AT[phase]
    start = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return start if start <= now else start - dt.timedelta(days=1)


def next_wait(now):
    until = min((phase_start(p, now) + dt.timedelta(days=1) - now).total_seconds() / 60 for p in PHASE_AT)
    fits = [e for e, mins in sorted(WAITS.items(), key=lambda kv: -kv[1]) if mins <= until]
    return fits[0] if fits else "clock-wait-10"


def queue_next(now):
    nxt = next_wait(now)
    self_api("POST", "/actions/workflows/clock.yml/dispatches",
             {"ref": "main", "inputs": {"wait_env": nxt, "ticked_at": f"{time.time():.0f}"}})
    print(f"Next tick queued on {nxt} ({WAITS[nxt]} min).")


def clock():
    now = dt.datetime.now(ET)
    wait_env, ticked = os.environ.get("WAIT_ENV", ""), os.environ.get("TICKED_AT", "").strip()
    if ticked and wait_env in WAITS:
        waited = (time.time() - float(ticked)) / 60
        if waited < WAITS[wait_env] * 0.8:
            print(f"::error::Started after {waited:.0f} min but {wait_env} should wait {WAITS[wait_env]} "
                  f"min: its wait timer is missing. Stopping (not re-queuing). Fix it, then run Clock manually.")
            return 1
    print(f"Tick {now:%a %m/%d %I:%M %p} ET")
    failed = False
    try:
        for phase, (_h, _m, grace) in PHASE_AT.items():
            start = phase_start(phase, now)
            if (now - start).total_seconds() / 60 > grace:
                continue
            q = "per_page=50&event=workflow_dispatch&created=%3E%3D" + \
                start.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            runs = target_api("GET", f"/actions/workflows/{TARGET_WF}/runs?{q}")["workflow_runs"]
            if any(r.get("display_title", "").endswith(f"· {phase}") for r in runs):
                print(f"  {phase}: already started — skip")
                continue
            target_api("POST", f"/actions/workflows/{TARGET_WF}/dispatches",
                       {"ref": "main", "inputs": {"phase": phase, "dry_run": "false"}})
            print(f"  ▶ {phase}: started (due {start:%I:%M %p} ET)")
    except Exception as e:  # never let a target error break the chain
        print(f"::error::{e}")
        failed = True
    queue_next(now)
    return 1 if failed else 0


def keepalive():
    alive = [r for st in ("queued", "waiting", "pending", "in_progress")
             for r in self_api("GET", f"/actions/workflows/clock.yml/runs?per_page=20&status={st}")["workflow_runs"]
             if r["id"] != int(os.environ.get("GITHUB_RUN_ID", "0"))]
    if alive:
        print(f"Clock alive ({len(alive)} pending/running).")
        return 0
    print("::warning::No clock run pending — restarting it.")
    self_api("POST", "/actions/workflows/clock.yml/dispatches", {"ref": "main", "inputs": {}})
    return 0


if __name__ == "__main__":
    sys.exit(keepalive() if os.environ.get("MODE") == "keepalive" else clock())
