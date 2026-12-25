"""cc-cleanup, PR 1 of CC-101 (D-058): a read-only report of what is on the server's disk, by tier.

Why only a report: the CTO's cleanup tool is built in two PRs so that the classification is reviewed before any
delete code exists. This module has NO delete path: it never calls os.remove, unlink, rmtree or a mutating docker
command. It lists every item with its tier, who must say yes, and (for tier 1 only) the exact command the later --run
would issue. CLI only: no ccd module imports it, no route reaches it, and nothing runs it unattended (CTO condition C3).

Tiers (D-058; when an item fits two, the stricter wins):
  tier1       nobody: build cache, re-pullable unused images, old finished containers, old tool logs
  lead        the project's lead: anything inside a project, rollback images, leftover worktrees
  jay         Jay: volumes, databases, backups, GauzeMate, live apps, unknown images, MFE data
  mfe-backup  Jay, last resort: kept under 6 months
  kept        in use or too young: never a candidate
"""
import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ccd import registry

DOCKER = "/usr/bin/docker"  # absolute, so a PATH entry can never substitute another binary
GIT = "/usr/bin/git"
DOCKER_HOST = "unix:///var/run/docker.sock"  # pinned: a caller's DOCKER_HOST or context must not redirect docker

RANK = {"tier1": 0, "lead": 1, "jay": 2, "mfe-backup": 3, "kept": 4}
HEX64 = re.compile(r"[0-9a-f]{64}")
DB_IMAGES = ("postgres", "mysql", "mariadb", "mongo", "redis")
FINISHED_DAYS = 7
LOG_DAYS = 30
MFE_KEEP_DAYS = 183  # six months (D-058)
MAX_WALK_DEPTH = 4
# CC-101 C2: anything that might hold MFE data is skipped, matched by name so nothing is tier 1 by guessing.
MFE_WORDS = ("myfamilyexpenses", "mfe")
# Project names a local image tag or container may carry. An image named for a project is never "re-pullable".
PROJECT_WORDS = {"samvision": "samvision", "gauzemate": "gauzemate", "myfamilyexpenses": "mfe", "mfe": "mfe",
                 "commandcenter": "commandcenter", "gyst": "gyst", "lifeops": "gyst", "zaylolabs": "zaylolabs"}
JAY_PROJECTS = ("gauzemate", "mfe")  # a client project and MFE: Jay decides, never a lead


def _is_mfe(*texts):
    return any(w in (t or "").lower() for t in texts for w in MFE_WORDS)


def _project_of(text):
    t = (text or "").lower().replace("-", "").replace("_", "").replace(" ", "")
    for word, key in PROJECT_WORDS.items():
        if word in t:
            return key
    return None


@dataclass
class Item:
    kind: str       # build-cache, image, container, volume, log, backup, path, worktree, disk
    ident: str      # full ID or exact path
    label: str      # what the report shows (a name or top-level folder, never file names inside a project)
    tier: str
    reason: str
    size: int | None = None
    project: str | None = None
    argv: tuple | None = None   # tier 1 only: exactly what --run would issue

    @property
    def who(self):
        if self.tier == "tier1":
            return "nobody: the CTO cleans it"
        if self.tier == "lead":
            return f"ask the {self.project or 'project'} lead"
        if self.tier == "mfe-backup":
            return "Jay only"
        if self.tier == "jay":
            return "ask Jay"
        return "kept"


def stricter(a, b):
    return a if RANK[a] >= RANK[b] else b


@dataclass
class Config:
    home: Path
    now: datetime
    roots: dict = field(default_factory=dict)          # project key -> checkout root
    private: tuple = ("/srv/server/private",)
    backup_dirs: tuple = ("/srv/server/backups", "/home/jay/backups")
    mfe_root: str = "/srv/server/repos/MyFamilyExpenses"

    @classmethod
    def live(cls, home=None, now=None):
        roots = {k: v["root"] for k, v in registry.PROJECTS.items() if v.get("root")}
        return cls(home=Path(home or Path.home()), now=now or datetime.now(timezone.utc), roots=roots,
                   mfe_root=roots.get("mfe", "/srv/server/repos/MyFamilyExpenses"))

    def protected(self):
        return tuple(self.private) + tuple(self.backup_dirs) + (self.mfe_root,)


def path_refused(path, cfg):
    """CTO condition C4 (and C2 for the MFE root): true for anything under /srv/server/private, a backup folder, the
    MFE root or any *backup* path, checked on the realpath so a symlink cannot hide it."""
    real = os.path.realpath(path)
    for cand in (os.path.abspath(path), real):
        if "backup" in cand.lower():
            return True
        for root in cfg.protected():
            for r in (root, os.path.realpath(root)):
                if cand == r or cand.startswith(r.rstrip("/") + "/"):
                    return True
    return False


def format_size(n):
    if n is None:
        return "size unread"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


# Read-only argv gate: every command this module runs must match one of these shapes. A reviewer reads this list.
def is_read_only(argv):
    argv = tuple(argv)
    fixed = {
        ("docker", "system", "df", "--format", "{{json .}}"),
        ("docker", "images", "-a", "-q", "--no-trunc"),
        ("docker", "ps", "-a", "-q", "--no-trunc"),
        ("docker", "volume", "ls", "-q"),
    }
    if argv in fixed:
        return True
    if len(argv) >= 5 and argv[:4] in (("docker", "inspect", "--type", "image"), ("docker", "inspect", "--type", "container")):
        return all(HEX64.fullmatch(a) for a in argv[4:])
    return len(argv) == 6 and argv[:2] == ("git", "-C") and argv[3:] == ("worktree", "list", "--porcelain")


def real_runner(argv):
    """Runs one read-only argv. Docker gets a pinned socket and no DOCKER_CONTEXT whatever the caller's environment."""
    env = {k: v for k, v in os.environ.items() if k not in ("DOCKER_CONTEXT", "DOCKER_HOST")}
    env["DOCKER_HOST"] = DOCKER_HOST
    exe = {"docker": DOCKER, "git": GIT}[argv[0]]
    p = subprocess.run([exe, *argv[1:]], capture_output=True, text=True, timeout=120, env=env, check=False)
    return p.returncode, p.stdout


def _ro(run, argv):
    if not is_read_only(argv):
        raise ValueError(f"refused: not a read-only command: {argv[0]}")
    rc, out = run(tuple(argv))
    return out if rc == 0 else ""


def _ids(text):
    seen = []
    for line in text.split():
        line = line.removeprefix("sha256:")
        if HEX64.fullmatch(line) and line not in seen:
            seen.append(line)
    return seen


def _inspect(run, kind, ids):
    if not ids:
        return []
    out = _ro(run, ("docker", "inspect", "--type", kind, *ids))
    try:
        data = json.loads(out)
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _parse_time(text):
    # Docker prints nanoseconds ("2026-12-01T10:00:00.123456789Z"); datetime takes six digits.
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$", text or "")
    if not m:
        return None
    frac = (m.group(2) or "")[:7]
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return datetime.fromisoformat(m.group(1) + frac + tz)
    except ValueError:
        return None


def collect_docker(run):
    df = []
    for line in _ro(run, ("docker", "system", "df", "--format", "{{json .}}")).splitlines():
        try:
            df.append(json.loads(line))
        except ValueError:
            pass
    images = _inspect(run, "image", _ids(_ro(run, ("docker", "images", "-a", "-q", "--no-trunc"))))
    containers = _inspect(run, "container", _ids(_ro(run, ("docker", "ps", "-a", "-q", "--no-trunc"))))
    volumes = [v for v in _ro(run, ("docker", "volume", "ls", "-q")).split() if v]
    return {"df": df, "images": images, "containers": containers, "volumes": volumes}


def classify_docker(data, cfg):
    items = []
    for row in data["df"]:
        if row.get("Type") == "Build Cache":
            items.append(Item("build-cache", "build-cache", "Docker build cache", "tier1",
                              f"unused build cache, reclaimable {row.get('Reclaimable', '?')}; it rebuilds itself",
                              argv=("docker", "builder", "prune", "-f")))
    used = {}
    for c in data["containers"]:
        used.setdefault(str(c.get("Image", "")).removeprefix("sha256:"), []).append(c)
    for img in data["images"]:
        items.append(_classify_image(img, used, cfg))
    for c in data["containers"]:
        items.append(_classify_container(c, cfg))
    for v in data["volumes"]:
        proj = _project_of(v)
        why = "MFE data: skipped by rule (C2)" if _is_mfe(v) else "a Docker volume may hold a database; Jay only"
        items.append(Item("volume", v, v, "jay", why, project=proj))
    return items


def _classify_image(img, used, cfg):
    iid = str(img.get("Id", "")).removeprefix("sha256:")
    tags = [t for t in (img.get("RepoTags") or []) if t and t != "<none>:<none>"]
    digests = img.get("RepoDigests") or []
    label = ", ".join(tags) if tags else f"<dangling> {iid[:12]}"
    base = dict(kind="image", ident=iid, label=label, size=img.get("Size"))
    if not HEX64.fullmatch(iid):
        return Item(**base, tier="jay", reason="image ID is not a full 64-hex ID; never a candidate")
    if _is_mfe(*tags, *digests):
        return Item(**base, tier="jay", reason="named for MFE: skipped by rule (C2)")
    if iid in used:
        names = "running" if any((c.get("State") or {}).get("Running") for c in used[iid]) else "a stopped container uses it"
        return Item(**base, tier="kept", reason=f"in use: {names}")
    tier, proj, why = "tier1", None, ""
    for t in tags:
        p = _project_of(t)
        if p:
            # A project tag on the same ID keeps the whole image at that stricter tier (rollback ":pre-*", live app).
            t_tier = "jay" if p in JAY_PROJECTS else "lead"
            new = stricter(tier, t_tier)
            if new != tier:
                tier, proj, why = new, p, f"tag {t} names a project (rollback or live image)"
    if tier != "tier1":
        return Item(**base, tier=tier, reason=why, project=proj)
    if tags and not digests:
        return Item(**base, tier="jay", reason="tagged, no RepoDigest: not known to be re-pullable (unknown local image)")
    if not tags and not digests:
        reason = "dangling image, no container uses it"
    elif not tags:
        reason = "dangling image, no container uses it"
    else:
        reason = "re-pullable (has a RepoDigest), no container uses it, no project tag"
    return Item(**base, tier="tier1", reason=reason, argv=("docker", "rmi", iid))


def _classify_container(c, cfg):
    cid = str(c.get("Id", "")).removeprefix("sha256:")
    name = str(c.get("Name", "")).lstrip("/")
    conf = c.get("Config") or {}
    image = conf.get("Image", "")
    labels = conf.get("Labels") or {}
    state = c.get("State") or {}
    base = dict(kind="container", ident=cid, label=f"{name} ({image})", size=None)
    if not HEX64.fullmatch(cid):
        return Item(**base, tier="jay", reason="container ID is not a full 64-hex ID; never a candidate")
    if _is_mfe(name, image, *labels.keys(), *[str(v) for v in labels.values()]):
        return Item(**base, tier="jay", reason="named or labelled for MFE: skipped by rule (C2)")
    proj = _project_of(name) or _project_of(image) or _project_of(" ".join(str(v) for v in labels.values()))
    if state.get("Running") or state.get("Status") in ("running", "restarting", "paused"):
        return Item(**base, tier="kept", reason="running")
    if any(d in image.lower() for d in DB_IMAGES):
        return Item(**base, tier="jay", reason="database image: Jay only", project=proj)
    if c.get("Mounts"):
        return Item(**base, tier="lead" if proj and proj not in JAY_PROJECTS else "jay",
                    reason="has a mount", project=proj)
    if any(k.startswith("com.docker.compose") for k in labels):
        return Item(**base, tier="lead" if proj and proj not in JAY_PROJECTS else "jay",
                    reason="compose label", project=proj)
    if proj:
        return Item(**base, tier="jay" if proj in JAY_PROJECTS else "lead", reason="named for a project", project=proj)
    done = _parse_time(state.get("FinishedAt"))
    if done is None or done.year < 2000:
        return Item(**base, tier="kept", reason="never finished or finish time unknown")
    if cfg.now - done <= timedelta(days=FINISHED_DAYS):
        return Item(**base, tier="kept", reason=f"finished under {FINISHED_DAYS} days ago")
    return Item(**base, tier="tier1", reason=f"finished over {FINISHED_DAYS} days ago, no mount, label or database image",
                argv=("docker", "rm", cid))


def log_folders(cfg):
    home = cfg.home
    folders = [home / ".npm" / "_logs", home / ".vscode-server" / "data" / "logs", home / ".copilot" / "logs"]
    base = home / ".cache" / "claude-cli-nodejs"
    try:
        for proj in sorted(os.scandir(base), key=lambda e: e.name):
            if proj.is_dir(follow_symlinks=False):
                folders += [Path(e.path) for e in sorted(os.scandir(proj.path), key=lambda e: e.name)
                            if e.name.startswith("mcp-logs-") and e.is_dir(follow_symlinks=False)]
    except OSError:
        pass
    return folders


def classify_logs(cfg):
    """lstat only, never following a symlink; regular files only, older than 30 days, with a realpath inside the folder."""
    items = []
    for folder in log_folders(cfg):
        try:
            st = os.lstat(folder)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            items.append(Item("log", str(folder), str(folder), "kept", "log folder is a symlink or not a folder"))
            continue
        real_folder = os.path.realpath(folder)
        stack = [(str(folder), 0)]
        while stack:
            d, depth = stack.pop()
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                try:
                    st = os.lstat(e.path)
                except OSError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if depth < MAX_WALK_DEPTH:
                        stack.append((e.path, depth + 1))
                    continue
                label = str(folder)
                if not stat.S_ISREG(st.st_mode):
                    items.append(Item("log", e.path, label, "kept", "symlink or special file: not followed"))
                    continue
                age = cfg.now - datetime.fromtimestamp(st.st_mtime, timezone.utc)
                real = os.path.realpath(e.path)
                inside = real.startswith(real_folder.rstrip("/") + "/")
                if path_refused(e.path, cfg) or not inside:
                    items.append(Item("log", e.path, label, "kept", "path refused (backup, private or outside the folder)"))
                elif age <= timedelta(days=LOG_DAYS):
                    items.append(Item("log", e.path, label, "kept", f"under {LOG_DAYS} days old", size=st.st_size))
                else:
                    items.append(Item("log", e.path, label, "tier1", f"regular file over {LOG_DAYS} days old",
                                      size=st.st_size, argv=("os.remove", e.path)))
    return items


def classify_backups(cfg):
    """Backup folders are read by mtime only (never contents) and nothing in them is ever tier 1."""
    items = []
    for b in cfg.backup_dirs:
        try:
            entries = sorted(os.scandir(b), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            try:
                st = os.lstat(e.path)
            except OSError:
                continue
            age = cfg.now - datetime.fromtimestamp(st.st_mtime, timezone.utc)
            label = e.path
            if _is_mfe(e.path):
                if age.days < MFE_KEEP_DAYS:
                    items.append(Item("backup", e.path, label, "kept", "MFE backup: kept, under 6 months", project="mfe"))
                else:
                    items.append(Item("backup", e.path, label, "mfe-backup",
                                      "Jay only: over 6 months, only if absolutely needed", project="mfe"))
            else:
                items.append(Item("backup", e.path, label, "jay", "a backup: Jay only"))
    return items


def classify_roots(cfg):
    """Everything inside a project root is that project's lead; MFE and GauzeMate are Jay's. Top-level folder only."""
    items = []
    for key, root in sorted(cfg.roots.items()):
        tier = "jay" if key in JAY_PROJECTS else "lead"
        why = "MFE root: skipped by rule (C2)" if key == "mfe" else "inside a project folder"
        items.append(Item("path", root, root, tier, why, project=key))
    for p in cfg.private:
        items.append(Item("path", p, p, "jay", "private data: never listed in detail, never deleted"))
    items.append(Item("journal", "journald", "journald", "jay", "system journal: Jay only, never removed here"))
    return items


def classify_path(path, cfg):
    """One path: refused paths are Jay's, a project path is its lead's, top-level folder only. Never tier 1."""
    real = os.path.realpath(path)
    for p in cfg.private:
        if real == os.path.realpath(p) or real.startswith(os.path.realpath(p).rstrip("/") + "/"):
            return Item("path", real, p, "jay", "private data (C4)")
    for b in cfg.backup_dirs:
        if real.startswith(os.path.realpath(b).rstrip("/") + "/") or "backup" in real.lower():
            return Item("path", real, b, "jay", "a backup (C4)")
    for key, root in cfg.roots.items():
        r = os.path.realpath(root)
        if real == r or real.startswith(r.rstrip("/") + "/"):
            rel = real[len(r):].lstrip("/").split("/")[0]
            label = os.path.join(root, rel) if rel else root
            tier = "jay" if key in JAY_PROJECTS else "lead"
            try:
                size = os.lstat(label).st_size if rel and stat.S_ISREG(os.lstat(label).st_mode) else None
            except OSError:
                size = None
            return Item("path", real, label, tier, "inside a project folder", size=size, project=key)
    return Item("path", real, os.path.dirname(real) or real, "kept", "outside every known folder")


def classify_worktrees(run, cfg):
    """Leftover worktrees are the project's lead to remove. ccd's own poll deletes DONE ones; this never does."""
    items = []
    for key, root in sorted(cfg.roots.items()):
        if key in JAY_PROJECTS:  # no git calls into MFE or the client project
            continue
        out = _ro(run, ("git", "-C", root, "worktree", "list", "--porcelain"))
        paths = [ln[len("worktree "):] for ln in out.splitlines() if ln.startswith("worktree ")]
        for p in paths[1:]:  # the first entry is the main checkout
            # SamVision's tree shows only its root: no names inside it (CC-101 requirement).
            label = root if key == "samvision" else p
            items.append(Item("worktree", p, label, "lead", "leftover worktree: ask the lead, never removed here",
                              project=key))
    return items


def build_report(run, cfg, statvfs=os.statvfs):
    items = classify_docker(collect_docker(run), cfg) + classify_logs(cfg) + classify_backups(cfg) \
        + classify_roots(cfg) + classify_worktrees(run, cfg)
    sv = statvfs("/")
    disk = {"free": sv.f_bavail * sv.f_frsize, "total": sv.f_blocks * sv.f_frsize}
    return {"time": cfg.now.isoformat(timespec="seconds"), "disk": disk, "items": items}


def render(report):
    d = report["disk"]
    lines = [f"cc-cleanup dry run {report['time']}: disk free {format_size(d['free'])} of {format_size(d['total'])}", ""]
    titles = (("tier1", "Tier 1: nobody must say yes (--run, in a later release, would issue these)"),
              ("lead", "Tier 2: ask the project's lead"), ("jay", "Tier 3: ask Jay"),
              ("mfe-backup", "MFE backups: Jay only, last resort"))
    for tier, title in titles:
        rows = [i for i in report["items"] if i.tier == tier]
        lines.append(f"{title} ({len(rows)})")
        for i in rows:
            lines.append(f"  [{i.kind}] {i.label} | {format_size(i.size)} | {i.who} | {i.reason}")
            if i.argv:
                lines.append("      would run: " + " ".join(i.argv))
        lines.append("")
    kept = [i for i in report["items"] if i.tier == "kept"]
    lines.append(f"Kept (in use, too young or refused): {len(kept)} items, not listed. Nothing was removed.")
    return "\n".join(lines)


def save(report, home):
    """The reading is saved 0700/0600 for the later --run; file names under a project are never in it."""
    d = Path(home) / ".cache" / "command-center" / "cleanup"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    path = d / f"dryrun-{report['time'].replace(':', '')}.json"
    body = {"time": report["time"], "disk": report["disk"],
            "tier1": [{"kind": i.kind, "id": i.ident, "argv": list(i.argv)} for i in report["items"] if i.tier == "tier1"]}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(body, f)
    return path


HELP = "usage: cc-cleanup\n  no argument: list every disk item by tier and save the reading. Read only: nothing is removed.\n"


def main(argv=None, run=real_runner, home=None, now=None, statvfs=os.statvfs, out=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    out = out or sys.stdout
    if argv == ["--help"]:
        out.write(HELP)
        return 0
    if argv:
        # --run and --done arrive in a later PR; until then every argument is refused.
        print("cc-cleanup takes no argument in this release (read-only dry run)", file=sys.stderr)
        return 2
    cfg = Config.live(home=home, now=now)
    report = build_report(run, cfg, statvfs)
    out.write(render(report) + "\n")
    out.write(f"saved: {save(report, cfg.home)}\n")
    return 0
