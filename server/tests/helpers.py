"""Shared test scaffolding: config, fake sources, waiting."""
import asyncio
import copy
import os
import struct
import tempfile
import time
import zlib

PROJECTS = [
    {"key": "samvision", "name": "SamVision", "repo": "JayDalool/SamVisionAI", "path": "/srv/server/apps/samvisionai",
     "branch": "main", "model": "opus", "effort": "", "index": ""},
    {"key": "gyst", "name": "GYST", "repo": "JayDalool/gyst-lifeops", "path": "/srv/server/repos/gyst-lifeops",
     "branch": "master", "model": "opus", "effort": "", "index": ""},
    {"key": "mfe", "name": "MFE", "repo": "JayDalool/MyFamilyExpenses", "path": "/srv/server/repos/MyFamilyExpenses",
     "branch": "main", "model": "sonnet", "effort": "", "index": ""},
    {"key": "gauzemate", "name": "GauzeMate", "repo": "JayDalool/GauzeMate", "path": "/srv/server/repos/GauzeMate",
     "branch": "main", "model": "opus", "effort": "max", "index": ""},
]
WORKTREES = {
    "samvision": ["/srv/server/apps/samvisionai", "/srv/server/worktrees/samvisionai/SV-056"],
    "gyst": ["/srv/server/repos/gyst-lifeops"],
    "mfe": ["/srv/server/repos/MyFamilyExpenses"],
    "gauzemate": ["/srv/server/repos/GauzeMate"],
}


def cfg(**over):
    from ccd import config
    c = copy.deepcopy(config.DEFAULTS)
    c["projects"] = copy.deepcopy(PROJECTS)
    for p in c["projects"]:
        p.update(session=p["key"], ui_tests="docs/jay/UI_TESTS.md", actions="docs/jay/MY_ACTIONS.md",
                 links=[], commands=[])
    c.update(reconcile_seconds=0.4, github_seconds=3600, host_seconds=3600, git_seconds=3600,
             plans_dir=tempfile.mkdtemp(prefix="plans-"), worktree_cleanup=False, release_receipts=False,
             evidence_root=tempfile.mkdtemp(prefix="evidence-"))     # CC-104: never the real data dir
    c.update(over)
    return c


def seated(op, body, actor, post_role):
    """CC-234 c1: a handoff or verify is written under the writer's own seat session, the one its role step recorded.
    The fixtures that only need the write to go through record the seat first (a real role step, through `post_role`)
    and pass that session; the tests of the refusals call the op with their own sessions instead."""
    if op in ("handoff", "verify") and isinstance(body, dict) and "session" not in body and actor.startswith("agent:"):
        seat = actor[len("agent:"):]
        session = f"{seat}-t1"
        post_role({"role": seat, "session": session})
        return dict(body, session=session)
    return body


def seat_session(pl, key, actor):
    """CC-234 c1: record `actor`'s seat through the real role step (once: the same session again is a no-op) and return
    the session a handoff or verify must carry."""
    seat = actor[len("agent:"):]
    session = f"{seat}-t1"
    done = [s for r, s in pl._role_events(pl.ts._id_of(key)) if r == seat]
    if not done or done[-1] != session:
        pl.role(key, seat, actor, session=session)
    return session


def handoff_as(pl, key, body, actor, **kw):
    """Pipeline.handoff under the actor's own seat session; Jay's own handoff is his with Developer Unlock."""
    if actor == "jay":
        return pl.handoff(key, body, actor, developer=True, **kw)
    return pl.handoff(key, body, actor, session=seat_session(pl, key, actor), **kw)


def verify_as(pl, key, result, evidence, actor, **kw):
    return pl.verify(key, result, evidence, actor, session=seat_session(pl, key, actor), **kw)


def pr(number, title="a pr", ci="SUCCESS", review=None):
    return {"number": number, "title": title, "url": f"https://x/{number}", "isDraft": False, "reviewDecision": review,
            "headRefName": f"b{number}", "headRefOid": f"{number:07d}abc", "updatedAt": "2026-10-02T00:00:00Z",
            "labels": [], "statusCheckRollup": [{"state": ci}] if ci else [],
            "files": [{"path": "server/tests/test_x.py", "changeType": "MODIFIED"}], "filesComplete": True}


class FakeGitHub:
    def __init__(self):
        self.data = {p["key"]: {"issues": [], "prs": [], "merged": [], "closed": [], "ci": []} for p in PROJECTS}
        self.data["gauzemate"]["prs"] = [pr(23), pr(25), pr(26)]
        self.fail = False
        self.calls = 0

    def __call__(self, project):
        self.calls += 1
        if self.fail:
            e = {"error": "gh: could not resolve host api.github.com"}
            return {k: e for k in ("issues", "prs", "merged", "closed", "ci")}
        return copy.deepcopy(self.data[project["key"]])


def fake_host(cfg_, prev_cpu=None):
    return ({"disk": 48, "containers_up": 17, "containers_total": 19, "down": [], "running": ["minecraft", "n8n"],
             "memTotal": 16 * 2**30, "memAvailable": 8 * 2**30, "memUsed": 8 * 2**30, "swapTotal": 12 * 2**30,
             "swapUsed": 3 * 2**30, "swapPct": 25.0, "load": [0.2, 0.2, 0.3], "cpuPct": 2.0, "cpus": 6,
             "uptimeS": 1000.0}, (0, 0))


def fake_git():
    return ({k: [] for k in WORKTREES}, copy.deepcopy(WORKTREES))


async def wait_for(cond, timeout=5.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        await asyncio.sleep(0.03)
    raise AssertionError(f"timed out waiting for {what}")


def wait_sync(cond, timeout=5.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.03)
    raise AssertionError(f"timed out waiting for {what}")


def new_db():
    return os.path.join(tempfile.mkdtemp(prefix="ccd-db-"), "ccd.db")


# ---------- CC-104: synthetic user-check proof ----------

def png_bytes(width, height=4, seed=0, color=2, depth=8):
    """A valid synthetic PNG (made-up grey bars, no real screen). `seed` makes two files differ."""
    chunk = lambda t, b: struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xFFFFFFFF)  # noqa: E731
    samples = {0: 1, 2: 3, 4: 2, 6: 4}[color]
    row = b"\x00" + bytes((x + seed) % 251 for x in range(width * samples * depth // 8))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, color, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b""))


def put_proof(root, project, key, head, name, data):
    """Write one proof file the way ccd's reader wants it: private folders, a 0600 file, one link."""
    d = os.path.join(root, project, key, head)
    os.makedirs(d, mode=0o700, exist_ok=True)
    for part in (os.path.join(root, project), os.path.join(root, project, key), d):
        os.chmod(part, 0o700)
    path = os.path.join(d, name)
    with open(path, "wb") as f:
        f.write(data)
    os.chmod(path, 0o600)
    return path


def make_proof(root, project, key, head, ui=False, seed=0):
    """The `proof` list a reviewer would send: a desktop and a phone view for UI work (text views for SamVision), else
    one text output file. Every call with a different `seed` makes different bytes."""
    tag = f"{key}-{head[:7]}-{seed}"
    if ui and project == "samvision":
        for view in ("desktop", "phone"):
            put_proof(root, project, key, head, f"{view}-{seed}.txt",
                      f"{head}\n{view} view: 3 rows, 2 filters, made-up data {tag}\n".encode())
        return [{"view": "desktop", "ref": f"desktop-{seed}.txt"}, {"view": "phone", "ref": f"phone-{seed}.txt"}]
    if ui:
        put_proof(root, project, key, head, f"desktop-{seed}.png", png_bytes(1280, seed=seed + 1))
        put_proof(root, project, key, head, f"phone-{seed}.png", png_bytes(375, seed=seed + 2))
        return [{"view": "desktop", "ref": f"desktop-{seed}.png"}, {"view": "phone", "ref": f"phone-{seed}.png"}]
    put_proof(root, project, key, head, f"out-{seed}.txt", f"output {tag}: 3 rows exported\n".encode())
    return [{"view": None, "ref": f"out-{seed}.txt"}]


def seen_marks(ids, tag=""):
    """["c1=pass:...", ...] with a distinct observation per criterion."""
    return [f"{i}=pass:clicked through {i} and saw it work {tag}" for i in ids]


from contextlib import contextmanager


@contextmanager
def legacy_start():
    """CC-138: start a fixture ticket nobody sized, the way one started before start() asked for a size. Only the
    no-size refusal is lifted: a sized ticket still gets the real check, so a standard or risky one with no
    approved technical review is refused inside this block too. The real start() runs, so its rows are a real
    start's. patch.object raises if _start_refusal is renamed, so a rename fails the tests instead of bypassing."""
    from unittest import mock
    from ccd import flow
    from ccd.pipeline import Pipeline
    real = Pipeline._start_refusal

    def unsized_passes(t, w, f, pol):
        return None if f["size"] not in flow.SIZES else real(t, w, f, pol)
    with mock.patch.object(Pipeline, "_start_refusal", staticmethod(unsized_passes)):
        yield


@contextmanager
def legacy_plan():
    """CC-191: record a plan on an unsized fixture ticket the way plan() did before it stopped accepting one: the
    plan is accepted at once (READY_TO_IMPLEMENT), or Jay's plan gate opens under an owner policy. About 286
    fixture tests only need an accepted plan as setup, and sizing and reviewing each would change its route.
    The old branch is copied verbatim and patched in for _unsized_plan only inside this block; patch.object
    raises if the hook is renamed, so a rename fails the tests instead of bypassing the new rule."""
    from unittest import mock
    from ccd.pipeline import Pipeline

    def old_branch(self, t, w, pol, plan, model, session, at):
        sticky = "owner:plan" in w["confirmed"] or w["gate"] == "plan"
        confirmed = [g for g in w["confirmed"] if g != "plan"]
        work = {"plan": plan, "roles": self._role(w, "planner", model, session, at), "confirmed": confirmed}
        events = [("pipeline.plan", "plan recorded", {"owner": pol["plan"] == "owner"})]
        if pol["plan"] == "owner" or sticky:
            reason = ", ".join(pol["planReasons"]) or "this ticket's plan needed Jay before"
            work.update(plan_state="proposed", gate="plan", gate_reason=reason,
                        confirmed=sorted(set(confirmed) | {"owner:plan"}))
            events.append(("pipeline.gate_opened", "plan gate: " + reason, {"gate": "plan"}))
            return ({"status": "RESEARCHING"} if t["status"] != "RESEARCHING" else {}), work, events
        work.update(plan_state="accepted", gate=None, gate_reason=None)
        events.append(("pipeline.plan_accepted", "plan accepted (no owner gate)", {}))
        return ({"status": "READY_TO_IMPLEMENT"} if t["status"] != "READY_TO_IMPLEMENT" else {}), work, events
    with mock.patch.object(Pipeline, "_unsized_plan", old_branch):
        yield
