"""CC-082: approval tiers for GYST and Command Center. The technical reviewer records Tier 1 or 2 at plan review;
Tier 2 opens only Jay's plan gate; no tier ever lowers a size, closes a gate or removes a review stage; every other
project behaves as before."""
import json
import unittest

from ccd import flow, pipeline, pipeline_cli, registry
from ccd.pipeline import Pipeline, plain_path, tier2_hit
from ccd.tasks import TaskError, TaskStore

from .test_flow import PLAN, WT

PROJECTS = [{"key": "samvision", "name": "SamVision", "prefix": "SV"}, {"key": "gyst", "name": "GYST", "prefix": "GYST"},
            {"key": "commandcenter", "name": "Command Center", "prefix": "CC"},
            {"key": "mfe", "name": "MyFamilyExpenses", "prefix": "MFE"}]
CC_SMALL_FIXES = ["server/ccd/pipeline.py", "web/app/src/x.tsx", "scripts/y.sh", "server/tests/test_x.py"]
RAILS = ["server/ccd/autonomy.py", "server/ccd/broker.py", "server/ccd/security.py", "server/ccd/profiles.py",
         "server/ccd/merge_policy.py", "policy/projects/x.toml", ".claude/settings.json", ".github/workflows/ci.yml",
         "AGENTS.md", "CLAUDE.md"]


class Base(unittest.TestCase):
    def setUp(self):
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


class RailMatching(unittest.TestCase):
    """The match fails closed (tech review amendments 1 and 2)."""
    CC = registry.pipeline_of("commandcenter")["tier2_paths"]

    def test_odd_spellings_still_hit(self):
        for e in ("server/ccd/profiles.py:99-105", "server/ccd/autonomy.py (note)", "server/ccd", "policy",
                  "server/ccd/*.py", "Policy/projects/x.toml", "./policy/x.toml", "server/ccd/", "../x", "/etc/x"):
            self.assertIsNotNone(tier2_hit(e, self.CC), e)

    def test_agent_files_and_dot_paths_hit_anywhere(self):
        for e in ("AGENTS.md", "CLAUDE.md", "docs/x/CLAUDE.md", "a/GEMINI.md", "a/SKILL.md", ".codex/config.toml",
                  ".mcp.json", ".claude/settings.json"):
            self.assertIsNotNone(tier2_hit(e, self.CC), e)

    def test_a_rename_destination_a_symlink_target_and_trailing_text_are_checked_too(self):
        for e in ("web/app/src/x.tsx -> server/ccd/profiles.py", "docs/a.md => policy/projects/x.toml",
                  "scripts/y.sh (symlink to ../.claude/settings.json)", "web/x.ts renamed to AGENTS.md",
                  "docs/a.md (moved from .github/workflows/ci.yml)"):
            self.assertIsNotNone(tier2_hit(e, self.CC), e)

    def test_only_a_plain_path_is_ever_read_as_a_path(self):                               # q250
        for e in ("server/ccd/pipeline.py:99", "server/ccd/{a,b}.py", "web/{x.ts => y.ts}", '"a b.py"', "'x.py'",
                  "a.py, b.py", "a.py -> b.py", "x.py (new)", "x.py new", "server/*.py", "/abs/x.py", "a/../b.py",
                  "a\\b.py", "./x.py", "dir/", "", "a/./b.py", "x.py\n", "ünï.py"):
            self.assertFalse(plain_path(e), repr(e))
            self.assertIsNotNone(tier2_hit(e, self.CC), repr(e))
        for e in ("server/ccd/pipeline.py", "web/app/src/x.tsx", "docs/a-b_c.v2.md", "scripts/y.sh"):
            self.assertTrue(plain_path(e), e)
        # a harmless-looking entry is never repaired: the odd form alone makes the plan Tier 2
        self.assertIn("not a plain path", tier2_hit("web/app/src/x.tsx (new)", self.CC))

    def test_a_broad_folder_entry_on_gyst_is_ambiguous_so_tier_two(self):
        g = registry.pipeline_of("gyst")["tier2_paths"]
        for e in ("internal", "internal/handlers", "app", "db"):
            self.assertIsNotNone(tier2_hit(e, g), e)
        for e in ("internal/handlers/x.go", "web/src/Card.tsx"):
            self.assertIsNone(tier2_hit(e, g), e)

    def test_the_github_reason_names_ci(self):
        self.assertIn("CI", tier2_hit(".github/workflows/ci.yml", self.CC))
        self.assertNotIn("agent", tier2_hit(".github/workflows/ci.yml", self.CC))

    def test_ordinary_paths_do_not(self):
        for e in ("server/ccd/pipeline.py", "web/app/src/x.tsx", "scripts/y.sh", "server/tests/test_x.py",
                  "docs/FLOW.md", "server/ccd/tasks.py"):
            self.assertIsNone(tier2_hit(e, self.CC), e)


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

    def test_a_tier_one_ticket_runs_the_whole_route_to_jays_merge_and_release(self):       # c6, c10, c11
        head = "abcdef1234567890abcdef1234567890abcdef12"
        pr = {"ref": "JayDalool/gyst-lifeops#1", "head": head, "ciGreen": True, "draft": False}
        k = self.planned("gyst", ["internal/x.go"])
        self.review(k, 1, "a fix")
        tid = self.ts._id_of(k)
        self.assertIsNone(self.pl._flow(tid)["reviewDue"])                                 # cleared
        self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        ids = [c["id"] for c in self.pl.work(k)["criteria"]]
        self.pl.user_check(k, "pass", head, "agent:user-reviewer", "tried", {i: "pass" for i in ids}, pr=pr,
                           session="ur-1")
        self.pl.review(k, "APPROVE", head, "agent:reviewer", session="cr-1", pr=pr)
        w = self.pl.work(k)
        self.assertEqual((w["gate"], w["policy"]["merge"]), ("merge", "owner"))             # Jay's merge gate
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.pl.merged(k, pr["ref"], "f" * 40)
        self.pl.verify(k, "pass", "health ok", "agent:verifier")
        w = self.pl.work(k)
        self.assertEqual(w["flow"]["stage"], "release")
        self.assertIsNone(w["gate"])                                                        # no release or deploy gate
        gates = [json.loads(d).get("gate") for (d,) in self.pl.db.execute(
            "SELECT data FROM ticket_events WHERE kind='pipeline.gate_opened'")]
        self.assertEqual(gates, ["merge"])
        self.assertEqual(registry.pipeline_of("gyst")["merge"], "owner")
        self.assertEqual(registry.pipeline_of("commandcenter")["merge"], "low-risk")      # unchanged; auto_merge is off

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
