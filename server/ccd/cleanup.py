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
# Names a project is also called by, that the registry row cannot derive (CC-101 review, AGENTS.md "One project
# registry"). Everything else (key, display name, checkout folder name) comes from registry.PROJECTS.
ALIASES = {"lifeops": "gyst"}  # the registry name is "GYST / LifeOps"; an image may carry only "lifeops"


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _words():
    """(word, project key) for every registered project, longest word first so a longer name wins a tie."""
    out = {}
    for key, row in registry.PROJECTS.items():
        for w in (key, registry.name_of(key), os.path.basename(row.get("root") or "")):
            if _norm(w):
                out.setdefault(_norm(w), key)
    for alias, key in ALIASES.items():
        if key in registry.PROJECTS:
            out.setdefault(alias, key)
    return sorted(out.items(), key=lambda kv: (-len(kv[0]), kv[0]))


def data_hold_keys():
    """Projects whose data Jay protects (registry `cleanup.data_hold`: MFE). Never tier 1, never a lead's."""
    return tuple(k for k, row in registry.PROJECTS.items() if (row.get("cleanup") or {}).get("data_hold"))


def hidden_name_keys():
    """Projects whose tree shows only its root, no names inside it (registry `cleanup.hide_names`: SamVision)."""
    return tuple(k for k, row in registry.PROJECTS.items() if (row.get("cleanup") or {}).get("hide_names"))


def jay_projects():
    """Projects Jay decides, never a lead: every repository that is not Jay's own (class client, employer or an
    unknown class, which registry.class_of reads as client: D-024) plus the data-hold projects. Read at call time so a
    new registry row is covered without touching this file."""
    return {k for k in registry.PROJECTS if registry.class_of(k) != "own"} | set(data_hold_keys())


def _is_mfe(*texts):
    """CC-101 C2: anything that might hold MFE data is skipped, matched by name so nothing is tier 1 by guessing."""
    hold = set(data_hold_keys())
    words = [w for w, k in _words() if k in hold]
    return any(w in _norm(t) for t in texts for w in words)


def _project_of(text):
    t = _norm(text)
    for word, key in _words():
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
    mfe_root: str = ""   # no default: the one root comes from the registry, and an empty one is refused in live()

    @classmethod
    def live(cls, home=None, now=None):
        roots = {k: v["root"] for k, v in registry.PROJECTS.items() if v.get("root")}
        hold = [roots[k] for k in data_hold_keys() if k in roots]
        if not hold:
            # Fail closed: without the MFE root, path_refused could not protect it, so no report is better than one.
            raise RuntimeError("the project registry names no data-hold (MFE) root: refusing to build a report")
        return cls(home=Path(home or Path.home()), now=now or datetime.now(timezone.utc), roots=roots,
                   mfe_root=hold[0])

    def protected(self):
        held = tuple(self.roots[k] for k in data_hold_keys() if k in self.roots)
        return tuple(self.private) + tuple(self.backup_dirs) + ((self.mfe_root,) if self.mfe_root else ()) + held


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


def _ro(run, argv, failures=None):
    """Runs one read-only argv. A failed read is recorded in `failures` (CC-101 review): it used to become an empty
    answer, so a dead docker socket printed as a disk with nothing on it. The output is still returned: `docker
    inspect` exits 1 when one ID vanished but prints the rest, and one vanished ID must not drop every other item."""
    if not is_read_only(argv):
        raise ValueError(f"refused: not a read-only command: {argv[0]}")
    try:
        rc, out = run(tuple(argv))
    except (OSError, subprocess.SubprocessError) as e:
        rc, out, note = None, "", type(e).__name__
    else:
        note = f"exit {rc}"
    if rc != 0 and failures is not None:
        # IDs are left out of the line: the command name is what the reader needs.
        shown = argv[:4] if argv[:2] == ("docker", "inspect") else argv
        failures.append(f"{' '.join(shown)} ({note})")
    return out or ""


def _ids(text):
    seen = []
    for line in text.split():
        line = line.removeprefix("sha256:")
        if HEX64.fullmatch(line) and line not in seen:
            seen.append(line)
    return seen


def _inspect(run, kind, ids, failures=None):
    if not ids:
        return []
    out = _ro(run, ("docker", "inspect", "--type", kind, *ids), failures)
    try:
        data = json.loads(out)
    except ValueError:
        if out.strip() and failures is not None:
            failures.append(f"docker inspect --type {kind} (output was not JSON)")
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
    failures = []
    df = []
    for line in _ro(run, ("docker", "system", "df", "--format", "{{json .}}"), failures).splitlines():
        try:
            df.append(json.loads(line))
        except ValueError:
            pass
    images = _inspect(run, "image", _ids(_ro(run, ("docker", "images", "-a", "-q", "--no-trunc"), failures)), failures)
    containers = _inspect(run, "container", _ids(_ro(run, ("docker", "ps", "-a", "-q", "--no-trunc"), failures)),
                          failures)
    volumes = [v for v in _ro(run, ("docker", "volume", "ls", "-q"), failures).split() if v]
    return {"df": df, "images": images, "containers": containers, "volumes": volumes, "failures": failures}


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
    # Labels live on the image too, not only on its containers. A dangling image has no tag, so its labels are the
    # only sign it belongs to MFE or to a compose project (CC-101 review: it used to land in tier 1).
    labels = {}
    for section in ("ContainerConfig", "Config"):
        labels.update((img.get(section) or {}).get("Labels") or {})
    label_text = [*labels.keys(), *[str(v) for v in labels.values()]]
    label = ", ".join(tags) if tags else f"<dangling> {iid[:12]}"
    base = dict(kind="image", ident=iid, label=label, size=img.get("Size"))
    jay = jay_projects()
    if not HEX64.fullmatch(iid):
        return Item(**base, tier="jay", reason="image ID is not a full 64-hex ID; never a candidate")
    if _is_mfe(*tags, *digests, *label_text):
        return Item(**base, tier="jay", reason="named or labelled for MFE: skipped by rule (C2)")
    if iid in used:
        names = "running" if any((c.get("State") or {}).get("Running") for c in used[iid]) else "a stopped container uses it"
        return Item(**base, tier="kept", reason=f"in use: {names}")
    if any(k.startswith("com.docker.compose") for k in labels):
        proj = _project_of(" ".join([*tags, *label_text]))
        return Item(**base, tier="lead" if proj and proj not in jay else "jay", reason="compose label: part of a compose project",
                    project=proj)
    tier, proj, why = "tier1", None, ""
    for t in tags:
        p = _project_of(t)
        if p:
            # A project tag on the same ID keeps the whole image at that stricter tier (rollback ":pre-*", live app).
            t_tier = "jay" if p in jay else "lead"
            new = stricter(tier, t_tier)
            if new != tier:
                tier, proj, why = new, p, f"tag {t} names a project (rollback or live image)"
    if tier != "tier1":
        return Item(**base, tier=tier, reason=why, project=proj)
    # Re-pullable only when EVERY tag has a RepoDigest for its own repository. One ID can carry node:22 (digest
    # node@sha256) and a local myapp:local: the digest proves node, not myapp, so the image is an unknown local one.
    pullable = {d.split("@", 1)[0] for d in digests}
    unproven = [t for t in tags if _repo_of_tag(t) not in pullable]
    if unproven:
        return Item(**base, tier="jay", reason=f"tag {unproven[0]} has no RepoDigest for its repository: "
                                               "not known to be re-pullable (unknown local image)")
    reason = "dangling image, no container uses it" if not tags else \
        "re-pullable (a RepoDigest for every tag), no container uses it, no project tag"
    return Item(**base, tier="tier1", reason=reason, argv=("docker", "rmi", iid))


def _repo_of_tag(tag):
    """'registry:5000/app:1' -> 'registry:5000/app': the colon that starts a tag is the one after the last slash."""
    head, _, last = tag.rpartition("/")
    return (head + "/" if head else "") + last.split(":", 1)[0]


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
    jay = jay_projects()
    if c.get("Mounts"):
        return Item(**base, tier="lead" if proj and proj not in jay else "jay",
                    reason="has a mount", project=proj)
    if any(k.startswith("com.docker.compose") for k in labels):
        return Item(**base, tier="lead" if proj and proj not in jay else "jay",
                    reason="compose label", project=proj)
    if proj:
        return Item(**base, tier="jay" if proj in jay else "lead", reason="named for a project", project=proj)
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
                # The label comes from the registry's data-hold row, not a literal, so a rename there carries over.
                hold = data_hold_keys()
                proj = next((k for w, k in _words() if k in hold and w in _norm(e.path)), None)
                if age.days < MFE_KEEP_DAYS:
                    items.append(Item("backup", e.path, label, "kept", "MFE backup: kept, under 6 months", project=proj))
                else:
                    items.append(Item("backup", e.path, label, "mfe-backup",
                                      "Jay only: over 6 months, only if absolutely needed", project=proj))
            else:
                items.append(Item("backup", e.path, label, "jay", "a backup: Jay only"))
    return items


def classify_roots(cfg):
    """Everything inside a project root is that project's lead; MFE and GauzeMate are Jay's. Top-level folder only."""
    items = []
    jay, hold = jay_projects(), data_hold_keys()
    for key, root in sorted(cfg.roots.items()):
        tier = "jay" if key in jay else "lead"
        why = "MFE root: skipped by rule (C2)" if key in hold else "inside a project folder"
        items.append(Item("path", root, root, tier, why, project=key))
    for p in cfg.private:
        items.append(Item("path", p, p, "jay", "private data: never listed in detail, never deleted"))
    items.append(Item("journal", "journald", "journald", "jay", "system journal: Jay only, never removed here"))
    return items


def classify_worktrees(run, cfg, failures=None):
    """Leftover worktrees are the project's lead to remove. ccd's own poll deletes DONE ones; this never does."""
    items = []
    jay, hidden = jay_projects(), hidden_name_keys()
    for key, root in sorted(cfg.roots.items()):
        if key in jay:  # no git calls into MFE or the client project
            continue
        out = _ro(run, ("git", "-C", root, "worktree", "list", "--porcelain"), failures)
        paths = [ln[len("worktree "):] for ln in out.splitlines() if ln.startswith("worktree ")]
        for p in paths[1:]:  # the first entry is the main checkout
            # A registry `hide_names` project (SamVision) shows only its root: no names inside it (CC-101
            # requirement). Every other project's worktree path is shown, so its lead can find it (docs/SECURITY.md).
            label = root if key in hidden else p
            items.append(Item("worktree", p, label, "lead", "leftover worktree: ask the lead, never removed here",
                              project=key))
    return items


def build_report(run, cfg, statvfs=os.statvfs):
    data = collect_docker(run)
    failures = list(data["failures"])
    items = classify_docker(data, cfg) + classify_logs(cfg) + classify_backups(cfg) \
        + classify_roots(cfg) + classify_worktrees(run, cfg, failures)
    sv = statvfs("/")
    disk = {"free": sv.f_bavail * sv.f_frsize, "total": sv.f_blocks * sv.f_frsize}
    return {"time": cfg.now.isoformat(timespec="seconds"), "disk": disk, "items": items, "failures": failures}


def render(report):
    d = report["disk"]
    lines = [f"cc-cleanup dry run {report['time']}: disk free {format_size(d['free'])} of {format_size(d['total'])}", ""]
    failures = report.get("failures") or []
    if failures:
        lines.append(f"READING FAILED ({len(failures)}): this report is incomplete, it is NOT an empty disk.")
        lines += [f"  failed: {f}" for f in failures]
        lines.append("")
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
    if failures:
        lines.append(f"{len(failures)} read(s) failed above: fix them and run again before trusting this list.")
    return "\n".join(lines)


def save(report, home):
    """The reading is saved 0700/0600 for the later --run; file names under a project are never in it."""
    d = Path(home) / ".cache" / "command-center" / "cleanup"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    path = d / f"dryrun-{report['time'].replace(':', '')}.json"
    # `failures` travels with the reading so the later --run can refuse a list made from a partial read.
    body = {"time": report["time"], "disk": report["disk"], "failures": report.get("failures") or [],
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
    try:
        cfg = Config.live(home=home, now=now)
    except RuntimeError as e:
        print(f"cc-cleanup: {e}", file=sys.stderr)
        return 2
    report = build_report(run, cfg, statvfs)
    out.write(render(report) + "\n")
    out.write(f"saved: {save(report, cfg.home)}\n")
    return 1 if report["failures"] else 0  # a failed read is a failed run, never a clean one
