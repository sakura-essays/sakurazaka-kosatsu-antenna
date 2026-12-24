"""Read-only external monitor for Sakamichi antenna; no GitHub write capability."""
from __future__ import annotations
import datetime as dt
import json
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.request import Request, urlopen

REPO = "sakura-essays/sakurazaka-kosatsu-antenna"
RAW = f"https://raw.githubusercontent.com/{REPO}/main/"
LIVE = "https://sakura-essays.github.io/sakurazaka-kosatsu-antenna/"
API = f"https://api.github.com/repos/{REPO}/"
ACTIVE = {"queued", "in_progress", "waiting", "requested", "pending"}
VERIFY = "Verify live site matches the release"
UTC = dt.timezone.utc


def moment(value):
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(UTC) if parsed.tzinfo else None
    except (AttributeError, ValueError):
        return None


def elapsed(now, value, *, hours=0, minutes=0):
    parsed = moment(value)
    return parsed is not None and now - parsed >= dt.timedelta(hours=hours, minutes=minutes)


def release(health):
    if not isinstance(health, dict):
        return None
    ids = str(health.get("run_id", "")), str(health.get("run_attempt", ""))
    return ids if all(i.isdigit() and int(i) > 0 for i in ids) else None


def valid(health, now):
    return bool(release(health)) and all(
        moment(health.get(key)) is not None
        and moment(health[key]) <= now + dt.timedelta(minutes=5)
        for key in ("last_rss_success_at", "last_site_generation_success_at")
    )


def proof(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        return None
    steps = [step for job in payload["jobs"] for step in job.get("steps", [])
             if step.get("name") == VERIFY]
    if len(steps) != 1:
        return None
    step = steps[0]
    return {k: step.get(k) for k in ("conclusion", "status", "completed_at")}


def evaluate(now, saved, live, request, runs, proofs):
    """Return evidence and a proposed incident; never execute a recovery."""
    sv, lv = valid(saved, now), valid(live, now)
    a, b = release(saved), release(live)
    sp, lp = proofs.get(a), proofs.get(b)
    active = None if runs is None else [
        {"id": row.get("id"), "status": row.get("status")}
        for row in runs if row.get("path", "").split("@")[0] == ".github/workflows/update.yml"
        and row.get("status") in ACTIVE
    ]
    matching = sv and lv and saved == live
    stale_main = sv and elapsed(now, saved["last_rss_success_at"], hours=4)
    stale_public = lv and elapsed(now, live["last_rss_success_at"], hours=6)
    old_generation = sv and elapsed(now, saved["last_site_generation_success_at"], minutes=30)
    mismatch = sv and lv and not matching and old_generation
    verification_failed = bool(old_generation and sp and sp["conclusion"] == "failure"
                               and elapsed(now, sp["completed_at"], minutes=30))
    verified = bool(lp and lp["conclusion"] == "success"
                    and moment(lp["completed_at"]) is not None
                    and moment(lp["completed_at"]) <= now + dt.timedelta(minutes=5))
    incident = None
    reason = None
    if stale_main:
        incident = "rss:" + saved["last_rss_success_at"]
        reason = "main RSS stale for at least 4h"
    elif mismatch or verification_failed:
        incident = "pages:" + ":".join(a)
        reason = "publication mismatch" if mismatch else "publication verification failed"

    # Two independent read results, a current run list and a valid recovery
    # request are prerequisites for any automatic write by the caller.
    blockers = []
    if not sv or not lv or active is None or not sp or not lp:
        blockers.append("incomplete evidence")
    elif not (verified or mismatch or verification_failed):
        blockers.append("live verification not established")
    if active:
        blockers.append("workflow active")
    if not isinstance(request, dict) or moment(request.get("requested_at")) is None:
        blockers.append("invalid recovery request")
    else:
        if not elapsed(now, request["requested_at"], hours=4):
            blockers.append("recovery cooldown")
        if incident and incident == request.get("incident_key"):
            blockers.append("incident already requested")
    if stale_public or mismatch or verification_failed:
        severity = "critical"
    elif not sv or not lv or active is None or not matching or not verified:
        severity = "unknown"
    elif stale_main or saved.get("failed_feeds", 0):
        severity = "degraded"
    else:
        severity = "healthy"
    return {
        "checked_at": now.isoformat(), "severity": severity, "main_valid": sv, "live_valid": lv,
        "main_run": a, "live_run": b, "public_matches_main": matching,
        "live_verification": lp, "saved_verification": sp, "active_runs": active,
        "last_rss_success_at": saved.get("last_rss_success_at") if sv else None,
        "live_rss_success_at": live.get("last_rss_success_at") if lv else None,
        "successful_feeds": saved.get("successful_feeds") if sv else None,
        "target_feeds": saved.get("target_feeds") if sv else None,
        "failed_feeds": saved.get("failed_feeds") if sv else None,
        "unavailable_feeds": saved.get("unavailable_feeds") if sv else None,
        "incident_key": incident, "reason": reason,
        "recovery_eligible": bool(incident and not blockers),
        "recovery_blockers": blockers if incident else [],
        "previous_recovery": request,
    }


def get_json(url):
    """GET only, with a fresh query; surface errors instead of guessing."""
    sep = "&" if "?" in url else "?"
    req = Request(url + sep + "health=" + str(time.time_ns()), headers={
        "User-Agent": "Sakamichi-Antenna-Health/1.0", "Cache-Control": "no-cache",
        "Accept": "application/json",
    })
    with urlopen(req, timeout=12) as response:
        return json.load(response)


def snapshot(fetch=get_json):
    errors = {}
    def read(pair):
        key, url = pair
        try:
            return key, fetch(url)
        except (OSError, ValueError) as exc:
            return key, None, f"{type(exc).__name__}: {exc}"
    urls = {
        "saved": RAW + "state/update-health.json",
        "live": LIVE + "data/update-health.json",
        "request": RAW + "ops/rss-recovery.json",
        "runs": API + "actions/runs?branch=main&per_page=30",
    }
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(read, urls.items()))
    data = {}
    for row in rows:
        data[row[0]] = row[1]
        if len(row) > 2:
            errors[row[0]] = row[2]
    proofs = {}
    for ids in {release(data["saved"]), release(data["live"])} - {None}:
        name = ":".join(ids)
        row = read((name, API + f"actions/runs/{ids[0]}/attempts/{ids[1]}/jobs"))
        proofs[ids] = proof(row[1])
        if len(row) > 2:
            errors[name] = row[2]
    raw_runs = data["runs"]
    runs = raw_runs.get("workflow_runs") if isinstance(raw_runs, dict) else None
    if not isinstance(runs, list):
        runs = None
    result = evaluate(dt.datetime.now(UTC), data["saved"], data["live"], data["request"], runs, proofs)
    result["read_errors"] = errors
    return result


def monitor():
    first = snapshot()
    # Retry any actionable, uncertain or mismatched observation with fresh
    # evidence before recommending recovery; a transient first failure is not an incident.
    if first["severity"] in ("critical", "unknown") or first["incident_key"] or first["read_errors"]:
        time.sleep(3)
        second = snapshot()
        if (first["incident_key"] != second["incident_key"]
                or not first["recovery_eligible"] or not second["recovery_eligible"]):
            second["recovery_eligible"] = False
            if second["incident_key"]:
                second["recovery_blockers"].append("not confirmed by both snapshots")
        second["first_severity"] = first["severity"]
        return second
    return first


if __name__ == "__main__":
    print(json.dumps(monitor(), ensure_ascii=False))
