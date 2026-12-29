"""cc-cleanup PR 1 (CC-101, D-058): the read-only report and dry run.

No test calls docker, git on a real repo, or the live ccd: every run goes through a recording fake runner over
fixtures, paths live under a temp root, and os.remove/unlink are patched to fail so a delete path cannot hide.
"""
import ast
import json
import os
import re
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from ccd import cleanup

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
H = lambda c: c * 64  # noqa: E731  a full 64-hex ID


def image(c, tags=(), digests=(), size=1000, labels=None):
    return {"Id": "sha256:" + H(c), "RepoTags": list(tags), "RepoDigests": list(digests), "Size": size,
            "Config": {"Labels": labels or {}}}


def container(c, img, name="job", image_name="node:22", days=None, running=False, mounts=(), labels=None):
    fin = "0001-01-01T00:00:00Z" if days is None else (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
    return {"Id": H(c), "Name": "/" + name, "Image": "sha256:" + H(img),
            "Config": {"Image": image_name, "Labels": labels or {}}, "Mounts": list(mounts),
            "State": {"Running": running, "FinishedAt": fin}}


class Fake:
    """Answers the read-only argv set from fixtures and records every call."""

    def __init__(self, images=(), containers=(), volumes=(), cache=True, worktrees=None, fail=None):
        self.calls = []
        self.images, self.containers, self.volumes, self.cache = list(images), list(containers), list(volumes), cache
        self.worktrees = worktrees or {}
        self.fail = fail or {}   # argv prefix -> exit code to return instead of 0

    def __call__(self, argv):
        a = tuple(argv)
        rc = next((r for p, r in self.fail.items() if a[:len(p)] == p), 0)
        if rc:
            # A real `docker inspect` that loses one ID exits 1 but still prints the others; every other read prints nothing.
            self.calls.append(a)
            return (rc, json.dumps(self.images if a[3] == "image" else self.containers)) if a[:2] == ("docker", "inspect") else (rc, "")
        return self._ok(a)

    def _ok(self, a):
        self.calls.append(a)
        if a[:3] == ("docker", "system", "df"):
            return 0, ('{"Type":"Build Cache","Size":"2GB","Reclaimable":"2GB (100%)"}\n' if self.cache else "")
        if a[:3] == ("docker", "images", "-a"):
            return 0, "\n".join(i["Id"] for i in self.images)
        if a[:3] == ("docker", "ps", "-a"):
            return 0, "\n".join(c["Id"] for c in self.containers)
        if a[:3] == ("docker", "volume", "ls"):
            return 0, "\n".join(self.volumes)
        if a[:3] == ("docker", "inspect", "--type"):
            return 0, json.dumps(self.images if a[3] == "image" else self.containers)
        if a[0] == "git":
            return 0, self.worktrees.get(a[2], "")
        raise AssertionError(f"unexpected argv {a}")


class Base(unittest.TestCase):
    def setUp(self):
        base = os.environ.get("TMPDIR") or None
        self._tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.dirs = {n: self.tmp / n for n in ("private", "backups", "hbackups", "mfe", "sv", "cc", "gz")}
        for d in self.dirs.values():
            d.mkdir()
        self.cfg = cleanup.Config(home=self.home, now=NOW, private=(str(self.dirs["private"]),),
                                  backup_dirs=(str(self.dirs["backups"]), str(self.dirs["hbackups"])),
                                  mfe_root=str(self.dirs["mfe"]),
                                  roots={"mfe": str(self.dirs["mfe"]), "samvision": str(self.dirs["sv"]),
                                         "commandcenter": str(self.dirs["cc"]), "gauzemate": str(self.dirs["gz"])})
        # A delete path cannot hide: any remove in a dry run fails the test.
        for name in ("remove", "unlink", "rmdir"):
            p = mock.patch.object(os, name, side_effect=AssertionError(f"os.{name} called"))
            p.start()
            self.addCleanup(p.stop)

    def docker_items(self, fake):
        return cleanup.classify_docker(cleanup.collect_docker(fake), self.cfg)

    def by(self, items, ident):
        return next(i for i in items if i.ident == ident or i.label == ident)

    def logfile(self, rel, days):
        p = self.home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
        t = (NOW - timedelta(days=days)).timestamp()
        os.utime(p, (t, t))
        return p


class DryRun(Base):
    def test_no_argument_issues_only_read_only_argv_and_removes_nothing(self):
        fake = Fake(images=[image("a", ["node:22"], ["node@sha256:" + H("1")])], containers=[container("c", "b", days=8)])
        out = mock.MagicMock()
        with mock.patch.object(cleanup.Path, "home", return_value=self.home):
            rc = cleanup.main([], run=fake, home=self.home, now=NOW, out=out)
        self.assertEqual(rc, 0)
        self.assertTrue(fake.calls)
        for argv in fake.calls:
            self.assertTrue(cleanup.is_read_only(argv), argv)
        saved = list((self.home / ".cache/command-center/cleanup").glob("dryrun-*.json"))
        self.assertEqual(len(saved), 1)
        self.assertEqual(stat.S_IMODE(os.stat(saved[0].parent).st_mode), 0o700)

    def test_each_tier1_item_prints_the_exact_argv_run_would_issue(self):
        fake = Fake(images=[image("a", digests=["x@sha256:" + H("1")])], containers=[container("c", "b", days=8)])
        report = cleanup.build_report(fake, self.cfg, statvfs=lambda p: mock.Mock(f_bavail=5, f_frsize=1024, f_blocks=10))
        text = cleanup.render(report)
        self.assertIn("would run: docker builder prune -f", text)
        self.assertIn("would run: docker rmi " + H("a"), text)
        self.assertIn("would run: docker rm " + H("c"), text)
        self.assertIn("Nothing was removed", text)

    def test_any_argument_is_refused_in_pr1(self):
        for arg in (["--run"], ["--done"], ["x"], ["--help", "x"]):
            fake = Fake()
            self.assertEqual(cleanup.main(arg, run=fake, home=self.home), 2)
            self.assertEqual(fake.calls, [])
        out = mock.MagicMock()
        self.assertEqual(cleanup.main(["--help"], run=Fake(), home=self.home, out=out), 0)

    def test_read_only_gate_rejects_mutating_argv(self):
        for argv in (("docker", "builder", "prune", "-f"), ("docker", "rmi", H("a")), ("docker", "rm", "-f", H("a")),
                     ("docker", "inspect", "--type", "image", "short"), ("docker", "system", "prune"),
                     ("git", "-C", "/x", "worktree", "remove", "y")):
            self.assertFalse(cleanup.is_read_only(argv), argv)
            with self.assertRaises(ValueError):
                cleanup._ro(Fake(), argv)


class Tier1(Base):
    def test_c1_list_one_of_each_kind_and_the_kept_just_inside_the_line(self):
        fake = Fake(images=[image("a"), image("b", ["node:22"], ["node@sha256:" + H("1")]),
                            image("d", ["python:3"], ["python@sha256:" + H("2")])],
                    containers=[container("c", "e", days=8), container("f", "g", days=6),
                                container("h", "d", days=9, image_name="python:3", mounts=[{"Type": "bind"}])])
        items = self.docker_items(fake) + cleanup.classify_logs(self.cfg)
        t1 = {i.kind + ":" + i.ident for i in items if i.tier == "tier1"}
        self.assertIn("build-cache:build-cache", t1)
        self.assertIn("image:" + H("a"), t1)   # dangling, by full ID
        self.assertIn("image:" + H("b"), t1)   # RepoDigest, unused
        self.assertIn("container:" + H("c"), t1)  # finished 8 days ago
        self.assertNotIn("container:" + H("f"), t1)  # 6 days
        self.assertEqual(self.by(items, H("d")).tier, "kept")  # used by a stopped container

    def test_c1_logs_31_days_removed_29_kept(self):
        old = self.logfile(".npm/_logs/old.log", 31)
        new = self.logfile(".npm/_logs/new.log", 29)
        items = cleanup.classify_logs(self.cfg)
        self.assertEqual(self.by(items, str(old)).tier, "tier1")
        self.assertEqual(self.by(items, str(old)).argv, ("os.remove", str(old)))
        self.assertEqual(self.by(items, str(new)).tier, "kept")

    def test_c1_security_unknown_image_rollback_tag_and_container_guards(self):
        fake = Fake(images=[image("a", ["mystery:1"]), image("b", ["node:22", "samvision:pre-1"], ["node@sha256:" + H("1")])],
                    containers=[container("c", "x", days=9, mounts=[{"Type": "volume"}]),
                                container("d", "x", days=9, labels={"com.docker.compose.project": "p"}),
                                container("e", "x", days=9, image_name="postgres:16"),
                                container("f", "x", days=9, image_name="redis:7")])
        items = self.docker_items(fake)
        self.assertEqual(self.by(items, H("a")).tier, "jay")
        b = self.by(items, H("b"))
        self.assertEqual((b.tier, b.project, b.argv), ("lead", "samvision", None))
        for c in "cdef":
            self.assertNotEqual(self.by(items, H(c)).tier, "tier1", c)

    def test_c1_argv_set_is_exactly_the_three_docker_forms_and_os_remove(self):
        fake = Fake(images=[image("a"), image("b", ["node:22"], ["node@sha256:" + H("1")])],
                    containers=[container("c", "z", days=9)])
        self.logfile(".copilot/logs/a.log", 40)
        items = self.docker_items(fake) + cleanup.classify_logs(self.cfg)
        shapes = set()
        for i in items:
            if i.argv:
                a = i.argv
                if a[0] == "docker":
                    if a[1] in ("rmi", "rm"):
                        self.assertEqual(len(a), 3)
                        self.assertRegex(a[2], r"^[0-9a-f]{64}$")
                    shapes.add(a[:2] if a[1] != "builder" else a)
                    if a[1] != "builder":  # the one fixed prune form carries -f by design
                        for bad in ("-a", "--all", "-f", "--force", "-v", "--volumes", "volume", "system", "compose", "sudo"):
                            self.assertNotIn(bad, a)
                else:
                    self.assertEqual(a[0], "os.remove")
                    shapes.add(a[:1])
        self.assertEqual(shapes, {("docker", "builder", "prune", "-f"), ("docker", "rmi"), ("docker", "rm"), ("os.remove",)})

    def test_c1_short_or_malformed_id_is_never_a_candidate(self):
        bad = image("a")
        bad["Id"] = "sha256:abc123"
        # A short ID never reaches inspect, so it is never classified, let alone given a command.
        items = self.docker_items(Fake(images=[bad], cache=False))
        self.assertEqual([i for i in items if i.argv], [])
        direct = cleanup._classify_image(bad, {}, self.cfg)
        self.assertEqual((direct.tier, direct.argv), ("jay", None))

    def test_c1_env_pins_docker_host_and_drops_context(self):
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "tcp://evil:2375", "DOCKER_CONTEXT": "evil"}), \
                mock.patch.object(cleanup.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="")
            cleanup.real_runner(("docker", "system", "df", "--format", "{{json .}}"))
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["DOCKER_HOST"], "unix:///var/run/docker.sock")
        self.assertNotIn("DOCKER_CONTEXT", env)
        self.assertEqual(run.call_args.args[0][0], "/usr/bin/docker")
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_c1_logs_symlinks_are_not_followed_and_nothing_outside_is_listed(self):
        secret = self.dirs["backups"] / "db.sql"
        secret.write_text("x")
        t = (NOW - timedelta(days=90)).timestamp()
        os.utime(secret, (t, t))
        folder = self.home / ".npm" / "_logs"
        folder.mkdir(parents=True)
        os.symlink(secret, folder / "link.log")
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        (outside / "old.log").write_text("x")
        os.utime(outside / "old.log", (t, t))
        os.symlink(outside, folder / "subdir")
        items = cleanup.classify_logs(self.cfg)
        self.assertEqual([i for i in items if i.tier == "tier1"], [])
        self.assertTrue(all(str(secret) not in (i.argv or ()) for i in items))
        # The backups tree is a protected path even for a real file named like a log.
        self.assertTrue(cleanup.path_refused(str(secret), self.cfg))


class Safety(Base):
    def setUp(self):
        super().setUp()
        self.src = (REPO / "server/ccd/cleanup.py").read_text()
        self.tree = ast.parse(self.src)

    def test_c1_no_delete_path_and_no_shell_in_cleanup_py(self):
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Call):
                f = n.func
                name = f"{f.value.id}.{f.attr}" if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else getattr(f, "id", "")
                self.assertNotIn(name, ("os.remove", "os.unlink", "os.system", "os.rmdir", "shutil.rmtree", "shutil.move",
                                        "os.rename", "os.popen"), name)
                for kw in n.keywords:
                    self.assertNotEqual(kw.arg, "shell")
            if isinstance(n, ast.Attribute):
                self.assertNotIn(n.attr, ("rmtree", "unlink", "rmdir", "remove"))
        for n in ast.walk(self.tree):
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in n.names] + [getattr(n, "module", None) or ""]
                self.assertNotIn("shutil", mods)

    def test_c1_no_ccd_module_imports_cleanup(self):
        for p in (REPO / "server" / "ccd").rglob("*.py"):
            if p.name == "cleanup.py":
                continue
            for n in ast.walk(ast.parse(p.read_text())):
                if isinstance(n, ast.Import):
                    self.assertNotIn("cleanup", [a.name.split(".")[-1] for a in n.names], p.name)
                if isinstance(n, ast.ImportFrom):
                    self.assertNotEqual((n.module or "").split(".")[-1], "cleanup", p.name)
                    self.assertNotIn("cleanup", [a.name for a in n.names], p.name)

    def test_c3_no_schedule_anywhere_in_cleanup(self):
        wrapper = (REPO / "scripts/cc-cleanup").read_text()
        for text in (self.src, wrapper):
            for word in ("crontab", "systemd", "timer", "schedule", "threading", "sched", "cron"):
                self.assertNotIn(word, text.lower().replace("scheduled job", ""), word)

    def test_wrapper_takes_no_path_or_command_from_argparse(self):
        self.assertNotIn("argparse", self.src)


class Mfe(Base):
    def test_c2_mfe_container_image_volume_and_root_are_never_tier1(self):
        fake = Fake(images=[image("a", digests=["mfe@sha256:" + H("1")]), image("b", ["myfamilyexpenses-web:1"], ["x@sha256:" + H("2")])],
                    containers=[container("c", "z", name="mfe-db-1", days=40), container("d", "z", days=40, labels={"app": "MyFamilyExpenses"}),
                                container("e", "z", days=40, image_name="mfe-api:1")],
                    volumes=["mfe_pgdata", "other"])
        items = self.docker_items(fake)
        for ident in (H("a"), H("b"), H("c"), H("d"), H("e"), "mfe_pgdata"):
            it = self.by(items, ident)
            self.assertNotEqual(it.tier, "tier1", ident)
            self.assertIsNone(it.argv)
        self.assertEqual(self.by(items, "other").tier, "jay")

    def test_c2_file_under_the_mfe_root_is_refused_and_listed_for_jay(self):
        f = self.dirs["mfe"] / "data.csv"
        f.write_text("x")
        self.assertTrue(cleanup.path_refused(str(f), self.cfg))
        # What the report does with it: the MFE root is listed for Jay, and a log symlink into it is never tier 1.
        root = self.by(cleanup.classify_roots(self.cfg), str(self.dirs["mfe"]))
        self.assertEqual((root.tier, root.argv), ("jay", None))
        folder = self.home / ".npm" / "_logs"
        folder.mkdir(parents=True)
        os.symlink(f, folder / "old.log")
        self.assertEqual([i for i in cleanup.classify_logs(self.cfg) if i.tier == "tier1"], [])

    def test_c2_labelled_images_are_never_tier1_whatever_the_label_says(self):
        compose = {"com.docker.compose.project": "someapp"}
        fake = Fake(images=[image("a", labels={"com.docker.compose.project": "myfamilyexpenses"}),   # dangling, MFE compose
                            image("b", labels={"app": "MyFamilyExpenses"}),                          # dangling, MFE label
                            image("c", labels=compose),                                              # dangling, compose label
                            image("d", ["node:22"], ["node@sha256:" + H("1")], labels=compose),      # re-pullable but compose
                            image("e", ["node:22"], ["node@sha256:" + H("1")], labels={"org.x": "mfe-api"}),
                            image("f", labels={"com.docker.compose.project": "commandcenter"}),
                            image("7")],                                                             # control: plain dangling
                    cache=False)
        items = self.docker_items(fake)
        for c in "abcdef":
            it = self.by(items, H(c))
            self.assertNotEqual(it.tier, "tier1", c)
            self.assertIsNone(it.argv, c)
        for c in "abe":
            self.assertEqual(self.by(items, H(c)).tier, "jay", c)
        self.assertEqual(self.by(items, H("c")).tier, "jay")      # no project: Jay decides
        self.assertEqual(self.by(items, H("f")).tier, "lead")     # a lead's own compose project
        self.assertEqual(self.by(items, H("7")).tier, "tier1")

    def test_c2_nothing_with_an_mfe_or_compose_label_or_under_the_mfe_root_is_tier1_in_the_report(self):
        (self.dirs["mfe"] / "x.log").write_text("x")
        t = (NOW - timedelta(days=90)).timestamp()
        os.utime(self.dirs["mfe"] / "x.log", (t, t))
        folder = self.home / ".npm" / "_logs"
        folder.mkdir(parents=True)
        os.symlink(self.dirs["mfe"] / "x.log", folder / "mfe.log")
        compose = {"com.docker.compose.project": "p"}
        fake = Fake(images=[image("a", labels={"com.docker.compose.project": "myfamilyexpenses"}), image("b", labels=compose),
                            image("c", ["mfe-web:1"], ["mfe-web@sha256:" + H("1")])],
                    containers=[container("d", "z", days=40, labels=compose),
                                container("e", "z", days=40, labels={"app": "mfe"})],
                    volumes=["mfe_pgdata", "p_data"])
        report = cleanup.build_report(fake, self.cfg, statvfs=lambda p: mock.Mock(f_bavail=5, f_frsize=1024, f_blocks=10))
        for i in report["items"]:
            if i.tier == "tier1":
                # Every fixture above is MFE, compose or under the MFE root: only the build cache may be tier 1.
                self.assertEqual(i.kind, "build-cache", f"tier 1 must hold nothing labelled for MFE or compose, or under the MFE root: {i}")

    def test_c2_mfe_backups_by_age_and_never_tier1(self):
        for name, days in (("mfe-5mo.dump", 150), ("mfe-7mo.dump", 215)):
            p = self.dirs["backups"] / name
            p.write_text("x")
            t = (NOW - timedelta(days=days)).timestamp()
            os.utime(p, (t, t))
        items = cleanup.classify_backups(self.cfg)
        young, old = self.by(items, str(self.dirs["backups"] / "mfe-5mo.dump")), self.by(items, str(self.dirs["backups"] / "mfe-7mo.dump"))
        self.assertEqual((young.tier, old.tier), ("kept", "mfe-backup"))
        self.assertIn("under 6 months", young.reason)
        self.assertIn("over 6 months, only if absolutely needed", old.reason)
        self.assertTrue(all(i.argv is None for i in items))

    def test_c2_mfe_is_not_asked_of_git(self):
        fake = Fake()
        cleanup.classify_worktrees(fake, self.cfg)
        self.assertNotIn(str(self.dirs["mfe"]), [c[2] for c in fake.calls if c[0] == "git"])
        self.assertNotIn(str(self.dirs["gz"]), [c[2] for c in fake.calls if c[0] == "git"])


class Tiers(Base):
    def test_c2_project_items_ask_the_lead_with_no_names_inside_samvision(self):
        wt = f"worktree {self.dirs['sv']}\n\nworktree {self.dirs['sv']}/agent-secret-name\n\nworktree {self.dirs['cc']}\n\nworktree {self.dirs['cc']}/.claude/worktrees/agent-1\n"
        fake = Fake(worktrees={str(self.dirs["sv"]): wt.split("\n\nworktree " + str(self.dirs["cc"]))[0],
                               str(self.dirs["cc"]): f"worktree {self.dirs['cc']}\n\nworktree {self.dirs['cc']}/.claude/worktrees/agent-1\n"})
        items = cleanup.classify_worktrees(fake, self.cfg)
        self.assertTrue(items and all(i.tier == "lead" and i.argv is None for i in items))
        self.assertFalse(any("agent-secret-name" in i.label for i in items))
        self.assertTrue(any("agent-1" in i.label for i in items))
        # SamVision shows its root only; the other project shows its worktree path (docs/SECURITY.md says the same).
        self.assertEqual({i.label for i in items if i.project == "samvision"}, {str(self.dirs["sv"])})
        p = self.by(cleanup.classify_roots(self.cfg), str(self.dirs["cc"]))
        self.assertEqual((p.tier, p.project, p.label), ("lead", "commandcenter", str(self.dirs["cc"])))
        rollback = self.docker_items(Fake(images=[image("a", ["commandcenter:pre-9"], ["x@sha256:" + H("1")])], cache=False))[0]
        self.assertEqual((rollback.tier, rollback.project), ("lead", "commandcenter"))

    def test_c3_volume_postgres_backups_gauzemate_unknown_image_and_journald_ask_jay(self):
        fake = Fake(images=[image("a", ["gauzemate-web:1"], ["x@sha256:" + H("1")]), image("b", ["mystery:1"])],
                    containers=[container("c", "z", days=30, image_name="postgres:16")], volumes=["appdata"], cache=False)
        items = self.docker_items(fake) + cleanup.classify_roots(self.cfg) + cleanup.classify_backups(self.cfg)
        for ident in (H("a"), H("b"), H("c"), "appdata", "journald"):
            self.assertEqual(self.by(items, ident).tier, "jay", ident)
        (self.dirs["backups"] / "pg.dump").write_text("x")
        self.assertEqual(self.by(cleanup.classify_backups(self.cfg), str(self.dirs["backups"] / "pg.dump")).tier, "jay")
        self.assertEqual(self.by(items, str(self.dirs["gz"])).tier, "jay")   # the GauzeMate root

    def test_c3_two_tiers_land_in_the_stricter_one(self):
        self.assertEqual(cleanup.stricter("tier1", "lead"), "lead")
        self.assertEqual(cleanup.stricter("jay", "lead"), "jay")
        self.assertEqual(cleanup.stricter("mfe-backup", "jay"), "mfe-backup")
        # A tag for a lead's project plus a client project tag on one ID: Jay's tier wins.
        items = self.docker_items(Fake(images=[image("a", ["samvision:pre-1", "gauzemate:1"], ["x@sha256:" + H("1")])], cache=False))
        self.assertEqual(items[0].tier, "jay")

    def test_c4_private_and_backup_paths_and_symlinks_are_refused(self):
        for base in ("private", "backups", "hbackups"):
            f = self.dirs[base] / "f.txt"
            f.write_text("x")
            self.assertTrue(cleanup.path_refused(str(f), self.cfg), base)
            link = self.tmp / f"link-{base}"
            os.symlink(f, link)
            self.assertTrue(cleanup.path_refused(str(link), self.cfg), base)
        odd = self.tmp / "nightly-backup-2026"
        odd.mkdir()
        self.assertTrue(cleanup.path_refused(str(odd / "a"), self.cfg))
        self.assertFalse(cleanup.path_refused(str(self.home / "x.log"), self.cfg))
        self.assertEqual(self.by(cleanup.classify_roots(self.cfg), str(self.dirs["private"])).tier, "jay")
        # A log symlink into a private or backup tree is never a tier 1 candidate. This covers only the
        # symlink-not-followed rule; the path_refused guard in classify_logs is covered by the next test.
        folder = self.home / ".npm" / "_logs"
        folder.mkdir(parents=True)
        for base in ("private", "backups"):
            os.symlink(self.dirs[base] / "f.txt", folder / f"{base}.log")
        self.assertEqual([i for i in cleanup.classify_logs(self.cfg) if i.tier == "tier1"], [])

    def test_c4_old_regular_log_in_a_private_or_backup_folder_is_never_listed(self):
        # Regular files inside the log folder, so only path_refused in classify_logs can stop them (the
        # symlink rule and the age rule both let them through: they are 40 days old and really inside).
        folder = self.home / ".npm" / "_logs"
        guarded = {"private": folder / "priv", "backup_dirs": folder / "saved", "name": folder / "nightly-backup"}
        for d in guarded.values():
            d.mkdir(parents=True)
            (d / "old.log").write_text("x")
            t = (NOW - timedelta(days=40)).timestamp()
            os.utime(d / "old.log", (t, t))
        cfg = cleanup.Config(home=self.home, now=NOW, private=(str(guarded["private"]),),
                             backup_dirs=(str(guarded["backup_dirs"]),), mfe_root=str(self.dirs["mfe"]),
                             roots=self.cfg.roots)
        items = cleanup.classify_logs(cfg)
        for d in guarded.values():
            hit = self.by(items, str(d / "old.log"))
            self.assertEqual((hit.tier, hit.argv), ("kept", None), d)
            self.assertIn("path refused", hit.reason)
        self.assertEqual([i for i in items if i.tier == "tier1"], [])
        # The guard is what stops them: with it off, the same files become tier 1.
        with mock.patch.object(cleanup, "path_refused", return_value=False):
            off = cleanup.classify_logs(cfg)
        self.assertEqual(len([i for i in off if i.tier == "tier1"]), len(guarded))

    def test_c4_private_listing_shows_no_file_names(self):
        (self.dirs["private"] / "secret-name.txt").write_text("x")
        items = cleanup.classify_roots(self.cfg)
        text = " ".join(i.label + i.reason for i in items)
        self.assertNotIn("secret-name", text)


class Registry(Base):
    def test_projects_words_and_roots_come_from_the_registry_not_from_cleanup(self):
        src = (REPO / "server/ccd/cleanup.py").read_text()
        for hardcoded in ("/srv/server/repos/MyFamilyExpenses", "JAY_PROJECTS", "PROJECT_WORDS", "MFE_WORDS"):
            self.assertNotIn(hardcoded, src)
        self.assertEqual(cleanup.data_hold_keys(), ("mfe",))
        self.assertEqual(cleanup._project_of("lifeops-web:1"), "gyst")   # the one alias, kept with a why-comment

    def test_a_new_client_class_row_lands_in_jay(self):
        row = {"name": "Acme Portal", "prefix": "ACME", "legacy": (), "root": str(self.tmp / "acme"), "class": "client"}
        with mock.patch.dict(cleanup.registry.PROJECTS, {"acme": row}):
            self.cfg.roots["acme"] = row["root"]
            fake = Fake(images=[image("a", ["acme-portal:1"], ["acme-portal@sha256:" + H("1")])], cache=False)
            self.assertEqual(self.by(self.docker_items(fake), H("a")).tier, "jay")
            self.assertEqual(self.by(cleanup.classify_roots(self.cfg), row["root"]).tier, "jay")
            fake = Fake()
            cleanup.classify_worktrees(fake, self.cfg)
            self.assertNotIn(row["root"], [c[2] for c in fake.calls if c[0] == "git"])   # no git into a client's tree

    def test_live_config_fails_closed_when_the_registry_has_no_mfe_root(self):
        no_mfe = {k: v for k, v in cleanup.registry.PROJECTS.items() if k != "mfe"}
        with mock.patch.object(cleanup.registry, "PROJECTS", no_mfe):
            with self.assertRaises(RuntimeError):
                cleanup.Config.live(home=self.home, now=NOW)
            err = mock.MagicMock()
            with mock.patch.object(cleanup.sys, "stderr", err):
                self.assertEqual(cleanup.main([], run=Fake(), home=self.home, now=NOW, out=mock.MagicMock()), 2)
        self.assertEqual(cleanup.Config.live(home=self.home, now=NOW).mfe_root, cleanup.registry.root_of("mfe"))


class ReadFailures(Base):
    def test_a_failed_docker_read_is_a_visible_failure_not_an_empty_report(self):
        fake = Fake(images=[image("a")], fail={("docker", "images"): 1, ("docker", "ps"): 1})
        report = cleanup.build_report(fake, self.cfg, statvfs=lambda p: mock.Mock(f_bavail=5, f_frsize=1024, f_blocks=10))
        self.assertEqual(len(report["failures"]), 2)
        text = cleanup.render(report)
        self.assertIn("READING FAILED (2)", text)
        self.assertIn("failed: docker images -a -q --no-trunc (exit 1)", text)
        self.assertIn("NOT an empty disk", text)
        out = mock.MagicMock()
        self.assertEqual(cleanup.main([], run=fake, home=self.home, now=NOW, out=out,
                                      statvfs=lambda p: mock.Mock(f_bavail=5, f_frsize=1024, f_blocks=10)), 1)
        saved = json.loads(next((self.home / ".cache/command-center/cleanup").glob("dryrun-*.json")).read_text())
        self.assertEqual(len(saved["failures"]), 2)

    def test_one_vanished_id_does_not_drop_the_other_images(self):
        fake = Fake(images=[image("a"), image("b")], fail={("docker", "inspect", "--type", "image"): 1}, cache=False)
        data = cleanup.collect_docker(fake)
        self.assertEqual(len(data["images"]), 2)
        self.assertEqual(len(data["failures"]), 1)
        self.assertNotIn(H("a"), data["failures"][0])   # the line names the command, not the IDs

    def test_a_runner_that_raises_is_a_failure_and_a_clean_read_has_none(self):
        def boom(argv):
            raise FileNotFoundError("docker")
        self.assertEqual(len(cleanup.collect_docker(boom)["failures"]), 4)
        self.assertEqual(cleanup.collect_docker(Fake(images=[image("a")]))["failures"], [])


class Digests(Base):
    def test_every_tag_needs_a_digest_for_its_own_repository(self):
        fake = Fake(images=[image("a", ["node:22", "myapp:local"], ["node@sha256:" + H("1")]),    # a digest for node only
                            image("b", ["node:22", "node:lts"], ["node@sha256:" + H("1")]),
                            image("c", ["reg.example:5000/app:1"], ["reg.example:5000/app@sha256:" + H("2")])],
                    cache=False)
        items = self.docker_items(fake)
        a = self.by(items, H("a"))
        self.assertEqual((a.tier, a.argv), ("jay", None))
        self.assertIn("myapp:local", a.reason)
        self.assertEqual(self.by(items, H("b")).tier, "tier1")
        self.assertEqual(self.by(items, H("c")).tier, "tier1")   # a registry port's colon is not a tag colon


class Docs(unittest.TestCase):
    def test_wrapper_is_executable_and_thin(self):
        p = REPO / "scripts" / "cc-cleanup"
        self.assertTrue(os.access(p, os.X_OK))
        self.assertIn("cleanup.main()", p.read_text())
        self.assertTrue(re.search(r"^#!/usr/bin/env python3", p.read_text()))


if __name__ == "__main__":
    unittest.main()
