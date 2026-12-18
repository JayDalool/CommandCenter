"""scripts/go-live.sh (CC-030): deploys origin/main by default, other branches only with --i-know.

Every run is against a throw-away clone (CC_REPO), a temp HOME and CCD_DATA_DIR, and PATH shims for
systemctl, curl and go that leave a marker and fail. Only --dry-run and refusal paths are exercised, so no
deploy step (pip, deploy-web.sh, ccd restart) ever runs.
"""
import json
import os
import shutil
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "go-live.sh"


class RehearsalRunbookTest(unittest.TestCase):
    def test_step_four_only_initializes_a_new_rehearsal_database(self):
        runbook = SCRIPT.parents[1] / "docs" / "runbooks" / "go-live-rehearsal.md"
        step = runbook.read_text(encoding="utf-8").split("\n4. ", 1)[1].split("\n5. ", 1)[0]
        self.assertIn("Never copy the live `tasks.db`", step)
        # CC-133: pin the commands so the rehearsal cannot silently regain a live DB input.
        self.assertEqual(step.count("```bash"), 1)
        commands = step.split("```bash", 1)[1].split("```", 1)[0]
        self.assertEqual([line.strip() for line in commands.strip().splitlines()], [
            "rehearsal_root='/var/tmp/<name>'",
            'export HOME="$rehearsal_root/home" CCD_DATA_DIR="$rehearsal_root/data"',
            'mkdir -m 700 -- "$HOME" "$CCD_DATA_DIR" &&',
            '(umask 077; python3 -I -c \'import sqlite3, sys; sqlite3.connect(sys.argv[1]).execute("VACUUM")\' '
            '"$CCD_DATA_DIR/tasks.db")',
        ])


GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}


def git(cwd, *args):
    env = dict(os.environ, **GIT_ENV)
    r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


CI_GATE = Path(__file__).resolve().parent.parent / "ccd" / "ci_gate.py"


GH_STUB = r"""#!/bin/sh
echo "$@" >> "${CI_STUB_LOG:-/dev/null}"
case "$*" in
  *"/runs?"*)
    sha=$(printf '%s' "$*" | sed -n 's/.*head_sha=\([0-9a-f]*\).*/\1/p')
    if [ "${CI_STUB_MODE:-green}" = none ]; then echo '{"workflow_runs":[]}'; exit 0; fi
    concl=success; [ "${CI_STUB_MODE:-green}" = red ] && concl=failure
    printf '{"workflow_runs":[{"id":1,"head_sha":"%s","event":"push","head_branch":"main","status":"completed","conclusion":"%s","run_number":1,"run_attempt":1}]}' "$sha" "$concl"
    ;;
  *"/jobs?"*)
    bc=success; [ "${CI_STUB_MODE:-green}" = red ] && bc=failure
    printf '{"jobs":[{"name":"backend","status":"completed","conclusion":"%s"},{"name":"web","status":"completed","conclusion":"success"}]}' "$bc"
    ;;
  *) exit 1 ;;
esac
"""


class GoLiveBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="go-live-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.data = self.tmp / "data"
        self.markers = self.tmp / "markers"
        for d in (self.home, self.data, self.markers):
            d.mkdir()
        # shims: each leaves a marker and fails
        self.shims = self.tmp / "shims"
        self.shims.mkdir()
        for name in ("systemctl", "curl", "go"):
            f = self.shims / name
            f.write_text(f'#!/bin/sh\necho "$@" >> "{self.markers}/{name}"\nexit 1\n')
            f.chmod(0o755)
        # CC-129: a gh stub for the CI gate. CI_STUB_MODE: green (default: a backend+web pair on the asked sha),
        # red (backend failed), none (no run). Only GET reads; anything else fails.
        gh = self.shims / "gh"
        gh.write_text(GH_STUB)
        gh.chmod(0o755)
        # bare origin, the live checkout (CC_REPO) and a second clone that plays "the reviewers merging"
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.repo = self.tmp / "live"
        git(self.tmp, "clone", "-q", str(self.origin), str(self.repo))
        git(self.repo, "checkout", "-q", "-b", "main")
        scripts = self.repo / "scripts"
        scripts.mkdir()
        for name in ("deploy-web.sh", "install-claude-commands.sh"):
            f = scripts / name
            f.write_text(f'#!/bin/sh\necho ran >> "{self.markers}/{name}"\n')
            f.chmod(0o755)
        # CC-129: the gate runs from the live checkout before the switch, so the clone carries the real ci_gate.py.
        (self.repo / "server" / "ccd").mkdir(parents=True)
        (self.repo / "server" / "ccd" / "ci_gate.py").write_text(CI_GATE.read_text())
        (self.repo / "app.txt").write_text("one\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "initial")
        git(self.repo, "push", "-q", "-u", "origin", "main")
        self.other = self.tmp / "other"
        git(self.tmp, "clone", "-q", str(self.origin), str(self.other))
        self.release(self.head())   # a previous release is recorded unless a test removes it (CC-063)

    def push_main(self, subject):
        git(self.other, "checkout", "-q", "main")
        git(self.other, "commit", "-q", "--allow-empty", "-m", subject)
        git(self.other, "push", "-q", "origin", "main")
        return git(self.other, "rev-parse", "HEAD")

    def push_feature(self, subject):
        git(self.other, "checkout", "-q", "-B", "feature", "origin/main")
        git(self.other, "commit", "-q", "--allow-empty", "-m", subject)
        git(self.other, "push", "-q", "origin", "feature")
        return git(self.other, "rev-parse", "HEAD")

    def run_script(self, *args):
        env = {
            "PATH": f"{self.shims}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "CCD_DATA_DIR": str(self.data),
            "CC_REPO": str(self.repo),
            "CCD_LAUNCHER_DIR": str(self.tmp / "launcher"),
        }
        env.update(GIT_ENV)
        env.update(getattr(self, "extra_env", {}))
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, cwd=self.tmp,
                              capture_output=True, text=True, timeout=60)

    def head(self):
        return git(self.repo, "rev-parse", "HEAD")

    def assert_untouched(self, before):
        self.assertEqual(self.head(), before)
        self.assertEqual(os.listdir(self.markers), [], "a deploy step or shim ran")
        self.assertFalse((self.home / "command-center").exists(), "go-live wrote under HOME")

    def refs(self):
        return git(self.repo, "for-each-ref"), git(self.origin, "for-each-ref")

    def release(self, sha, suffix=""):
        """Point the UI release ccd serves at <sha>, named the way deploy-web.sh names it, with its index.html."""
        web = self.home / ".local" / "share" / "command-center" / "web"
        name = f"20261012T000000Z-{sha[:7]}{suffix}"
        (web / "releases" / name).mkdir(parents=True, exist_ok=True)
        (web / "releases" / name / "index.html").write_text("<html></html>")
        (web / "current").unlink(missing_ok=True)
        (web / "current").symlink_to(f"releases/{name}")


class GoLiveTest(GoLiveBase):
    def test_syntax(self):
        r = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_default_dry_run_targets_origin_main(self):
        before = self.head()
        new = self.push_main("brand new reviewed change")
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"== deploying main @ {new}", r.stdout)
        self.assertIn("brand new reviewed change", r.stdout)
        self.assertIn("Rollback would be:", r.stdout)
        self.assertIn(str(self.repo), r.stdout)  # the script really used CC_REPO
        self.assertNotIn("NOT main", r.stdout)
        self.assert_untouched(before)

    def test_a_already_at_target(self):
        before = self.head()
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("(already at target)", r.stdout)
        self.assert_untouched(before)

    def test_e_backup_dir_override_is_used_and_default_is_unchanged(self):
        # CC-063: a rehearsal names its own backup folder; with nothing set, the live default is kept.
        before = self.head()
        custom = self.tmp / "rehearsal-backups"
        self.extra_env = {"CCD_BACKUP_DIR": str(custom)}
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(str(custom), r.stdout)
        self.assertNotIn(str(self.home / "command-center" / "backups"), r.stdout)
        self.extra_env = {}
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(str(self.home / "command-center" / "backups"), r.stdout)
        self.assert_untouched(before)

    def _real_run_setup(self):
        """A real run reaches the backup and the release check. The venv python is a symlink to this interpreter;
        pip and python3 are shims that record their arguments (the release check is never run for real)."""
        import sqlite3
        db = sqlite3.connect(str(self.data / "tasks.db"))
        db.execute("create table t (x)")
        db.commit()
        db.close()
        venv = self.repo / "server" / ".venv" / "bin"
        venv.mkdir(parents=True)
        os.symlink(sys.executable, venv / "python")
        # go-live runs server/.venv/bin/pip by path; release_check runs `python3` from PATH.
        pip = venv / "pip"
        pip.write_text(f'#!/bin/sh\necho "$@" >> "{self.markers}/pip"\nexit 0\n')
        pip.chmod(0o755)
        f = self.shims / "python3"
        f.write_text(f'#!/bin/sh\necho "$@" >> "{self.markers}/python3"\nexit 0\n')
        f.chmod(0o755)

    def test_f_real_run_writes_the_backup_only_to_the_override(self):
        # CC-063 review: a real run reaches the backup step and writes it to CCD_BACKUP_DIR; the default folder must
        # not appear. The run goes on past the backup to the release-check shim (python3), then exits 1 because the
        # restart failed (the systemctl shim fails); the test checks that exit, not the restart.
        self._real_run_setup()
        custom = self.tmp / "rehearsal-backups"
        self.extra_env = {"CCD_BACKUP_DIR": str(custom)}
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(any(custom.glob("tasks.db.pre-main-*")), list(custom.glob("*")) if custom.exists() else "none")
        self.assertFalse((self.home / "command-center" / "backups").exists())
        self.extra_env = {}

    def test_h_release_log_uses_the_deploy_dir_override_or_the_default(self):
        # CC-123 review: --log-file must be the override when CCD_DEPLOY_DIR is set, and the live default when not.
        self._real_run_setup()
        custom = self.tmp / "rehearsal-deploys"
        self.extra_env = {"CCD_DEPLOY_DIR": str(custom), "CCD_BACKUP_DIR": str(self.tmp / "b1")}
        r = self.run_script()
        self.assertTrue((self.markers / "python3").exists(), r.stdout + r.stderr)
        log = (self.markers / "python3").read_text()
        self.assertIn(f"--log-file {custom}/releases.jsonl", log)
        self.assertNotIn(str(self.home / "command-center" / "deploys"), log)
        (self.markers / "python3").unlink()
        self.extra_env = {"CCD_BACKUP_DIR": str(self.tmp / "b2")}
        self.run_script()
        log = (self.markers / "python3").read_text()
        self.assertIn(f"--log-file {self.home / 'command-center' / 'deploys' / 'commandcenter'}/releases.jsonl", log)
        self.extra_env = {}

    def test_g_empty_or_relative_backup_dir_is_refused(self):
        before = self.head()
        for name in ("CCD_BACKUP_DIR", "CCD_DEPLOY_DIR"):
            for value in ("", "relative/dir"):
                with self.subTest(name=name, value=value):
                    self.extra_env = {name: value}
                    r = self.run_script("--dry-run")
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertIn(f"{name} must be an absolute path", r.stderr)
        self.extra_env = {}
        self.assert_untouched(before)

    def test_b_bare_word_is_usage_error(self):
        before = self.head()
        r = self.run_script("feature")
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage:", r.stderr)
        self.assert_untouched(before)

    def test_b_branch_without_value_is_usage_error(self):
        before = self.head()
        r = self.run_script("--branch")
        self.assertEqual(r.returncode, 2)
        self.assert_untouched(before)

    def test_cc128_a_launch_id_must_be_exactly_32_lowercase_hex_or_nothing_changes(self):
        before = self.head()
        for bad in ("", "abc", "G" * 32, "A" * 32, "a" * 31, "a" * 33, "-" + "a" * 31, "a" * 32 + "\n", "a b"):
            r = self.run_script("--dry-run", "--launch-id", bad)
            self.assertEqual(r.returncode, 2, (bad, r.stdout, r.stderr))
            self.assertIn("usage:", r.stderr)
        r = self.run_script("--dry-run", "--launch-id")
        self.assertEqual(r.returncode, 2)
        self.assert_untouched(before)
        r = self.run_script("--dry-run", "--launch-id", "0123456789abcdef" * 2)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_c_other_branch_needs_i_know(self):
        before = self.head()
        self.push_feature("risky change")
        r = self.run_script("--branch", "feature")
        self.assertEqual(r.returncode, 2)
        self.assertIn("go-live: feature is not main; deploy only reviewed main, or add --i-know", r.stderr)
        self.assert_untouched(before)

    def test_d_other_branch_with_i_know_dry_run_warns(self):
        before = self.head()
        feat = self.push_feature("risky change")
        r = self.run_script("--branch", "feature", "--i-know", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"== deploying feature @ {feat}", r.stdout)
        self.assertIn("NOT main", r.stdout)
        self.assertIn("risky change", r.stdout)
        self.assert_untouched(before)

    def test_e_rollback_is_a_runbook_pointer_never_commands(self):
        # Q220: printed rollback commands were unsafe (an old release on a newer database, a failing step not
        # stopping the rest), so go-live names the runbook and nothing else.
        full = self.head()
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = r.stdout.split("Rollback would be:")[1]
        self.assertIn("docs/runbooks/", text)
        self.assertIn("https://github.com/JayDalool/CommandCenter/tree/main/docs/runbooks", text)
        self.assertTrue((SCRIPT.parents[1] / "docs" / "runbooks").is_dir())
        for banned in ("git switch", "ln -sfn", "pip install", "migration_safety", "systemctl", "deploy-web.sh", "cp "):
            self.assertNotIn(banned, text)
        self.assert_untouched(full)

    def test_the_script_source_prints_no_rollback_commands(self):
        script = SCRIPT.read_text()
        for banned in ("switch --detach", "ln -sfn $PREV", "stop ccd", "migration_safety rollback", "PREV_SCHEMA"):
            self.assertNotIn(banned, script)

    def test_f_diverged_local_main_is_refused(self):
        self.push_main("origin side")
        (self.repo / "app.txt").write_text("local only\n")
        git(self.repo, "commit", "-q", "-am", "local side")
        before = self.head()
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn("local main has diverged", r.stderr)
        self.assert_untouched(before)

    def test_g_dirty_tracked_file_is_refused(self):
        (self.repo / "app.txt").write_text("edited\n")
        before = self.head()
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 1)
        self.assertIn("uncommitted changes", r.stderr)
        self.assert_untouched(before)

    def test_h_refspec_branch_values_are_refused_and_change_no_refs(self):
        self.push_feature("feature work")
        before = self.head()
        refs = self.refs()
        for value in ("main:refs/heads/x", "feature:refs/remotes/origin/main", "main:"):
            for extra in ((), ("--dry-run",)):
                with self.subTest(value=value, extra=extra):
                    r = self.run_script("--branch", value, "--i-know", *extra)
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertIn("usage:", r.stderr)
                    self.assertNotIn("== fetch", r.stdout)
                    self.assertEqual(self.refs(), refs)
                    self.assert_untouched(before)

    def test_i_other_invalid_branch_names_are_refused(self):
        before = self.head()
        refs = self.refs()
        for value in ("a..b", "a b", "x.lock", "a~1", "@{-1}", "feature/"):
            with self.subTest(value=value):
                r = self.run_script("--branch", value, "--i-know", "--dry-run")
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertEqual(self.refs()[0], refs[0])
                self.assert_untouched(before)

    def test_j_dry_run_lists_commits_leaving_live(self):
        git(self.repo, "switch", "-q", "-c", "work")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "only on the live checkout")
        before = self.head()
        self.release(before)
        new = self.push_main("arriving from main")
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"== deploying main @ {new}", r.stdout)
        arriving, leaving = r.stdout.split("leaving live:")
        self.assertIn("arriving from main", arriving)
        self.assertNotIn("only on the live checkout", arriving)
        self.assertIn("only on the live checkout", leaving.split("Rollback would be:")[0])
        self.assertNotIn("arriving from main", leaving)
        self.assert_untouched(before)

    def test_k_nothing_leaving_live_prints_none(self):
        before = self.head()
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("leaving live:\n(none)\n", r.stdout)
        self.assert_untouched(before)

    def test_m_rollback_names_what_is_live_when_the_checkout_was_pulled_ahead(self):
        # CC-051: a git pull in the live checkout moved HEAD past what ccd serves; the rollback named HEAD
        live = self.head()
        self.release(live)
        pulled = self.push_main("merged and pulled, never deployed")
        git(self.repo, "pull", "-q", "--ff-only")
        new = self.push_main("merged since")
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"note: the checkout is at {pulled[:12]} but live is {live[:12]}", r.stdout)
        arriving = r.stdout.split("leaving live:")[0]
        self.assertIn("merged and pulled, never deployed", arriving)  # not live yet, so it arrives
        self.assertIn("merged since", arriving)
        self.assertIn(f"== deploying main @ {new}", r.stdout)
        self.assert_untouched(pulled)

    def test_n_no_previous_release_is_said_never_guessed_from_head(self):
        # CC-063: web/current naming no commit used to fall back to HEAD, a guess that could roll back to the wrong code
        before = self.head()
        web = self.home / ".local" / "share" / "command-center" / "web"
        for label, setup in (
            ("no web/current", lambda: (web / "current").unlink()),
            ("a rev this checkout does not have", lambda: self.release("0" * 40)),
            ("a release with no index.html", lambda: (self.release(before), (web / "current").resolve().joinpath("index.html").unlink())),
            # Codex r4: a ref name in the revision slot (HEAD) used to resolve to the current commit, a made-up previous
            ("a ref name instead of a hex revision", lambda: ((web / "current").unlink(), (web / "releases" / "x-HEAD").mkdir(parents=True, exist_ok=True),
                                                              (web / "releases" / "x-HEAD" / "index.html").write_text("<html></html>"),
                                                              (web / "current").symlink_to("releases/x-HEAD"))),
            ("a name with no commit in it", lambda: ((web / "current").unlink(), (web / "current").symlink_to("releases/odd"))),
        ):
            with self.subTest(label):
                self.release(before)
                setup()
                r = self.run_script("--dry-run")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("no previous release is recorded", r.stdout)
                self.assertNotIn("git switch --detach", r.stdout)
        self.assert_untouched(before)

    def test_n_dirty_release_of_head_is_the_previous_release(self):
        before = self.head()
        self.release(before, "-dirty")
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("note:", r.stdout)
        self.assert_untouched(before)

    def test_l_feature_branch_fetch_updates_only_its_tracking_ref(self):
        feat = self.push_feature("risky change")
        before = self.head()
        main_ref = git(self.repo, "rev-parse", "refs/remotes/origin/main")
        r = self.run_script("--branch", "feature", "--i-know", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git(self.repo, "rev-parse", "refs/remotes/origin/feature"), feat)
        self.assertEqual(git(self.repo, "rev-parse", "refs/remotes/origin/main"), main_ref)
        self.assert_untouched(before)


class GoLiveRunTest(GoLiveBase):
    """A REAL go-live run (CC-063) in a throw-away clone, HOME and PATH of shims: systemctl, curl and the venv's
    pip and python record what they are asked and change nothing. The release check itself is a stub committed into
    the clone's server/ccd/, so these tests are about go-live's wiring (steps, exit codes, what it never does);
    test_release_check.py covers the check."""

    def setUp(self):
        super().setUp()
        t = self.tmp
        for name in ("systemctl", "curl", "go"):
            (self.shims / name).unlink()
        write(self.shims / "systemctl", f"""#!/bin/sh
echo "$@" >> "{self.markers}/systemctl"
case "$*" in
  *show*) cat "{t}/oldpid" 2>/dev/null; exit 0 ;;
  *restart*) exit "$(cat "{t}/restart_rc" 2>/dev/null || echo 0)" ;;
esac
exit 0
""")
        write(self.shims / "curl", f"""#!/bin/sh
echo "$@" >> "{self.markers}/curl"
cat "{t}/health.json" 2>/dev/null || exit 22
""")
        # committed into the clone, so "git switch" to a new main brings them along
        web = "$HOME/.local/share/command-center/web"
        write(self.repo / "scripts" / "deploy-web.sh", f"""#!/bin/sh
echo ran >> "{self.markers}/deploy-web.sh"
d="releases/20261101T000000Z-$(git rev-parse --short=7 HEAD)"
mkdir -p "{web}/$d" && echo '<html>new</html>' > "{web}/$d/index.html"
[ -f "{t}/noindex" ] && rm "{web}/$d/index.html"
ln -sfn "$d" "{web}/current"
""")
        (self.repo / "server" / "ccd").mkdir(parents=True, exist_ok=True)
        write(self.repo / "server" / "ccd" / "release_check.py", """import os, sys
args = sys.argv[1:]
with open(os.environ["STUB_MARKER"], "a") as f:
    f.write(" ".join(args) + "\\n")
with open(os.environ["STUB_MARKER"] + ".steps", "w") as f:
    f.write(open(args[args.index("--steps-file") + 1]).read())
print(os.environ.get("STUB_OUT", "release check: healthy"))
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
""")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "deploy stubs")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.other, "pull", "-q", "origin", "main")
        self.release(self.head())          # the live release is this commit
        # untracked venv shims
        venv = self.repo / "server" / ".venv" / "bin"
        venv.mkdir(parents=True)
        write(venv / "pip", f'#!/bin/sh\necho "$@" >> "{self.markers}/pip"\nexit "$(cat "{t}/pip_rc" 2>/dev/null || echo 0)"\n')
        write(venv / "python", f'#!/bin/sh\ncat "{t}/new_schema" 2>/dev/null; exit 0\n')
        (t / "oldpid").write_text("400\n")
        (t / "new_schema").write_text("15\n")
        (t / "health.json").write_text('{"tasks": {"schemaVersion": 14}, "herdr": {"ok": true}}')
        self.stub_marker = self.markers.parent / "stub-args"
        self.extra_env = {"STUB_MARKER": str(self.stub_marker)}

    def go(self, **env):
        self.extra_env.update({k: str(v) for k, v in env.items()})
        new = self.push_main("a new reviewed change")
        return new, self.run_script()

    def restarts(self):
        return [l for l in (self.markers / "systemctl").read_text().splitlines() if "restart" in l]

    def check_args(self):
        return self.stub_marker.read_text()

    def steps(self):
        return Path(str(self.stub_marker) + ".steps").read_text()

    def ship_launch_context(self):
        """The real launch_context.py, committed into the clone so go-live finds it where it does in production."""
        src = Path(__file__).resolve().parent.parent / "ccd" / "launch_context.py"
        (self.repo / "server" / "ccd" / "launch_context.py").write_text(src.read_text())
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "launch context")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.other, "pull", "-q", "origin", "main")

    def context_path(self):
        return self.home / "command-center" / "deploys" / "commandcenter" / "launch-context.json"

    def test_cc128_the_launch_context_names_the_branch_the_new_commit_the_old_one_and_the_web_release(self):
        # CC-128: ccd's auto-deploy policy reads this file at startup; a wrong field only costs the automatic records,
        # but a right one is what lets them happen, so go-live's arguments are pinned here.
        self.ship_launch_context()
        live = self.head()
        self.release(live)          # the live web release is the commit that carries launch_context.py
        new, r = self.go()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ctx = json.loads(self.context_path().read_text())
        self.assertEqual((ctx["v"], ctx["branch"], ctx["to"], ctx["from"]), (1, "main", new, live))
        self.assertEqual(ctx["web"], f"20261101T000000Z-{new[:7]}")
        self.assertEqual(self.context_path().stat().st_mode & 0o777, 0o600)

    def test_cc128_the_launch_id_reaches_the_launch_context_and_without_it_the_file_has_none(self):
        self.ship_launch_context()
        self.release(self.head())
        lid = "0123456789abcdef" * 2
        new = self.push_main("a new reviewed change")
        r = self.run_script("--launch-id", lid)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.context_path().read_text())["launch"], lid)
        new = self.push_main("another reviewed change")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("launch", json.loads(self.context_path().read_text()))

    def test_cc128_a_launch_context_that_cannot_be_written_never_stops_the_release(self):
        # The checkout carries no launch_context.py here: the release still goes, says so, and leaves no stale file.
        stale = self.context_path()
        stale.parent.mkdir(parents=True)
        stale.write_text("{}")
        new, r = self.go()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("the launch context was not written", r.stderr)
        self.assertFalse(stale.exists())
        self.assertEqual(self.head(), new)

    def test_cc128_a_stalled_launch_context_writer_is_cut_off_and_the_release_still_restarts(self):
        # Codex review P1: a writer that never returns must not hold the release before the restart.
        (self.repo / "server" / "ccd" / "launch_context.py").write_text("import time\ntime.sleep(300)\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "stalling writer")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.other, "pull", "-q", "origin", "main")
        self.release(self.head())
        new, r = self.go(LAUNCH_CONTEXT_TIMEOUT=1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("the launch context was not written", r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(len(self.restarts()), 1)
        self.assertIn("release check: healthy", r.stdout)

    def test_cc128_a_zero_or_odd_timeout_override_still_bounds_the_writer(self):
        # Codex review of c615b11, P2: GNU timeout treats 0 as "no limit". Anything but 1..120 falls back to 10 s.
        import time
        (self.repo / "server" / "ccd" / "launch_context.py").write_text("import time\ntime.sleep(300)\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "stalling writer")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.other, "pull", "-q", "origin", "main")
        self.release(self.head())
        t0 = time.monotonic()
        new, r = self.go(LAUNCH_CONTEXT_TIMEOUT=0)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertLess(time.monotonic() - t0, 45)
        self.assertIn("the launch context was not written", r.stderr)
        self.assertEqual(len(self.restarts()), 1)

    def test_cc128_the_timeout_override_is_a_whole_number_from_1_to_120(self):
        text = SCRIPT.read_text()
        self.assertIn('LC_TIMEOUT="${LAUNCH_CONTEXT_TIMEOUT:-10}"', text)
        invalid = ("0", "00", "-1", "1.5", "abc", "121", "1e3", "18446744073709551617",
                   "18446744073709551736", "00000000000000000000000121", "1000")
        for bad in invalid:
            result = subprocess.run(["bash", "-c", self.snippet(text), "x", bad],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), "10", bad)
            self.assertIn("invalid LAUNCH_CONTEXT_TIMEOUT", result.stderr, bad)
        valid = (("1", "1"), ("30", "30"), ("120", "120"), ("010", "10"), ("", "10"),
                 ("0000000000000000000000120", "120"))
        for good, want in valid:
            result = subprocess.run(["bash", "-c", self.snippet(text), "x", good],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), want, good)
            self.assertEqual(result.stderr, "", good)

    @staticmethod
    def snippet(text):
        a = text.index('LC_TIMEOUT="${LAUNCH_CONTEXT_TIMEOUT:-10}"')
        b = text.index('timeout -k 2 "$LC_TIMEOUT"')
        return 'LAUNCH_CONTEXT_TIMEOUT="$1"\n' + text[a:b] + '\necho "$LC_TIMEOUT"'

    def test_cc128_a_failing_warning_with_stderr_closed_does_not_stop_the_release(self):
        # Codex review P2: the fallback's own message is best effort; the ERR trap must not fire before the restart.
        new = self.push_main("a new reviewed change")
        env = {"PATH": f"{self.shims}:{os.environ['PATH']}", "HOME": str(self.home), "CCD_DATA_DIR": str(self.data),
               "CC_REPO": str(self.repo), "CCD_LAUNCHER_DIR": str(self.tmp / "launcher"), **GIT_ENV, **self.extra_env}
        r = subprocess.run(["bash", "-c", f'exec 2>&-; exec bash "{SCRIPT}"'], env=env, cwd=self.tmp,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.head(), new)
        self.assertEqual(len(self.restarts()), 1)

    def test_c1_healthy_deploys_as_before_and_runs_the_check_once(self):
        live = self.head()
        new, r = self.go()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("release check: healthy", r.stdout)
        self.assertIn(f"Live is on main ({new[:7]})", r.stdout)
        self.assertEqual(self.head(), new)
        self.assertEqual(len(self.restarts()), 1)
        args = self.check_args()
        self.assertEqual(len(args.splitlines()), 1)
        self.assertIn("--old-pid 400", args)
        self.assertNotIn("herdr", args)
        self.assertNotIn("--new-dir", args)
        self.assertIn(f"--from {live}", args)
        self.assertIn(f"--to {new}", args)
        self.assertNotIn("do not record", r.stdout + r.stderr)

    def test_c8_failed_check_alerts_and_changes_nothing(self):
        new, r = self.go(STUB_EXIT=3, STUB_OUT="Release check FAILED: api")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("do not record deployed as pass", r.stderr)
        self.assertNotIn("Live is on", r.stdout)
        # nothing was rolled back: the checkout is the target, web/current is the new release, one restart only
        self.assertEqual(self.head(), new)
        web = self.home / ".local" / "share" / "command-center" / "web"
        self.assertIn(new[:7], os.readlink(web / "current"))
        self.assertEqual(len(self.restarts()), 1)
        # the text the check shows links the runbook and holds no command, and never copies the backup
        steps = self.steps()
        self.assertIn("docs/runbooks/", steps)
        for banned in ("git switch", "ln -sfn", "pip install", "migration_safety rollback", "systemctl", "cp "):
            self.assertNotIn(banned, steps)

    def test_exit_2_passes_through_with_the_warning(self):
        # Was "2 and 5": the checker no longer emits 5 (Q426), so 5 is a stray code, see the test below
        _, r = self.go(STUB_EXIT=2)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("do not record deployed as pass", r.stderr)

    def test_a_stray_exit_4_is_failed_never_healthy_and_never_could_not_run(self):
        # Q296 removed "unclear"; Q415: an old checker's 4 must not read as healthy (0) or as could-not-run (2)
        _, r = self.go(STUB_EXIT=4)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("treated as failed", r.stderr)
        self.assertIn("do not record deployed as pass", r.stderr)
        self.assertNotIn("inconclusive", SCRIPT.read_text())

    def test_old_ccd_down_before_the_restart_still_gives_the_old_pid(self):
        (self.tmp / "health.json").unlink()
        self.go()
        args = self.check_args()
        self.assertIn("--old-pid 400", args)        # still taken from systemctl's MainPID

    def test_c9_no_previous_release_is_said_in_the_steps_and_never_a_head_guess(self):
        web = self.home / ".local" / "share" / "command-center" / "web"
        (web / "current").unlink()
        _, r = self.go()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--from  --to", self.check_args())
        self.assertIn("No previous release is recorded", self.steps())
        self.assertNotIn("--restart-failed", self.check_args())

    def test_a_failing_restart_still_runs_the_check(self):
        (self.tmp / "restart_rc").write_text("1\n")
        _, r = self.go(STUB_EXIT=3)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertTrue(self.stub_marker.exists())
        self.assertIn("systemctl restart ccd failed", r.stderr)

    def test_exit_a_failed_restart_is_never_exit_0_even_when_the_check_looks_healthy(self):
        # Codex r3: the restart failure was discarded, so a healthy-looking sample (the old ccd still up) gave exit 0
        (self.tmp / "restart_rc").write_text("1\n")
        _, r = self.go()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("--restart-failed", self.check_args())   # so the release log says failed, not healthy
        self.assertIn("do not record deployed as pass", r.stderr)
        self.assertIn("docs/runbooks/", r.stderr)
        self.assertNotIn("Live is on", r.stdout)

    def test_exit_5_is_a_stray_code_like_any_other_never_healthy(self):
        # Was "healthy but not logged passes through": the checker no longer emits 5 (Q426); an old checker's 5 is
        # handled like every other unknown code
        _, r = self.go(STUB_EXIT=5)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("could not run (exit 5)", r.stderr)
        self.assertIn("do not record deployed as pass", r.stderr)
        self.assertNotIn("5 healthy", SCRIPT.read_text())

    def test_exit_a_checker_that_cannot_start_is_cannot_run_with_the_runbook(self):
        # Codex r3: a missing or crashing checker leaked 1 or 127 and printed no recovery text
        for label, setup in (("crash", lambda: None), ("missing", lambda: (self.repo / "server/ccd/release_check.py").unlink())):
            with self.subTest(label):
                self.setUp()
                if label == "missing":
                    (self.repo / "server/ccd/release_check.py").unlink()
                    git(self.repo, "commit", "-qam", "drop the checker")
                    git(self.repo, "push", "-q", "origin", "main")
                    git(self.other, "pull", "-q", "origin", "main")
                    _, r = self.go()
                else:
                    _, r = self.go(STUB_EXIT=1)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("could not run", r.stderr)
                self.assertIn("docs/runbooks/", r.stderr)
                self.assertIn("do not record deployed as pass", r.stderr)

    def test_a_failing_step_after_the_switch_prints_where_and_the_steps(self):
        (self.tmp / "pip_rc").write_text("1\n")
        new, r = self.go()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("go-live stopped at: server requirements", r.stderr)
        self.assertIn("docs/runbooks/", r.stderr)
        self.assertIn("do not record deployed as pass", r.stderr)
        self.assertFalse(self.stub_marker.exists())     # the check never ran
        self.assertEqual(self.restarts(), [])

    def test_c9_the_check_is_a_stdlib_file_run_isolated(self):
        script = SCRIPT.read_text()
        # Codex r4: the one systemctl read before the restart is time-bounded, so a missing user bus cannot stall go-live
        self.assertIn("timeout 5 systemctl --user show ccd -p MainPID", script)
        self.assertIn('python3 -I "$REPO/server/ccd/release_check.py"', script)
        # the live script never rolls back itself: no stop/start of ccd and no git switch outside the printed steps
        deploy_part = script.split('echo "== restart ccd"')[1].split("cat <<EOF")[0]
        self.assertNotIn("stop ccd", deploy_part)
        self.assertNotIn("switch --detach", deploy_part)
        self.assertNotIn("migration_safety", deploy_part)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


if __name__ == "__main__":
    unittest.main()


class GoLiveGateTest(GoLiveBase):
    """CC-129: go-live deploys only what main's CI says is green on the exact sha. The gate runs before the dry-run
    exit, for every branch, so --i-know cannot get a non-main commit past it (no main CI run exists for it)."""

    def test_red_main_refuses_a_real_run_and_changes_nothing(self):
        self.extra_env = {"CI_STUB_MODE": "red"}
        before = self.head()
        self.push_main("new commit with red CI")
        r = self.run_script()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("main CI is not green", r.stderr)
        self.assert_untouched(before)

    def test_missing_main_ci_refuses_the_dry_run_too(self):
        self.extra_env = {"CI_STUB_MODE": "none"}
        self.push_main("new commit with no CI run")
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("main CI is not green", r.stderr)

    def test_i_know_cannot_bypass_the_gate(self):
        self.extra_env = {"CI_STUB_MODE": "none"}
        before = self.head()
        self.push_feature("feature commit: no main CI run exists")
        r = self.run_script("--branch", "feature", "--i-know")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("main CI is not green", r.stderr)
        self.assert_untouched(before)

    def test_green_main_passes_the_gate_for_the_checked_sha(self):
        target = self.push_main("new commit with green CI")
        r = self.run_script()
        self.assertIn(f"ci gate: main CI is green on {target[:12]}", r.stdout + r.stderr)
