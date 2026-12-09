"""CC-129: refuse a go-live unless main's CI is a green backend+web pair on the exact sha being deployed.

    python3 -I server/ccd/ci_gate.py --sha <40-hex> [--repo-slug owner/name]

Exit 0 only for a green pair. Exit 1 for anything else, with one line saying why. The gate is fail-closed: a missing
run, a pending run or job, a red or cancelled conclusion, a run from a pull request or another branch, a job that is
missing, duplicated or renamed, and every gh error (missing, not logged in, timeout, non-JSON) all refuse.

Only read calls: `gh api` GET on the workflow's runs and each run's jobs. It never writes to GitHub and never deploys.
A wrong refusal costs one blocked release; a wrong pass would let a red commit go live, so every doubt refuses.
Stdlib only, so it runs under `python3 -I` from a live checkout before the switch (see scripts/go-live.sh).
"""
import argparse
import json
import re
import subprocess
import sys

SLUG = "JayDalool/CommandCenter"
WORKFLOW = "ci.yml"
REQUIRED = ("backend", "web")
GH_TIMEOUT = 20


class GateError(Exception):
    """gh could not give a usable answer; the gate refuses with this reason."""


def parse_runs(text):
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        raise GateError("gh gave an answer that is not JSON")
    if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
        raise GateError("gh gave no workflow run list")
    return data["workflow_runs"]


def parse_jobs(text):
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        raise GateError("gh gave a jobs answer that is not JSON")
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise GateError("gh gave no jobs list")
    return data["jobs"]


def latest_push_main(sha, runs):
    """The newest push run of ci.yml on main for sha, or None. Newest = highest run_number, then run_attempt."""
    on_sha = [r for r in runs if r.get("head_sha") == sha]
    push_main = [r for r in on_sha if r.get("event") == "push" and r.get("head_branch") == "main"]
    return max(push_main, key=lambda r: (r.get("run_number") or 0, r.get("run_attempt") or 0)) if push_main else None


def decide(sha, runs, jobs_of, recheck=None):
    """Return (ok, reason). runs: the workflow runs for the sha; jobs_of(run_id, attempt): that attempt's jobs.
    recheck(): the runs list read again after the jobs, so an attempt that changed in between refuses (CC-129 review)."""
    latest = latest_push_main(sha, runs)
    if latest is None:
        return False, f"no push run of {WORKFLOW} on main for {sha[:12]}"
    # The newest attempt decides: a re-run's latest attempt is what the commit's CI says now.
    if latest.get("status") != "completed":
        return False, f"run {latest.get('id')} on {sha[:12]} is {latest.get('status')}; wait for it"
    if latest.get("conclusion") != "success":
        return False, f"run {latest.get('id')} on {sha[:12]} concluded {latest.get('conclusion')}"
    try:
        jobs = jobs_of(latest.get("id"), latest.get("run_attempt") or 1)
    except GateError as e:
        return False, str(e)
    if recheck is not None:
        try:
            again = latest_push_main(sha, recheck())
        except GateError as e:
            return False, str(e)
        if again is None or (again.get("id"), again.get("run_attempt")) != (latest.get("id"), latest.get("run_attempt")):
            return False, f"run {latest.get('id')} changed while it was read (a rerun started); run the gate again"
    names = [j.get("name") for j in jobs]
    for name in REQUIRED:
        if names.count(name) != 1:
            return False, f"run {latest.get('id')} needs exactly one job named {name}; found {names.count(name)}"
    for j in jobs:
        if j.get("name") not in REQUIRED:
            continue
        if j.get("status") != "completed":
            return False, f"job {j.get('name')} on {sha[:12]} is {j.get('status')}; wait for it"
        if j.get("conclusion") != "success":
            return False, f"job {j.get('name')} on {sha[:12]} concluded {j.get('conclusion')}"
    return True, f"main CI is green on {sha[:12]} (run {latest.get('id')}: backend and web success)"


def gh_runs(slug, sha):
    out = _gh(f"repos/{slug}/actions/workflows/{WORKFLOW}/runs?head_sha={sha}&per_page=100")
    return parse_runs(out)


def gh_jobs(slug, run_id, attempt):
    out = _gh(f"repos/{slug}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    return parse_jobs(out)


def _gh(path):
    try:
        done = subprocess.run(["gh", "api", "-X", "GET", path], capture_output=True, text=True,
                              timeout=GH_TIMEOUT, check=False)
    except FileNotFoundError:
        raise GateError("gh is not on PATH")
    except subprocess.TimeoutExpired:
        raise GateError("gh timed out")
    if done.returncode != 0:
        raise GateError("gh failed (not logged in or no access)")
    return done.stdout


def main(argv=None, runs_of=None, jobs_of=None, out=print):
    ap = argparse.ArgumentParser(description="Refuse a go-live unless main CI is green on the sha.")
    ap.add_argument("--sha", required=True)
    ap.add_argument("--repo-slug", default=SLUG)
    a = ap.parse_args(sys.argv[1:] if argv is None else argv)
    if not re.fullmatch(r"[0-9a-f]{40}", a.sha or ""):
        out(f"ci gate: refused: '{a.sha}' is not a full 40-character commit sha")
        return 1
    try:
        runs = (runs_of or (lambda s: gh_runs(a.repo_slug, s)))(a.sha)
        ok, reason = decide(a.sha, runs, jobs_of or (lambda rid, att: gh_jobs(a.repo_slug, rid, att)),
                            recheck=lambda: (runs_of or (lambda s: gh_runs(a.repo_slug, s)))(a.sha))
    except GateError as e:
        ok, reason = False, str(e)
    out(("ci gate: " if ok else "ci gate: refused: ") + reason)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
