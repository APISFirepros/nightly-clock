"""Runs one nightly phase against the target repo's workflows.

The plan (which workflows, in what order, on which days) is NOT in this public repo:
it comes from the private repository variable RELAY_PLAN (JSON). Logs show item
numbers and counts only, never workflow names; details are on the target repo's
Actions page.

Phases: caches (parallel group + one-at-a-time group, then wait for chained
children), reports (wait for caches, then one at a time), morning (each item not
before its UTC time). Anything that already has a run inside the phase window is
skipped, so a phase is safe to re-run.

Env: PHASE, TARGET_TOKEN, TARGET_REPO, RELAY_PLAN, DRY_RUN
"""
import datetime as dt
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request

POLL = 30
PLAN = json.loads(os.environ.get("RELAY_PLAN") or "{}")
REPO = os.environ.get("TARGET_REPO", "")
TOKEN = os.environ.get("TARGET_TOKEN", "")
DRY = os.environ.get("DRY_RUN", "false").lower() == "true"
LABEL = {}          # workflow file -> "#n" (log-safe)


def label(wf):
    return LABEL.setdefault(wf, f"#{len(LABEL) + 1}")


def due(rule, today):
    wd = today.weekday()
    return {"daily": True, "weekdays": wd < 5, "mon": wd == 0, "sun": wd == 6,
            "dom1": today.day == 1, "dom2": today.day == 2}[rule]


def api(method, path, body=None):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "nightly-clock"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code >= 500 and attempt < 4:
                time.sleep(10 * (attempt + 1)); continue
            raise RuntimeError(f"{method} request failed: HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
            if attempt < 4:
                time.sleep(10 * (attempt + 1)); continue
            raise RuntimeError(f"{method} request failed: network") from None


def latest(wf, since):
    q = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    rs = api("GET", f"/actions/workflows/{wf}/runs?per_page=20&created=%3E%3D{q}")["workflow_runs"]
    return max(rs, key=lambda r: r["created_at"]) if rs else None


def dispatch(wf):
    if DRY:
        print(f"  [dry run] would start {label(wf)}"); return
    api("POST", f"/actions/workflows/{wf}/dispatches", {"ref": "main"})
    print(f"  ▶ started {label(wf)}", flush=True)


def wait_for(wf, since, minutes, appear=True):
    if DRY:
        return latest(wf, since)
    end, seen_deadline = time.time() + minutes * 60, time.time() + 180
    while time.time() < end:
        r = latest(wf, since)
        if r is None:
            if not appear or time.time() > seen_deadline:
                return None
        elif r["status"] == "completed":
            return r
        time.sleep(POLL)
    print(f"  ⚠ gave up waiting on {label(wf)} after {minutes} min", flush=True)
    return latest(wf, since)


rows = []   # (label, how, result)


def record(wf, how, run):
    res = "no run" if run is None else (run["conclusion"] or run["status"])
    rows.append((label(wf), how, res))
    print(f"  {label(wf)}: {how} → {res}", flush=True)


def how_ran(run):
    return "ran by its own schedule" if run["event"] == "schedule" else f"already ran ({run['event']})"


def run_one(wf, since, minutes):
    r = latest(wf, since)
    if r is not None:
        record(wf, how_ran(r), wait_for(wf, since, minutes, appear=False) or r); return
    dispatch(wf)
    time.sleep(10)
    record(wf, "started by clock", wait_for(wf, since, minutes))


def phase_caches(now, since):
    today, started = now.date(), []
    for wf, rule in PLAN["cache_parallel"]:
        if due(rule, today):
            r = latest(wf, since)
            if r is None:
                dispatch(wf); started.append((wf, "started by clock"))
            else:
                started.append((wf, how_ran(r)))
    time.sleep(10)
    for wf, rule in PLAN["cache_intacct"]:
        if due(rule, today):
            run_one(wf, since, 120)
    for wf, how in started:
        record(wf, how, wait_for(wf, since, 120))
    time.sleep(60)
    for wf in PLAN["children"]:
        r = wait_for(wf, since, 90, appear=False)
        if r is not None:
            record(wf, "chained", r)


def phase_reports(now, since):
    today = now.date()
    print("Waiting for the caches to finish ...", flush=True)
    for wf, rule in PLAN["cache_parallel"] + PLAN["cache_intacct"]:
        if due(rule, today) and wait_for(wf, since, 120, appear=False) is None:
            rows.append((label(wf), "cache never ran", "MISSING"))
            print(f"  ⚠ cache {label(wf)} has no run in this window", flush=True)
    for wf in PLAN["children"]:
        wait_for(wf, since, 60, appear=False)
    for wf, rule in PLAN["reports"]:
        if due(rule, today):
            run_one(wf, since, 90)


def phase_morning(now, since):
    today = now.date()
    for wf, rule, hhmm in PLAN["morning"]:
        if not due(rule, today):
            continue
        h, m = map(int, hhmm.split(":"))
        at = now.replace(hour=h, minute=m, second=0, microsecond=0)
        while (t := dt.datetime.now(dt.timezone.utc)) < at and not DRY:
            time.sleep(min(60, (at - t).total_seconds()))
        run_one(wf, since, 90)


def main():
    phase = os.environ.get("PHASE", "").strip()
    if phase not in PLAN.get("window_hours", {}):
        print("::error::Unknown phase, or RELAY_PLAN variable missing."); return 2
    if not TOKEN or not REPO:
        print("::error::TARGET_TOKEN secret or TARGET_REPO variable missing."); return 1
    now = dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(hours=PLAN["window_hours"][phase])
    print(f"Phase {phase}{' (DRY RUN)' if DRY else ''} — {now:%a %m/%d %H:%M} UTC", flush=True)
    api("GET", "/actions/workflows?per_page=1")   # token check
    {"caches": phase_caches, "reports": phase_reports, "morning": phase_morning}[phase](now, since)
    bad = [r for r in rows if r[2] not in ("success", "skipped")]
    summary = (f"### {phase} — {now:%m/%d/%Y %H:%M} UTC{' (dry run)' if DRY else ''}\n\n"
               f"{len(rows)} item(s), {len(bad)} not successful"
               + ("".join(f"\n- {l}: {how} → {res}" for l, how, res in bad)))
    print("\n" + summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8").write(summary + "\n")
    if bad and not DRY:
        print(f"::error::{len(bad)} item(s) did not succeed — see the target repo's Actions page.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
