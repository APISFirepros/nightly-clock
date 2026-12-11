"""Runs one nightly phase against the target repo's workflows.

WHICH workflows run, in what order and on which days comes from the target repo
itself: one `# nightly: ...` comment line in each of its workflow files (grammar in
parse_tag below; the target repo documents it). Read fresh every phase, so a new
workflow only needs its tag. If the files can't be read (token without Contents:
read), the private variable RELAY_PLAN (same tags as JSON) is used instead.
Nothing about the target's workflows is in this public repo, and logs show item
numbers and counts only, never workflow names.

Phases: caches (parallel group + one-at-a-time group, then wait for chained
children), reports (wait for caches, then one at a time), morning (each item not
before its UTC time). Anything that already has a run inside the phase window is
skipped, so a phase is safe to re-run.

Env: PHASE, TARGET_TOKEN, TARGET_REPO, RELAY_PLAN, DRY_RUN
"""
import datetime as dt
import http.client
import json
import re
from zoneinfo import ZoneInfo
import os
import sys
import time
import urllib.error
import urllib.request

POLL = 30
# How far back a run counts as "already ran" (caches/morning), and how far back the
# reports phase looks for tonight's cache runs. A REPORT only counts as already ran if
# it started AFTER tonight's caches finished — GitHub's own late crons often fire a
# report in the evening, before the caches, which must not satisfy the 4 AM run.
WINDOW_HOURS = {"caches": 1, "reports": 6, "morning": 1}   # reports: see main()
PHASES = {"cache", "report", "morning", "chained", "off"}
DAYS = {"daily", "weekdays", "mon", "sun", "dom1", "dom2"}
TAG = re.compile(r"^#\s*nightly:\s*(.*?)\s*$", re.M)
ET = ZoneInfo("America/New_York")
PLAN = {}           # built in main()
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


def parse_tag(text):
    found = TAG.findall(text)
    if len(found) != 1:
        raise ValueError("missing or duplicate tag")
    words = found[0].split()
    if not words or words[0] not in PHASES:
        raise ValueError("bad phase")
    tag = {"phase": words[0], "intacct": False, "order": 0, "days": "daily", "at": ""}
    for w in words[1:]:
        if w == "intacct" and tag["phase"] == "cache":
            tag["intacct"] = True
        elif w.startswith("order=") and w[6:].isdigit():
            tag["order"] = int(w[6:])
        elif w.startswith("days=") and w[5:] in DAYS:
            tag["days"] = w[5:]
        elif w.startswith("at=") and re.fullmatch(r"\d{2}:\d{2}", w[3:]) and tag["phase"] == "morning":
            tag["at"] = w[3:]
        else:
            raise ValueError("bad word")
    if tag["phase"] == "morning" and not tag["at"]:
        raise ValueError("morning without at=")
    return tag


def read_tags():
    """{workflow file: tag} from the target repo's workflow files; (tags, n_bad)."""
    files = [f["name"] for f in api("GET", "/contents/.github/workflows")
             if f["name"].endswith((".yml", ".yaml"))]
    tags, bad = {}, 0
    for name in files:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{REPO}/contents/.github/workflows/{name}",
            headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github.raw",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "nightly-clock"})
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    text = r.read().decode("utf-8", errors="replace")
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
                if attempt == 4:
                    raise RuntimeError("GET request failed: workflow file") from None
                time.sleep(10 * (attempt + 1))
        try:
            tags[name] = parse_tag(text)
        except ValueError:
            bad += 1
    return tags, bad


def build_plan(tags):
    by = lambda ph: sorted(((f, t) for f, t in tags.items() if t["phase"] == ph),
                           key=lambda ft: (ft[1]["order"], ft[1]["at"], ft[0]))
    caches = by("cache")
    return {"cache_parallel": [(f, t["days"]) for f, t in caches if not t["intacct"]],
            "cache_intacct": [(f, t["days"]) for f, t in caches if t["intacct"]],
            "reports": [(f, t["days"]) for f, t in by("report")],
            "morning": [(f, t["days"], t["at"]) for f, t in by("morning")],
            "children": [f for f, _t in by("chained")]}


def load_plan():
    try:
        tags, bad = read_tags()
        source = f"tags in {len(tags)} workflow files"
    except RuntimeError as e:
        tags, bad = json.loads(os.environ.get("RELAY_PLAN") or "{}").get("workflows", {}), 0
        source = f"FALLBACK RELAY_PLAN variable ({e}; give the token Contents: read)"
        print(f"::warning::Could not read the target's workflow files — using {source}")
    if bad:
        print(f"::warning::{bad} target workflow file(s) have a missing or invalid `# nightly:` tag "
              f"and are skipped — run scripts/check_nightly_tags.py in the target repo.")
    PLAN.update(build_plan(tags))
    print(f"Plan from {source}: {len(PLAN['cache_parallel'])} parallel + {len(PLAN['cache_intacct'])} "
          f"one-at-a-time caches, {len(PLAN['reports'])} reports, {len(PLAN['morning'])} morning, "
          f"{len(PLAN['children'])} chained ({bad} untagged/invalid)", flush=True)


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


def _ts(iso):
    return dt.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def phase_reports(now, since):
    today = now.date()
    print("Waiting for the caches to finish ...", flush=True)
    done_at = since
    for wf, rule in PLAN["cache_parallel"] + PLAN["cache_intacct"]:
        if not due(rule, today):
            continue
        r = wait_for(wf, since, 120, appear=False)
        if r is None:
            rows.append((label(wf), "cache never ran", "MISSING"))
            print(f"  ⚠ cache {label(wf)} has no run in this window", flush=True)
        else:
            done_at = max(done_at, _ts(r["updated_at"]))
    for wf in PLAN["children"]:
        r = wait_for(wf, since, 60, appear=False)
        if r is not None:
            done_at = max(done_at, _ts(r["updated_at"]))
    print(f"Caches finished {done_at:%m/%d %H:%M} UTC — reports run unless one already "
          f"started after that.", flush=True)
    for wf, rule in PLAN["reports"]:
        if due(rule, today):
            run_one(wf, done_at, 90)


def phase_morning(now, since):
    today = now.date()
    for wf, rule, hhmm in PLAN["morning"]:
        if not due(rule, today):
            continue
        h, m = map(int, hhmm.split(":"))       # ET
        at = now.astimezone(ET).replace(hour=h, minute=m, second=0, microsecond=0)
        while (t := dt.datetime.now(dt.timezone.utc)) < at and not DRY:
            time.sleep(min(60, (at - t).total_seconds()))
        run_one(wf, since, 90)


def main():
    phase = os.environ.get("PHASE", "").strip()
    if phase not in WINDOW_HOURS:
        print("::error::Unknown phase."); return 2
    if not TOKEN or not REPO:
        print("::error::TARGET_TOKEN secret or TARGET_REPO variable missing."); return 1
    now = dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(hours=WINDOW_HOURS[phase])
    if phase == "reports":
        # Look back to the most recent caches start (10:30 PM ET), so a daytime manual
        # run finds last night's caches instead of reporting them missing.
        et = now.astimezone(ET)
        start = et.replace(hour=22, minute=30, second=0, microsecond=0)
        if start > et:
            start -= dt.timedelta(days=1)
        since = start.astimezone(dt.timezone.utc)
    print(f"Phase {phase}{' (DRY RUN)' if DRY else ''} — {now:%a %m/%d %H:%M} UTC", flush=True)
    api("GET", "/actions/workflows?per_page=1")   # token check
    load_plan()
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
