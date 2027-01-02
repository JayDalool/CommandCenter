"""CC-082: approval tiers for GYST and Command Center. The technical reviewer records Tier 1 or 2 at plan review;
Tier 2 opens only Jay's plan gate; no tier ever lowers a size, closes a gate or removes a review stage; every other
project behaves as before."""
import json
import os
import tempfile
import unittest
from unittest import mock

from ccd import flow, pipeline, pipeline_cli, profiles, registry
from ccd.pipeline import Pipeline, tier1_refusal_paths
from ccd.tasks import TaskError, TaskStore

from .helpers import make_proof, verify_as
from .test_flow import PLAN, WT

PROJECTS = [{"key": "samvision", "name": "SamVision", "prefix": "SV"}, {"key": "gyst", "name": "GYST", "prefix": "GYST"},
            {"key": "commandcenter", "name": "Command Center", "prefix": "CC"},
            {"key": "mfe", "name": "MyFamilyExpenses", "prefix": "MFE"}]
CC_SMALL_FIXES = ["server/tests/test_x.py", "web/app/src/x.tsx", "web/app/tests/x.test.ts", "docs/x.md"]
RAILS = ["server/ccd/autonomy.py", "server/ccd/broker.py", "server/ccd/security.py", "server/ccd/profiles.py",
         "server/ccd/merge_policy.py", "policy/x.py", "policy/projects/x.toml", ".claude/settings.json",
         ".github/workflows/ci.yml", "AGENTS.md", "CLAUDE.md"]


# The folders the fake checkout has at origin's default branch; ccd reads them with git, which a test must not.
KNOWN = {"server/ccd", "server/ccd/skills", "server/ccd/validation", "web/app/src", "web/app/tests", "web/app/e2e",
         "scripts", "launcher", "server/tests", "docs", "docs/flow", "docs/agents", "docs/adr", "docs/runbooks", "docs/decisions", "docs/audit/vnext", "web/app/src/a", "docs-x", "tests2",
         "policy", "internal", "internal/handlers", "internal/xp", "internal/clock", "internal/tzdb", "internal/db",
         "internal/authlimit", "cmd/passwordhash", "scripts/ops", "web/static/js", "web/static/css", "web/src",
         "db/migrate", "alembic", "db/migrations", "internal/models", "internal/auth", "internal/crypto"}


REAL_NOT_PLAIN = pipeline._not_plain_files     # Base stubs the module attribute; the unit test needs the real one


class Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(pipeline, "_folders_in_tree", lambda project, folders: set(folders) & KNOWN)
        patcher.start()
        self.addCleanup(patcher.stop)
        plain = mock.patch.object(pipeline, "_not_plain_files", lambda project, entries: set())
        plain.start()
        self.addCleanup(plain.stop)
        # CC-156: the shipped registry has plan_tiers off, but these classes test the tier machinery, so they turn it
        # on for themselves. Only CliAndRegistry reads the shipped values.
        for key in ("commandcenter", "gyst"):
            on = mock.patch.dict(registry.PROJECTS[key]["pipeline"], {"plan_tiers": True})
            on.start()
            self.addCleanup(on.stop)
        self.ts = TaskStore(":memory:", PROJECTS)
        self.pl = Pipeline(self.ts)
        # CC-104 c1: a user-check pass opens real proof files from the evidence folder, so the route needs one.
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(tmp.cleanup)
        self.pl.evidence_root = tmp.name

    def planned(self, project="commandcenter", affected=None, size="standard", **fields):
        k = self.ts.create(project, "Tier test", description="A change to look at", **fields)[0]["key"]
        self.pl.intake(k, size, ["It works", "It is tested"], "agent:coordinator", priority="MEDIUM")
        self.pl.role(k, "planner", "agent:planner", session="inv-1")
        plan = dict(PLAN, affected=CC_SMALL_FIXES if affected is None else affected)
        self.pl.plan(k, plan, "agent:planner", session="inv-1")
        return k

    def review(self, k, tier=None, reason=None, note="ok", **kw):
        return self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", note, session="tr-1", tier=tier,
                                   tier_reason=reason, **kw)

    def status(self, k):
        return self.ts.get(k)["status"]

    def refused(self, status, fn, *a, **kw):
        with self.assertRaises(TaskError) as e:
            fn(*a, **kw)
        self.assertEqual(e.exception.status, status, e.exception.message)
        return e.exception.message


class TierOne(Base):
    def test_a_fix_outside_the_rails_goes_straight_to_build_on_command_center(self):       # c8
        k = self.planned()
        self.review(k, 1, "a bug fix in one module")
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["gate"]), ("READY_TO_IMPLEMENT", None))
        self.assertEqual((w["planReview"]["tier"], w["planReview"]["tierReason"]), (1, "a bug fix in one module"))
        kinds = [r[0] for r in self.pl.db.execute("SELECT kind FROM ticket_events")]
        self.assertNotIn("pipeline.gate_opened", kinds)

    def test_the_same_on_gyst(self):                                                       # c8
        k = self.planned("gyst", ["internal/handlers/x.go", "web/static/js/a.js"])
        self.review(k, 1, "polish")
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("READY_TO_IMPLEMENT", None))

    def test_tier_one_needs_a_reason(self):                                                # c4
        k = self.planned()
        self.assertIn("reason", self.refused(400, self.review, k, 1))
        self.assertEqual(self.status(k), "RESEARCHING")

    def test_a_tier_one_does_not_close_a_risky_or_labelled_gate(self):                     # c9
        k = self.planned(size="risky")
        self.review(k, 1, "a small fix")
        self.assertEqual((self.pl.work(k)["gate"], self.status(k)), ("plan", "RESEARCHING"))
        k = self.planned(labels=["security"])
        self.review(k, 1, "a small fix")
        self.assertEqual(self.pl.work(k)["gate"], "plan")

    def test_a_tier_never_changes_the_size(self):                                          # c11
        k = self.planned()
        self.review(k, 1, "small")
        self.assertEqual(self.pl.work(k)["size"], "standard")
        k = self.planned()
        self.review(k, 2, "a new screen")
        self.assertEqual(self.pl.work(k)["size"], "standard")
        self.assertEqual(self.status(k), "RESEARCHING")


class TierTwo(Base):
    def test_every_rail_path_refuses_tier_one(self):                                       # c9
        for path in RAILS:
            k = self.planned(affected=["server/tests/test_x.py", path])
            msg = self.refused(409, self.review, k, 1, "just a fix")
            self.assertIn(path, msg)
            self.assertEqual((self.status(k), self.pl.work(k)["planReview"]), ("RESEARCHING", None))

    def test_gyst_migrations_and_d005_paths_refuse_tier_one(self):                         # c9, q218
        for path in ("migrations/006_x.sql", "db/migrations/x.sql", "internal/models/user.go", "internal/auth/x.go",
                     "internal/crypto/k.go", "internal/schema.sql", ".claude/settings.json"):
            k = self.planned("gyst", [path])
            self.refused(409, self.review, k, 1, "just a fix")

    def test_no_affected_list_and_a_feature_refuse_tier_one(self):                         # c9
        k = self.planned(affected=[])
        self.assertIn("no affected files", self.refused(409, self.review, k, 1, "a fix"))
        k = self.planned(type="FEATURE")
        self.assertIn("feature", self.refused(409, self.review, k, 1, "a fix"))

    def test_tier_two_opens_the_plan_gate_and_jay_releases_it(self):                       # c9, c11
        k = self.planned(affected=["server/ccd/profiles.py"])
        self.review(k, 2, "a D-007 rail")
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["gate"], w["size"]), ("RESEARCHING", "plan", "standard"))
        self.assertTrue(w["gateReason"].startswith("Tier 2"), w["gateReason"])
        self.assertEqual(w["planReview"]["tier"], 2)
        self.assertEqual(w["flow"]["waitingOn"], "jay")
        self.refused(409, self.pl.start, k, f"{k}-x", WT + k, "agent:coordinator")           # jay_first holds it
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "build")

    def test_a_rename_into_a_rail_refuses_tier_one(self):
        k = self.planned(affected=["web/app/src/x.tsx -> server/ccd/profiles.py"])
        self.refused(409, self.review, k, 1, "a rename")

    def test_small_is_refused_for_known_tier_two_triggers_on_tier_projects(self):
        for project in ("commandcenter", "gyst"):
            for fields in ({"type": "FEATURE"}, {"type": "DESIGN"}, {"labels": ["customer-facing"]}):
                k = self.ts.create(project, "Small?", description="A change", **fields)[0]["key"]
                self.assertIn("Tier 2", self.refused(409, self.pl.intake, k, "small", ["works"], "agent:coordinator",
                                                      priority="MEDIUM"))
                self.assertEqual(self.status(k), "INBOX")
            k = self.ts.create(project, "Small", description="A typo")[0]["key"]
            self.pl.intake(k, "small", ["works"], "agent:coordinator", priority="MEDIUM")     # an ordinary small ticket
            self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        k = self.ts.create("samvision", "Small", description="A change", type="FEATURE")[0]["key"]
        self.pl.intake(k, "small", ["works"], "agent:coordinator", priority="MEDIUM")         # other projects as before

    def test_an_unclear_tier_is_tier_two(self):                                            # c4
        for tier in (None, "unsure"):
            k = self.planned()
            self.review(k, tier)
            w = self.pl.work(k)
            self.assertEqual((w["gate"], w["planReview"]["tier"], w["planReview"]["tierReason"]),
                             ("plan", 2, "unclear: treated as Tier 2"))

    def test_a_replanned_ticket_that_needed_jay_cannot_take_tier_one(self):
        k = self.planned()
        self.review(k, 2, "a new screen")
        self.pl.confirm(k, "plan", "jay")
        self.pl.replan(k, "agent:coordinator", "scope changed")
        self.pl.plan(k, dict(PLAN, affected=CC_SMALL_FIXES), "agent:planner", session="inv-2")
        self.assertIn("needed Jay", self.refused(409, self.pl.plan_review, k, "APPROVE", "agent:tech-reviewer", "ok",
                                                  session="tr-2", tier=1, tier_reason="small now"))


class TierTwoRoute(Base):
    """Every Tier 2 trigger opens only Jay's plan gate and leaves the size as it was; small counts as Tier 1 (q250)."""
    TRIGGERS = {
        "new feature": ("commandcenter", {"type": "FEATURE"}, None),
        "new screen": ("commandcenter", {"type": "DESIGN"}, None),
        "migration (gyst path)": ("gyst", {}, ["db/migrations/007_x.sql"]),
        "reaches customers": ("commandcenter", {"labels": ["customer-facing"]}, None),
        "D-007 rail file": ("commandcenter", {}, ["server/ccd/profiles.py"]),
        "odd path entry": ("commandcenter", {}, ["docs/x.md (new)"]),
        "label floor (auth)": ("gyst", {"labels": ["auth"]}, ["internal/handlers/x.go"]),
        "type floor (design)": ("gyst", {"type": "DESIGN"}, ["internal/handlers/x.go"]),
    }

    def test_each_trigger_opens_the_plan_gate_and_leaves_the_size(self):
        for name, (project, fields, affected) in self.TRIGGERS.items():
            with self.subTest(name):
                k = self.planned(project, affected, **fields)
                before = self.pl.work(k)["size"]
                self.refused(409, self.review, k, 1, "a fix")                  # the floor or the path bars Tier 1
                self.assertIsNone(self.pl.work(k)["gate"])
                self.review(k, 2, name)
                w = self.pl.work(k)
                self.assertEqual((self.status(k), w["gate"], w["size"]), ("RESEARCHING", "plan", before))
                self.assertEqual(w["planReview"]["tier"], 2)
                self.pl.confirm(k, "plan", "jay")
                self.assertEqual((self.status(k), self.pl.work(k)["size"]), ("READY_TO_IMPLEMENT", before))

    def test_an_unclear_tier_opens_the_gate_and_leaves_the_size(self):
        for tier in (None, "unsure"):
            k = self.planned()
            before = self.pl.work(k)["size"]
            self.review(k, tier)
            w = self.pl.work(k)
            self.assertEqual((w["gate"], w["size"], w["planReview"]["tier"]), ("plan", before, 2))

    def test_the_floor_binds_at_review_so_a_reviewer_can_raise_but_not_lower(self):
        for project, fields in (("commandcenter", {"type": "FEATURE"}), ("commandcenter", {"type": "DESIGN"}),
                                ("gyst", {"labels": ["privacy"]}), ("commandcenter", {"labels": ["migration"]})):
            k = self.planned(project, ["docs/x.md"] if project == "commandcenter" else ["web/static/js/a.js"], **fields)
            self.assertIn("Tier 2", self.refused(409, self.review, k, 1, "a fix"))
            self.review(k, 2, "raised")                                         # raising is always allowed
            self.assertEqual(self.pl.work(k)["gate"], "plan")

    def test_small_counts_as_tier_one_and_skips_the_plan_gate(self):
        for project in ("commandcenter", "gyst"):
            k = self.ts.create(project, "Small", description="A typo")[0]["key"]
            self.pl.intake(k, "small", ["works"], "agent:coordinator", priority="MEDIUM")
            w = self.pl.work(k)
            self.assertEqual((self.status(k), w["gate"], w["size"]), ("READY_TO_IMPLEMENT", None, "small"))
            self.assertIsNone(w["planReview"])                                  # no tier is recorded; none is needed


class Tier1Entries(unittest.TestCase):
    """Tier 1 reads the plan exactly as recorded and only a plain <existing folder>/<name>.<ext> passes (answer 307).
    Each odd entry below must make the plan Tier 2 on both projects; removing the guard behind a row fails that row."""
    EXTS = registry.TIER1_EXTS
    ODD = {
        "not a string": 123, "null": None, "a list": ["docs/x.py"], "blank": "", "spaces only": "   ",
        "leading space": " docs/x.py", "trailing space": "docs/x.py ", "newline": "docs/x.py\n",
        "tab": "docs/x.py\tmore", "control character": "docs/x\x07.py", "backslash": "docs\\x.py",
        "dot dot": "docs/../docs/x.py", "dot dot in a name": "docs/a..b.py", "leading slash": "/docs/x.py",
        "tilde": "~/docs/x.py", "trailing slash": "docs/", "comma list": "docs/a.py,docs/b.py",
        "comma and space": "docs/a.py, docs/b.py", "glob": "docs/*.py", "brace": "docs/{a,b}.py",
        "note in parentheses": "docs/x.py (new)", "note after a space": "docs/x.py new",
        "line suffix": "docs/x.py:12", "rename arrow": "docs/x.py -> docs/y.py",
        "a dot folder": ".github/x.py", "a file at the root": "x.py", "a folder that is not there": "docs/nope/x.py",
        "an extension not on the list": "docs/x.sql", "no extension": "docs/Makefile",
        "a dot file": "docs/.hidden", "a dotted folder with no file": "internal/v1.2",
        "upper-case extension": "docs/x.PY", "a migration extension": "internal/001_init.sql",
        "workflow file": "scripts/ci.yml", "data file": "docs/x.json",
    }

    def refusal(self, project, entries, allow=None, deny=None):
        meta = registry.pipeline_of(project)
        with mock.patch.object(pipeline, "_folders_in_tree", lambda p, folders: set(folders) & KNOWN), \
                mock.patch.object(pipeline, "_not_plain_files", lambda p, entries: set()):
            return tier1_refusal_paths(project, entries, self.EXTS, meta["tier2_paths"],
                                       meta["tier1_folders"] if allow is None else allow,
                                       meta["tier1_not"] if deny is None else deny)

    def test_every_odd_entry_makes_the_plan_tier_two_on_both_projects(self):
        for project in ("commandcenter", "gyst"):
            self.assertIsNone(self.refusal(project, ["docs/ok.py"]), project)       # the control: a plain entry passes
            for name, entry in self.ODD.items():
                with self.subTest(project=project, entry=name):
                    self.assertIsNotNone(self.refusal(project, ["docs/ok.py", entry]))

    PASS = {"commandcenter": ("server/tests/test_x.py", "web/app/src/x.tsx", "web/app/src/a/b.ts", "web/app/tests/x.test.ts",
                              "web/app/e2e/x.spec.ts", "docs/x.md", "docs/adr/a-b_c.v2.md", "docs/runbooks/x.md"),
            "gyst": ("internal/handlers/x.go", "internal/xp/x.go", "internal/clock/x.go", "internal/tzdb/x.go",
                     "web/static/js/a.js", "web/static/css/app.css", "docs/x.md", "docs/adr/y.md")}
    # answer 416: every path Jay's check named, and the folder-name look-alikes, are Tier 2
    FAIL = {"commandcenter": ("docs/flow/FLOW.md", "docs/flow/seats/x.md", "server/ccd/pipeline.py", "server/ccd/tasks.py",
                              "server/ccd/skills/x.md", "server/ccd/validation/x.py", "scripts/y.sh", "launcher/x.py",
                              "policy/x.py", "docs-x/a.md", "tests2/a.py", "server/tests2/a.py", "web/app/src2/a.ts",
                              "web/app/a.ts", "web/app/e2e2/a.ts", "x.md"),
            "gyst": ("docs/agents/README.md", "internal/authlimit/x.go", "cmd/passwordhash/x.go", "internal/db/x.go",
                     "scripts/ops/x.sh", "internal/services/x.go", "internal/handlers2/x.go", "web/static/js2/a.js",
                     "docs-x/a.md", "tests2/a.go", "internal/xpx/a.go", "web/static/a.js", "x.md")}

    def test_the_listed_folders_and_their_subfolders_pass_and_everything_else_is_tier_two(self):
        for project in ("commandcenter", "gyst"):
            for e in self.PASS[project]:
                with self.subTest(project=project, pass_=e):
                    self.assertIsNone(self.refusal(project, [e]))
            for e in self.FAIL[project]:
                with self.subTest(project=project, fail=e):
                    self.assertIsNotNone(self.refusal(project, [e]))

    def test_each_listed_folder_is_needed_and_each_exception_is_needed(self):
        for project in ("commandcenter", "gyst"):
            meta = registry.pipeline_of(project)
            for f in meta["tier1_folders"]:
                with self.subTest(project=project, without=f):
                    rest = tuple(x for x in meta["tier1_folders"] if x != f)
                    self.assertIsNotNone(self.refusal(project, [f + "/x.md"], allow=rest))
            for f in meta["tier1_not"]:
                with self.subTest(project=project, still=f):
                    self.assertIsNotNone(self.refusal(project, [f + "/x.md"]))
                    self.assertIsNone(self.refusal(project, [f + "/x.md"], deny=()))

    def test_no_entries_and_a_non_list_are_tier_two(self):
        for raw in (None, [], "server/ccd/x.py", {"a": 1}):
            self.assertIsNotNone(self.refusal("commandcenter", raw), repr(raw))

    def test_a_rail_or_migrations_folder_is_tier_two_even_for_a_listed_type(self):
        for e in ("server/ccd/autonomy.py", "server/ccd/profiles.py", "policy/x.py"):
            self.assertIn("Tier 2", self.refusal("commandcenter", [e]), e)
        for e in ("db/migrate/x.py", "alembic/x.py", "db/migrations/x.py", "internal/models/x.go", "internal/auth/x.go",
                  "internal/crypto/x.go"):
            self.assertIsNotNone(self.refusal("gyst", [e]), e)
        self.assertIn("migrations folder", self.refusal("gyst", ["db/migrate/x.py"]))

    def test_an_agent_instruction_file_is_tier_two_in_any_allowed_folder_and_case(self):
        for project, folder in (("commandcenter", "docs"), ("commandcenter", "web/app/src/a"), ("gyst", "docs"),
                                ("gyst", "internal/handlers")):
            for name in ("AGENTS.md", "CLAUDE.md", "SKILL.md", "agents.md", "Claude.md", "skill.md", "GEMINI.md",
                         "AGENT.md", "AGENTS.override.md", "CLAUDE.local.md", "gemini.md"):
                with self.subTest(project=project, entry=f"{folder}/{name}"):
                    self.assertIn("instruction file", self.refusal(project, [f"{folder}/{name}"]))
                    self.assertIn("instruction file", self.refusal(project, [f"{folder}/ok.md", f"{folder}/{name}"]))
            self.assertIsNone(self.refusal(project, [f"{folder}/guide.md"]))     # an ordinary file keeps its tier

    def test_a_folder_that_cannot_be_read_is_tier_two(self):
        with mock.patch.object(pipeline, "_folders_in_tree", lambda p, folders: set()):
            self.assertIn("not a folder", tier1_refusal_paths("gyst", ["internal/handlers/x.go"], self.EXTS, (), ("internal/handlers",)))

    def test_the_folder_check_reads_git_objects_and_fails_closed(self):
        run = mock.Mock(side_effect=[mock.Mock(returncode=0, stdout="origin/master\n"),
                                     mock.Mock(returncode=0, stdout="abc tree 9\norigin/master:b missing\n")])
        with mock.patch.object(pipeline.subprocess, "run", run):
            self.assertEqual(pipeline._folders_in_tree("gyst", {"a", "b"}), {"a"})
        self.assertEqual(run.call_args_list[1].kwargs["input"], "origin/master:a\norigin/master:b\n")
        for first in (mock.Mock(returncode=1, stdout=""), OSError("no git")):
            with mock.patch.object(pipeline.subprocess, "run", mock.Mock(side_effect=[first])):
                self.assertEqual(pipeline._folders_in_tree("gyst", {"a"}), set())
        short = mock.Mock(side_effect=[mock.Mock(returncode=0, stdout="origin/main\n"),
                                       mock.Mock(returncode=0, stdout="")])
        with mock.patch.object(pipeline.subprocess, "run", short):
            self.assertEqual(pipeline._folders_in_tree("gyst", {"a"}), set())


class LastPartSymlink(Base):
    """A symlink as the last path part (docs/x.md -> ../AGENTS.md) is not a plain file, so the plan is Tier 2."""
    def test_the_last_path_part_is_read_from_git_objects_and_fails_closed(self):
        ls = lambda out, rc=0: mock.Mock(side_effect=[mock.Mock(returncode=0, stdout="origin/master\n"),
                                                       mock.Mock(returncode=rc, stdout=out)])
        ok = "100644 blob abc\tdocs/a.md\0100755 blob def\tdocs/b.sh\0"
        with mock.patch.object(pipeline.subprocess, "run", ls(ok)):
            self.assertEqual(REAL_NOT_PLAIN("gyst", ["docs/a.md", "docs/b.sh", "docs/new.md"]), set())
        for mode in ("120000 blob abc", "160000 commit abc"):
            run = ls(f"{mode}\tdocs/link.md\0")
            with mock.patch.object(pipeline.subprocess, "run", run):
                self.assertEqual(REAL_NOT_PLAIN("gyst", ["docs/link.md"]), {"docs/link.md"}, mode)
        self.assertEqual(run.call_args_list[1].args[0][-2:], ["--", "docs/link.md"])
        with mock.patch.object(pipeline.subprocess, "run", ls("", rc=128)):
            self.assertIsNone(REAL_NOT_PLAIN("gyst", ["docs/a.md"]))
        for first in (mock.Mock(returncode=1, stdout=""), OSError("no git")):
            with mock.patch.object(pipeline.subprocess, "run", mock.Mock(side_effect=[first])):
                self.assertIsNone(REAL_NOT_PLAIN("gyst", ["docs/a.md"]))

    def test_the_check_reads_a_real_repo_and_refuses_without_origin_head(self):
        """CC-082 CI: the mocked tests above never ran git. A real repo with origin/HEAD says which entries are
        symlinks; the same repo without origin/HEAD must be refused (None), never read as all plain."""
        import subprocess
        def git(cwd, *args):
            subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True,
                           env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        with tempfile.TemporaryDirectory() as root:
            git(root, "init", "-q", "-b", "main")
            os.makedirs(os.path.join(root, "docs"))
            with open(os.path.join(root, "docs", "plain.md"), "w") as f:
                f.write("x\n")
            with open(os.path.join(root, "AGENTS.md"), "w") as f:
                f.write("rules\n")
            os.symlink("../AGENTS.md", os.path.join(root, "docs", "link.md"))
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "init")
            git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
            git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
            entries = ["docs/plain.md", "docs/link.md", "docs/new.md"]
            with mock.patch.dict(registry.PROJECTS, {"realrepo": {"root": root}}):
                self.assertEqual(REAL_NOT_PLAIN("realrepo", entries), {"docs/link.md"})
                git(root, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
                self.assertIsNone(REAL_NOT_PLAIN("realrepo", entries))

    def test_a_symlinked_file_or_an_unreadable_tree_refuses_tier_one_on_the_route(self):
        for project in ("commandcenter", "gyst"):
            folder = "docs"
            for name, result in (("symlink", {f"{folder}/link.md"}), ("unreadable", None)):
                with self.subTest(project=project, case=name), \
                        mock.patch.object(pipeline, "_not_plain_files", lambda p, e, r=result: r):
                    k = self.planned(project, [f"{folder}/link.md"])
                    self.refused(409, self.review, k, 1, "a doc fix")
                    self.assertEqual(self.status(k), "RESEARCHING")

    def test_a_regular_file_still_takes_tier_one(self):
        k = self.planned("commandcenter", ["docs/guide.md"])
        self.review(k, 1, "a doc fix")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")


class RawPlanRoute(Base):
    """The full route: intake cleans the plan, but Tier 1 reads the entries as sent (Codex 3 finding 1)."""
    def test_an_entry_that_cleaning_would_repair_still_bars_tier_one(self):
        for project in ("commandcenter", "gyst"):
            for name, entry in (("blank", ""), ("null", None), ("integer", 7), ("padded", " docs/x.py "),
                                ("note", "docs/x.py (new)"), ("list", "docs/a.py,docs/b.py")):
                with self.subTest(project=project, entry=name):
                    k = self.ts.create(project, "Tier test", description="A change to look at")[0]["key"]
                    self.pl.intake(k, "standard", ["It works"], "agent:coordinator", priority="MEDIUM")
                    self.pl.role(k, "planner", "agent:planner", session="inv-1")
                    self.pl.plan(k, dict(PLAN, affected=["docs/ok.py", entry]), "agent:planner", session="inv-1")
                    self.refused(409, self.review, k, 1, "a fix")
                    self.assertIsNone(self.pl.work(k)["planReview"])

    def test_a_dotted_folder_entry_is_never_a_file_on_gyst(self):
        k = self.planned("gyst", ["internal/v1.2"])
        self.refused(409, self.review, k, 1, "a fix")

    def test_customer_facing_and_new_screen_labels_join_the_floor_in_any_spelling(self):
        for project in ("commandcenter", "gyst"):
            for label in ("customer_facing", "customer-facing", "new_screen", "new-screen"):
                with self.subTest(project=project, label=label):
                    k = self.ts.create(project, "Small?", description="A change", labels=[label])[0]["key"]
                    self.assertIn("Tier 2", self.refused(409, self.pl.intake, k, "small", ["works"],
                                                          "agent:coordinator", priority="MEDIUM"))
                    k = self.planned(project, ["docs/x.md"], labels=[label])
                    self.assertIn("Tier 2", self.refused(409, self.review, k, 1, "a fix"))


class InstructionFileRoute(Base):
    """AGENTS.md, CLAUDE.md and SKILL.md inside an allowed folder are Tier 2 on the route, not only in the helper (Codex 4)."""
    NAMES = ("AGENTS.md", "CLAUDE.md", "SKILL.md", "GEMINI.md", "AGENT.md", "AGENTS.override.md", "CLAUDE.local.md")
    FOLDER = {"commandcenter": "docs", "gyst": "internal/handlers"}

    def test_an_instruction_file_in_an_allowed_folder_is_refused_tier_one_with_a_409(self):
        for project, folder in self.FOLDER.items():
            for name in self.NAMES:
                with self.subTest(project=project, name=name):
                    k = self.planned(project, [f"{folder}/{name}"])
                    self.assertIn("instruction file", self.refused(409, self.review, k, 1, "just a fix"))
                    self.assertEqual((self.status(k), self.pl.work(k)["planReview"]), ("RESEARCHING", None))

    def test_an_instruction_file_at_tier_two_opens_jays_plan_gate(self):
        for project, folder in self.FOLDER.items():
            for name in self.NAMES:
                with self.subTest(project=project, name=name):
                    k = self.planned(project, [f"{folder}/{name}"])
                    self.review(k, 2, "an agent instruction file")
                    w = self.pl.work(k)
                    self.assertEqual((self.status(k), w["gate"]), ("RESEARCHING", "plan"))
                    self.assertEqual(w["flow"]["waitingOn"], "jay")
                    self.pl.confirm(k, "plan", "jay")
                    self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")

    def test_ordinary_markdown_in_the_same_folder_still_takes_tier_one(self):
        for project, folder in self.FOLDER.items():
            with self.subTest(project=project):
                k = self.planned(project, [f"{folder}/guide.md"])
                self.review(k, 1, "a doc fix")
                self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("READY_TO_IMPLEMENT", None))


class RuleFilesUnderDocsRoute(Base):
    """Jay's "082 docs yes" (2026-12-12): the rule and authority files under docs/ need his plan approval even though
    docs/ is a Tier 1 folder. Each file is refused Tier 1 (409) and routed to Jay's plan gate at Tier 2."""
    FILES = {"commandcenter": ("docs/adr/0010-recovery-delegation.md", "docs/decisions/D-058.md"),
             "gyst": ("docs/RULES.md", "docs/adr/0003-recovery-delegation.md",
                      "docs/audit/vnext/09_SECURITY_FOUNDATION.md", "docs/audit/vnext/17A_GALAXY_PRESERVATION.md",
                      "docs/audit/vnext/05A_PRODUCT_DECISIONS.md", "docs/audit/vnext/08A_INTEGRATION_DECISIONS.md", "docs/audit/vnext/10A_SECURITY_DECISIONS.md", "docs/audit/vnext/13A_DESIGN_DECISIONS.md")}
    ORDINARY = {"commandcenter": "docs/adr/0011-other.md", "gyst": "docs/adr/0004-other.md"}

    def test_each_file_is_refused_tier_one_with_a_409(self):
        for project, files in self.FILES.items():
            for f in files:
                with self.subTest(project=project, file=f):
                    k = self.planned(project, ["docs/x.md", f])
                    self.assertIn("Tier 2", self.refused(409, self.review, k, 1, "just a doc fix"))
                    self.assertEqual((self.status(k), self.pl.work(k)["planReview"]), ("RESEARCHING", None))

    def test_each_file_at_tier_two_opens_jays_plan_gate(self):
        for project, files in self.FILES.items():
            for f in files:
                with self.subTest(project=project, file=f):
                    k = self.planned(project, [f])
                    self.review(k, 2, "a rule or authority file")
                    w = self.pl.work(k)
                    self.assertEqual((self.status(k), w["gate"], w["flow"]["waitingOn"]), ("RESEARCHING", "plan", "jay"))
                    self.pl.confirm(k, "plan", "jay")
                    self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")

    def test_a_neighbouring_doc_still_takes_tier_one(self):
        for project, f in self.ORDINARY.items():
            with self.subTest(project=project):
                k = self.planned(project, [f])
                self.review(k, 1, "a doc fix")
                self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("READY_TO_IMPLEMENT", None))


class OtherProjectsAreUntouched(Base):
    def test_a_tier_on_samvision_or_mfe_is_refused_and_no_tier_behaves_as_before(self):
        for project in ("samvision", "mfe"):
            k = self.planned(project)
            self.refused(400, self.review, k, 1, "a fix")
            self.refused(400, self.review, k, "unsure")
            self.review(k)                                                                 # as today: straight to build
            w = self.pl.work(k)
            self.assertEqual((self.status(k), w["gate"], w["policy"]["tiers"]), ("READY_TO_IMPLEMENT", None, False))
            self.assertNotIn("tier", w["planReview"])

    def test_a_bad_tier_value_is_refused(self):
        k = self.planned()
        self.refused(400, self.review, k, 3, "x")

    def test_send_back_needs_no_tier(self):
        k = self.planned()
        self.pl.plan_review(k, "SEND_BACK", "agent:tech-reviewer", "no repro", session="tr-1")
        self.assertEqual(self.status(k), "RESEARCHING")
        self.assertIsNone(self.pl.work(k)["gate"])


class NothingElseMoves(Base):
    def test_a_tier_never_changes_the_route(self):                                         # c10
        base = {"plan": "auto", "planReasons": [], "merge": "owner", "ui": False, "deploy": False}
        for size in flow.SIZES:
            self.assertEqual(flow.route(size, dict(base, tiers=True)), flow.route(size, dict(base, tiers=False)), size)
        cc = pipeline.policy({"project": "commandcenter"})
        self.assertTrue(cc["tiers"])
        self.assertIn("codeReview", flow.route("standard", cc))
        self.assertIn("userCheck", flow.route("standard", cc))
        self.assertIn("codeReview", flow.route("small", cc))

    def run_route(self, k, project, tier, reason, jay_plan_gate=False):
        """Review, build, user check, code review, merge and verify one ticket; the gates opened along the way."""
        head = "abcdef1234567890abcdef1234567890abcdef12"
        pr = {"ref": "JayDalool/gyst-lifeops#1", "head": head, "ciGreen": True, "draft": False,
              "files": ["server/ccd/example.py"], "filesComplete": True}
        proof = make_proof(self.pl.evidence_root, project, k, head)
        self.review(k, tier, reason)
        tid = self.ts._id_of(k)
        if jay_plan_gate:
            self.assertEqual(self.pl.work(k)["gate"], "plan")
            self.pl.confirm(k, "plan", "jay")
        self.assertIsNone(self.pl._flow(tid)["reviewDue"])      # cleared by the review, or by Jay's confirmation (Tier 2)
        self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        ids = [c["id"] for c in self.pl.work(k)["criteria"]]
        self.pl.user_check(k, "pass", head, "agent:user-reviewer", "tried", {i: f"pass:I opened the page for {i} and saw the ticket move to Done." for i in ids}, pr=pr,
                           session="ur-1", proof=proof)
        self.pl.review(k, "APPROVE", head, "agent:reviewer", session="cr-1", pr=pr)
        w = self.pl.work(k)
        self.assertEqual((w["gate"], w["policy"]["merge"]), ("merge", registry.pipeline_of(project)["merge"]))
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.pl.merged(k, pr["ref"], "f" * 40)
        verify_as(self.pl, k, "pass", "health ok", "agent:verifier")
        w = self.pl.work(k)
        self.assertEqual(w["flow"]["stage"], "release")
        self.assertIsNone(w["gate"])                                                        # no release or deploy gate
        return [json.loads(d).get("gate") for (d,) in self.pl.db.execute(
            "SELECT data FROM ticket_events WHERE kind='pipeline.gate_opened' AND ticket_id=?", (tid,))]

    def test_a_tier_one_ticket_runs_the_whole_route_to_jays_merge_and_release(self):       # c6, c10, c11
        k = self.planned("gyst", ["internal/handlers/x.go"])
        self.assertEqual(self.run_route(k, "gyst", 1, "a fix"), ["merge"])
        self.assertEqual(registry.pipeline_of("gyst")["merge"], "owner")
        self.assertEqual(registry.pipeline_of("commandcenter")["merge"], "low-risk")      # unchanged; auto_merge is off

    def test_a_standard_tier_two_ticket_runs_the_whole_route_with_only_jays_plan_and_merge_gates(self):   # c10, c11
        for project, affected in (("gyst", ["internal/models/x.go"]), ("commandcenter", ["server/ccd/profiles.py"])):
            with self.subTest(project):
                k = self.planned(project, affected)
                # Jay's plan gate, then build, user check, code review, Jay's merge: no deploy or release gate is added
                self.assertEqual(self.run_route(k, project, 2, "a rail", jay_plan_gate=True), ["plan", "merge"])
                self.assertEqual(self.pl.work(k)["size"], "standard")

    def test_the_tier_reason_is_secret_filtered_and_kept_on_the_event(self):
        k = self.planned()
        self.refused(400, self.review, k, 1, "password=hunter2hunter2")
        self.assertEqual(self.pl.work(k)["planReviews"], [])
        self.review(k, 1, "a fix")
        self.assertEqual([(r["tier"], r["tierReason"]) for r in self.pl.work(k)["planReviews"]], [(1, "a fix")])
        self.assertEqual(json.loads(self.pl.db.execute(
            "SELECT data FROM ticket_events WHERE kind='pipeline.plan_reviewed'").fetchone()[0])["tier"], 1)


class CliAndRegistry(unittest.TestCase):
    def test_the_cli_passes_tier_and_reason(self):
        _, path, body, actor = pipeline_cli.build(["plan-review", "CC-1", "APPROVE", "--role", "tech-reviewer",
                                                   "--session", "s", "--note", "n", "--tier", "1",
                                                   "--tier-reason", "a fix"])
        self.assertEqual((body["tier"], body["tierReason"], actor), ("1", "a fix", "agent:tech-reviewer"))

    def test_tier_is_a_400_on_command_center_and_gyst_while_tiers_are_off(self):
        # CC-156: unpatched, so this is the shipped state; ccd rejects --tier on the two projects that had tiers.
        for project in ("commandcenter", "gyst"):
            ts = TaskStore(":memory:", PROJECTS)
            pl = Pipeline(ts)
            k = ts.create(project, "Shipped", description="A change")[0]["key"]
            pl.intake(k, "standard", ["It works"], "agent:coordinator", priority="MEDIUM")
            pl.role(k, "planner", "agent:planner", session="inv-1")
            pl.plan(k, dict(PLAN, affected=["server/tests/test_x.py"]), "agent:planner", session="inv-1")
            with self.assertRaises(TaskError) as e:
                pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1", tier=1, tier_reason="a fix")
            self.assertEqual(e.exception.status, 400, project)
            self.assertIn("project has no approval tiers; leave out --tier", e.exception.message, project)
            ts.close()

    def test_tiers_off_drops_the_small_ticket_floor_at_intake(self):
        # CC-156: the intake rule that refused "small" for FEATURE/DESIGN tickets and the migration/auth/privacy labels
        # (pipeline.py, CC-082) only runs while plan_tiers is on. With tiers off such a ticket can be sized small and
        # skips technical review and the plan gate. Jay's "tiers off for now" accepts this; the test pins it so turning
        # tiers back on is a visible change.
        for project in ("commandcenter", "gyst"):
            for fields in ({"type": "FEATURE"}, {"type": "DESIGN"}, {"labels": ["auth"]}, {"labels": ["privacy"]}):   # migration stays gated by PLAN_GATE_LABELS
                ts = TaskStore(":memory:", PROJECTS)
                pl = Pipeline(ts)
                k = ts.create(project, "Shipped", description="A change", **fields)[0]["key"]
                pl.intake(k, "small", ["It works"], "agent:coordinator", priority="MEDIUM")
                self.assertEqual(ts.get(k)["status"], "READY_TO_IMPLEMENT", (project, fields))

    def test_only_gyst_and_command_center_have_tiers(self):                                # c1
        for key in ("samvision", "mfe", "gauzemate"):
            self.assertNotIn("plan_tiers", registry.pipeline_of(key))
            self.assertNotIn("tier2_paths", registry.pipeline_of(key))
        self.assertNotIn("plan_tiers", registry.PIPELINE_DEFAULTS)
        self.assertNotIn("tier2_paths", registry.PIPELINE_DEFAULTS)
        cc = registry.pipeline_of("commandcenter")
        for rail in ("server/ccd/autonomy.py", "server/ccd/broker.py", "server/ccd/security.py",
                     "server/ccd/profiles.py", "server/ccd/merge_policy.py", "policy/**", ".claude/**", ".github/**",
                     "AGENTS.md", "CLAUDE.md"):
            self.assertIn(rail, cc["tier2_paths"])
        g = registry.pipeline_of("gyst")
        for p in ("**/migrations/**", ".claude/**", "**/models/**", "**/schema*", "**/auth/**", "**/crypto/**"):
            self.assertIn(p, g["tier2_paths"])
        self.assertEqual((cc["plan_tiers"], g["plan_tiers"]), (False, False))     # CC-156: Jay "tiers off for now"

    def test_profile_and_registry_tier_rules_agree(self):
        # CC-156: unpatched, so this compares the shipped policy files with the shipped registry (both off).
        for project in ("commandcenter", "gyst"):
            self.assertEqual(profiles.drift(project, profiles.load().profiles[project]["profile"]), [], project)
            self.assertEqual(profiles.load().profiles[project]["profile"]["enforced"]["plan_tiers"], "off", project)

    def test_shipped_values_standard_approve_needs_no_plan_gate(self):
        # CC-156: with the shipped registry (tiers off) a standard APPROVE goes straight to build, no Jay plan gate,
        # on both projects that had tiers; their policy files say the same.
        for project in ("commandcenter", "gyst"):
            self.assertIs(registry.pipeline_of(project)["plan_tiers"], False, project)
            self.assertEqual(profiles.load().profiles[project]["profile"]["enforced"]["plan_tiers"], "off", project)
            ts = TaskStore(":memory:", PROJECTS)
            pl = Pipeline(ts)
            k = ts.create(project, "Shipped", description="A change")[0]["key"]
            pl.intake(k, "standard", ["It works"], "agent:coordinator", priority="MEDIUM")
            pl.role(k, "planner", "agent:planner", session="inv-1")
            pl.plan(k, dict(PLAN, affected=["server/tests/test_x.py"]), "agent:planner", session="inv-1")
            pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
            self.assertEqual((ts.get(k)["status"], pl.work(k)["gate"]), ("READY_TO_IMPLEMENT", None), project)
            ts.close()

    def test_a_migration_labelled_command_center_ticket_stays_risky_with_tiers_off(self):
        # CC-156: the migration label is a plan-gate label (PLAN_GATE_LABELS), independent of plan_tiers, so asking
        # for "small" is raised to risky and the ticket still goes to investigation and Jay's plan gate.
        ts = TaskStore(":memory:", PROJECTS)
        pl = Pipeline(ts)
        k = ts.create("commandcenter", "Shipped", description="A change", labels=["migration"])[0]["key"]
        pl.intake(k, "small", ["It works"], "agent:coordinator", priority="MEDIUM")
        self.assertEqual(ts.get(k)["status"], "RESEARCHING")
        self.assertEqual(pl.work(k)["size"], "risky")
        ts.close()

if __name__ == "__main__":
    unittest.main()
