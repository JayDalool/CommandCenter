"""CC-082: approval tiers for GYST and Command Center. The technical reviewer records Tier 1 or 2 at plan review;
Tier 2 opens only Jay's plan gate; no tier ever lowers a size, closes a gate or removes a review stage; every other
project behaves as before."""
import json
import unittest
from unittest import mock

from ccd import flow, pipeline, pipeline_cli, registry
from ccd.pipeline import Pipeline, tier1_refusal_paths
from ccd.tasks import TaskError, TaskStore

from .test_flow import PLAN, WT

PROJECTS = [{"key": "samvision", "name": "SamVision", "prefix": "SV"}, {"key": "gyst", "name": "GYST", "prefix": "GYST"},
            {"key": "commandcenter", "name": "Command Center", "prefix": "CC"},
            {"key": "mfe", "name": "MyFamilyExpenses", "prefix": "MFE"}]
CC_SMALL_FIXES = ["server/ccd/pipeline.py", "web/app/src/x.tsx", "scripts/y.sh", "server/tests/test_x.py"]
RAILS = ["server/ccd/autonomy.py", "server/ccd/broker.py", "server/ccd/security.py", "server/ccd/profiles.py",
         "server/ccd/merge_policy.py", "policy/x.py", "policy/projects/x.toml", ".claude/settings.json",
         ".github/workflows/ci.yml", "AGENTS.md", "CLAUDE.md"]


# The folders the fake checkout has at origin's default branch; ccd reads them with git, which a test must not.
KNOWN = {"server/ccd", "web/app/src", "scripts", "server/tests", "docs", "policy", "internal", "internal/handlers", "web/src",
         "db/migrate", "alembic", "db/migrations", "internal/models", "internal/auth", "internal/crypto"}


class Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(pipeline, "_folders_in_tree", lambda project, folders: set(folders) & KNOWN)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ts = TaskStore(":memory:", PROJECTS)
        self.pl = Pipeline(self.ts)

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
        k = self.planned("gyst", ["internal/x.go", "web/src/Card.tsx"])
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
            k = self.planned(affected=["server/ccd/pipeline.py", path])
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
        "odd path entry": ("commandcenter", {}, ["server/ccd/pipeline.py (new)"]),
        "label floor (auth)": ("gyst", {"labels": ["auth"]}, ["internal/x.go"]),
        "type floor (design)": ("gyst", {"type": "DESIGN"}, ["internal/x.go"]),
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
            k = self.planned(project, ["docs/x.md"] if project == "commandcenter" else ["web/src/Card.tsx"], **fields)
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
        "not a string": 123, "null": None, "a list": ["server/ccd/x.py"], "blank": "", "spaces only": "   ",
        "leading space": " server/ccd/x.py", "trailing space": "server/ccd/x.py ", "newline": "server/ccd/x.py\n",
        "tab": "server/ccd/x.py\tmore", "control character": "server/ccd/x\x07.py", "backslash": "server\\ccd\\x.py",
        "dot dot": "server/../server/ccd/x.py", "dot dot in a name": "server/ccd/a..b.py", "leading slash": "/server/ccd/x.py",
        "tilde": "~/server/ccd/x.py", "trailing slash": "server/ccd/", "comma list": "server/ccd/a.py,server/ccd/b.py",
        "comma and space": "server/ccd/a.py, server/ccd/b.py", "glob": "server/ccd/*.py", "brace": "server/ccd/{a,b}.py",
        "note in parentheses": "server/ccd/x.py (new)", "note after a space": "server/ccd/x.py new",
        "line suffix": "server/ccd/x.py:12", "rename arrow": "server/ccd/x.py -> server/ccd/y.py",
        "a dot folder": ".github/x.py", "a file at the root": "x.py", "a folder that is not there": "nope/x.py",
        "an extension not on the list": "server/ccd/x.sql", "no extension": "server/ccd/Makefile",
        "a dot file": "server/ccd/.hidden", "a dotted folder with no file": "internal/v1.2",
        "upper-case extension": "server/ccd/x.PY", "a migration extension": "internal/001_init.sql",
        "workflow file": "scripts/ci.yml", "data file": "docs/x.json",
    }

    def refusal(self, project, entries):
        meta = registry.pipeline_of(project)
        with mock.patch.object(pipeline, "_folders_in_tree", lambda p, folders: set(folders) & KNOWN):
            return tier1_refusal_paths(project, entries, self.EXTS, meta["tier2_paths"])

    def test_every_odd_entry_makes_the_plan_tier_two_on_both_projects(self):
        for project in ("commandcenter", "gyst"):
            self.assertIsNone(self.refusal(project, ["server/ccd/ok.py"]), project)       # the control: a plain entry passes
            for name, entry in self.ODD.items():
                with self.subTest(project=project, entry=name):
                    self.assertIsNotNone(self.refusal(project, ["server/ccd/ok.py", entry]))

    def test_a_plain_entry_in_an_existing_folder_with_a_listed_type_passes(self):
        for entry in ("server/ccd/pipeline.py", "web/app/src/x.tsx", "scripts/y.sh", "server/tests/test_x.py",
                      "docs/a-b_c.v2.md", "internal/x.go", "web/src/app.css", "web/src/a.js", "web/src/b.jsx",
                      "web/src/c.ts"):
            self.assertIsNone(self.refusal("gyst", [entry]), entry)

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

    def test_a_folder_that_cannot_be_read_is_tier_two(self):
        with mock.patch.object(pipeline, "_folders_in_tree", lambda p, folders: set()):
            self.assertIn("not a folder", tier1_refusal_paths("gyst", ["internal/x.go"], self.EXTS, ()))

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


class RawPlanRoute(Base):
    """The full route: intake cleans the plan, but Tier 1 reads the entries as sent (Codex 3 finding 1)."""
    def test_an_entry_that_cleaning_would_repair_still_bars_tier_one(self):
        for project in ("commandcenter", "gyst"):
            for name, entry in (("blank", ""), ("null", None), ("integer", 7), ("padded", " server/ccd/x.py "),
                                ("note", "server/ccd/x.py (new)"), ("list", "server/ccd/a.py,server/ccd/b.py")):
                with self.subTest(project=project, entry=name):
                    k = self.ts.create(project, "Tier test", description="A change to look at")[0]["key"]
                    self.pl.intake(k, "standard", ["It works"], "agent:coordinator", priority="MEDIUM")
                    self.pl.role(k, "planner", "agent:planner", session="inv-1")
                    self.pl.plan(k, dict(PLAN, affected=["server/ccd/ok.py", entry]), "agent:planner", session="inv-1")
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
        pr = {"ref": "JayDalool/gyst-lifeops#1", "head": head, "ciGreen": True, "draft": False}
        self.review(k, tier, reason)
        tid = self.ts._id_of(k)
        if jay_plan_gate:
            self.assertEqual(self.pl.work(k)["gate"], "plan")
            self.pl.confirm(k, "plan", "jay")
        self.assertIsNone(self.pl._flow(tid)["reviewDue"])      # cleared by the review, or by Jay's confirmation (Tier 2)
        self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        ids = [c["id"] for c in self.pl.work(k)["criteria"]]
        self.pl.user_check(k, "pass", head, "agent:user-reviewer", "tried", {i: "pass" for i in ids}, pr=pr,
                           session="ur-1")
        self.pl.review(k, "APPROVE", head, "agent:reviewer", session="cr-1", pr=pr)
        w = self.pl.work(k)
        self.assertEqual((w["gate"], w["policy"]["merge"]), ("merge", registry.pipeline_of(project)["merge"]))
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.pl.merged(k, pr["ref"], "f" * 40)
        self.pl.verify(k, "pass", "health ok", "agent:verifier")
        w = self.pl.work(k)
        self.assertEqual(w["flow"]["stage"], "release")
        self.assertIsNone(w["gate"])                                                        # no release or deploy gate
        return [json.loads(d).get("gate") for (d,) in self.pl.db.execute(
            "SELECT data FROM ticket_events WHERE kind='pipeline.gate_opened' AND ticket_id=?", (tid,))]

    def test_a_tier_one_ticket_runs_the_whole_route_to_jays_merge_and_release(self):       # c6, c10, c11
        k = self.planned("gyst", ["internal/x.go"])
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
        self.assertTrue(cc["plan_tiers"] and g["plan_tiers"])


if __name__ == "__main__":
    unittest.main()
