"""The user check rests on what the reviewer saw the running change do (Jay, PR #154 review, 2026-11-29).

Observations (a sentence per criterion) are kept apart from proof (files ccd opens itself in the reviewed head's
evidence folder); UI work needs distinct desktop and phone screenshots of known width; a docs/tests label alone never
skips the user check; and tickets in flight when this lands cannot slip past it."""
import json
import os
import unittest
from pathlib import Path

from ccd import evidence, flow, pipeline_cli, sources
from tests.test_flow import HEAD, HEAD2, Base, png

MARKS = ["c1=pass:opened comps for a sold home; five showed", "c2=pass:checked each comp; all use sold dates"]


class Observations(Base):
    def setUp(self):
        super().setUp()
        self.k = self.approved()
        self.in_review(self.k)
        self.save(self.k, HEAD, "out.txt")

    def check(self, marks, proof=("out.txt",), result="pass", head=HEAD):
        return self.pl.user_check(self.k, result, head, "agent:user-reviewer", "ran it", marks, pr=self.pr(head),
                                  open_prs=[self.pr(head)], session="ur-1", proof=list(proof))

    def test_every_criterion_needs_its_own_observation(self):
        msg = self.refused(409, self.check, [MARKS[0], "c2=pass"])
        self.assertIn("c2", msg)
        self.assertNotIn("c1", msg)
        self.refused(409, self.check, [MARKS[0], "c2=pass:looks fine"])               # too short to say anything
        self.assertIn("same observation", self.refused(409, self.check, ["c1=pass:opened it and it worked",
                                                                          "c2=pass:opened it and it worked"]))

    def test_an_observation_is_not_proof(self):
        msg = self.refused(409, self.check, MARKS, proof=())
        self.assertIn("not proof", msg)

    def test_observations_and_proof_are_recorded_apart(self):
        self.check(MARKS)
        uc = self.pl.work(self.k)["userCheck"]
        self.assertEqual(uc["observations"], {"c1": MARKS[0][8:], "c2": MARKS[1][8:]})
        self.assertEqual([(p["ref"], p["kind"]) for p in uc["proof"]], [("out.txt", "file")])
        self.assertEqual(len(uc["proof"][0]["sha256"]), 64)
        self.assertTrue(flow.user_check_passed({"userCheck": uc}, HEAD))

    def test_a_new_mark_at_a_new_head_drops_the_old_observation(self):
        self.check([MARKS[0], "c2=fail:the second comp uses a listing date"], proof=(), result="fail")
        self.ts.update(self.k, {"status": "IN_REVIEW"}, "system:automation", trigger="new head")
        self.save(self.k, HEAD2, "out.txt")
        msg = self.refused(409, self.check, ["c1=pass", "c2=pass:checked each comp; all use sold dates"],
                           head=HEAD2)
        self.assertIn("c1", msg)


class Proof(Base):
    def setUp(self):
        super().setUp()
        self.k = self.approved()
        self.in_review(self.k)

    def check(self, proof, result="pass", key=None):
        return self.pl.user_check(key or self.k, result, HEAD, "agent:user-reviewer", "ran it", MARKS,
                                  pr=self.pr(), open_prs=[self.pr()], session="ur-1", proof=proof)

    def folder(self, head=HEAD):
        return Path(self._ev.name) / "samvision" / self.k / head

    def test_a_named_file_must_exist(self):
        self.assertIn("no evidence folder", self.refused(409, self.check, ["out.txt"]))
        self.save(self.k, HEAD, "other.txt")
        self.assertIn("does not exist", self.refused(409, self.check, ["out.txt"]))

    def test_proof_from_another_heads_folder_does_not_count(self):
        self.save(self.k, HEAD2, "out.txt")
        self.refused(409, self.check, ["out.txt"])
        self.folder().mkdir(parents=True)
        self.refused(409, self.check, ["out.txt"])

    def test_another_tickets_proof_does_not_count(self):
        other = self.approved()
        self.save(other, HEAD, "out.txt")
        self.refused(409, self.check, ["out.txt"])

    def test_links_paths_empty_files_and_symlinks_are_refused(self):
        self.assertIn("link is not proof", self.refused(400, self.check, ["https://example.com/shot.png"]))
        self.refused(400, self.check, ["../SV-2/out.txt"])
        self.refused(400, self.check, ["sub/out.txt"])
        self.save(self.k, HEAD, "empty.txt", b"")
        self.assertIn("empty", self.refused(409, self.check, ["empty.txt"]))
        real = self.save(self.k, HEAD, "real.txt")
        os.symlink(self.folder() / real, self.folder() / "link.txt")
        self.assertIn("link", self.refused(409, self.check, ["link.txt"]))

    def test_a_linked_head_folder_is_refused(self):
        other = self.folder(HEAD2)
        other.mkdir(parents=True)
        (other / "out.txt").write_bytes(b"made for another head")
        os.symlink(other, self.folder())
        self.assertIn("not a folder", self.refused(409, self.check, ["out.txt"]))

    def test_no_evidence_folder_configured_refuses_a_pass(self):
        self.pl.evidence_root = None
        self.refused(409, self.check, ["out.txt"])

    def test_a_fails_proof_is_checked_too_and_a_fail_needs_none(self):
        self.refused(409, self.check, ["missing.png"], result="fail")
        t, _, _ = self.check([], result="fail")
        self.assertEqual(t["status"], "IN_PROGRESS")

    def test_each_proof_is_kept_as_evidence_with_its_hash_and_size(self):
        self.save(self.k, HEAD, "shot.png", png(1280, 800))
        self.save(self.k, HEAD, "out.txt")
        self.check(["shot.png", "out.txt"])
        rows = [e for e in self.pl.work(self.k)["evidence"] if e["actor"] == "agent:user-reviewer"]
        self.assertEqual([(e["kind"], e["ref"]) for e in rows],
                         [("screenshot", f"{HEAD}/shot.png"), ("file", f"{HEAD}/out.txt")])
        self.assertIn("1280x800", rows[0]["note"])
        self.assertIn("sha256 ", rows[0]["note"])
        self.assertIn(f"user check proof at {HEAD[:7]}", rows[1]["note"])

    def test_developer_evidence_is_not_user_check_proof(self):
        self.pl.evidence(self.k, "screenshot", "after.png", "the developer's own screenshot", "agent:implementer")
        self.assertIn("proof", self.refused(409, self.check, []))


class UiScreens(Base):
    def setUp(self):
        super().setUp()
        self.k = self.approved(labels=["ui"])
        self.in_review(self.k)

    def check(self, proof, actor="agent:user-reviewer"):
        return self.pl.user_check(self.k, "pass", HEAD, actor, "ran it", MARKS, pr=self.pr(), session="ur-1",
                                  proof=proof)

    def test_needs_a_desktop_and_a_phone_screenshot(self):
        self.save(self.k, HEAD, "d.png", png(1280, 900))
        self.save(self.k, HEAD, "p.png", png(375, 812))
        self.assertIn("desktop and a phone", self.refused(409, self.check, ["d.png", "p.png"]))   # views not named
        self.assertIn("desktop and a phone", self.refused(409, self.check, ["desktop=d.png"]))
        self.check(["desktop=d.png", "phone=p.png"])
        views = {p["view"]: (p["width"], p["height"]) for p in self.pl.work(self.k)["userCheck"]["proof"]}
        self.assertEqual(views, {"desktop": (1280, 900), "phone": (375, 812)})

    def test_widths_are_checked_from_the_file(self):
        self.save(self.k, HEAD, "wide.png", png(1440, 900))
        self.save(self.k, HEAD, "p.png", png(375, 812))
        self.assertIn("1440 px wide", self.refused(409, self.check, ["desktop=wide.png", "phone=p.png"]))
        self.save(self.k, HEAD, "d.png", png(1280, 900))
        self.save(self.k, HEAD, "tablet.png", png(768, 1024))
        self.refused(409, self.check, ["desktop=d.png", "phone=tablet.png"])
        self.save(self.k, HEAD, "p2x.png", png(750, 1624))                               # device scale 2
        self.check(["desktop=d.png", "phone=p2x.png"])

    def test_the_same_picture_twice_is_not_two_screens(self):
        data = png(1280, 900)
        self.save(self.k, HEAD, "d.png", data)
        self.save(self.k, HEAD, "d-copy.png", data)
        self.refused(409, self.check, ["desktop=d.png", "phone=d-copy.png"])            # 1280 is not a phone width
        self.save(self.k, HEAD, "p.png", png(375, 812))
        self.assertIn("same file", self.refused(409, self.check, ["desktop=d.png", "d-copy.png", "phone=p.png"]))

    def test_a_text_file_is_not_a_screenshot(self):
        self.save(self.k, HEAD, "d.png", b"not really a png")
        self.save(self.k, HEAD, "p.png", png(375, 812))
        self.assertIn("not a PNG or JPEG", self.refused(409, self.check, ["desktop=d.png", "phone=p.png"]))

    def test_a_design_reviewer_needs_both_screens_on_any_ticket(self):
        k = self.approved()
        self.in_review(k)
        self.save(k, HEAD, "out.txt")
        self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:design-reviewer", "ran it", MARKS,
                     pr=self.pr(), session="dr-1", proof=["out.txt"])


class DocsOnlyLabel(Base):
    """A docs/tests/chore label skips the user check on a small ticket only when the PR's files agree."""

    def docs_pr(self, files, complete=True, head=HEAD):
        return dict(self.pr(head), files=files, filesComplete=complete)

    def approve(self, k, pr):
        return self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=pr)

    def ticket_with(self, label):
        k = self.sized("small", labels=[label])
        self.in_review(k)
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "codeReview")
        return k

    def test_docs_and_tests_files_only_skip_the_user_check(self):
        k = self.ticket_with("docs")
        self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "ok", pr=self.pr(), session="u")
        t, _, _ = self.approve(k, self.docs_pr(["docs/flow/FLOW.md", "README.md", "server/tests/test_flow.py"]))
        self.assertEqual(t["status"], "READY_TO_MERGE")
        k2 = self.ticket_with("chore")
        self.assertEqual(self.approve(k2, self.docs_pr(["web/app/e2e/flow.ts", "web/app/tests/a.test.tsx"]))[0]
                         ["status"], "READY_TO_MERGE")

    def test_a_behaviour_change_under_a_docs_label_is_refused(self):
        k = self.ticket_with("docs")
        msg = self.refused(409, self.approve, k, self.docs_pr(["docs/API.md", "server/ccd/pipeline.py"]))
        self.assertIn("server/ccd/pipeline.py", msg)
        self.assertIn("remove the label", msg)
        self.refused(409, self.approve, k, self.docs_pr(["web/app/src/App.tsx", "server/ccd/flow.py"]))

    def test_unknown_or_partial_files_fail_closed(self):
        k = self.ticket_with("tests")
        self.assertIn("could not read", self.refused(409, self.approve, k, self.pr()))
        self.refused(409, self.approve, k, self.docs_pr([]))
        self.assertIn("more files", self.refused(409, self.approve, k, self.docs_pr(["docs/a.md"], complete=False)))
        self.refused(409, self.approve, k, self.docs_pr(["docs/a.md"], head=HEAD2))      # files of another head

    def test_a_docs_label_never_drops_the_check_from_ui_or_standard_tickets(self):
        k = self.sized("small", labels=["docs", "ui"])
        self.in_review(k)
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "userCheck")
        k2 = self.approved(labels=["docs"])
        self.in_review(k2)
        self.assertEqual(self.pl.work(k2)["flow"]["stage"], "userCheck")

    def test_the_github_poll_reads_each_prs_files_with_its_head(self):
        node = {"number": 1, "title": "t", "url": "u", "isDraft": False, "headRefName": "b", "headRefOid": HEAD,
                "updatedAt": "", "labels": {"nodes": []}, "commits": {"nodes": []},
                "files": {"totalCount": 2, "nodes": [{"path": "docs/a.md"}, {"path": "server/ccd/x.py"}]}}
        repo = {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}, "pullRequests": {"nodes": [node]},
                "merged": {"nodes": []}, "closed": {"nodes": []}, "ref": None}
        pr = sources.reshape({"data": {"repository": repo}})["prs"][0]
        self.assertEqual((pr["files"], pr["filesComplete"]), (["docs/a.md", "server/ccd/x.py"], True))
        node["files"]["totalCount"] = 250
        self.assertFalse(sources.reshape({"data": {"repository": repo}})["prs"][0]["filesComplete"])
        self.assertIn("files(first: 100)", sources.GITHUB_QUERY)


class InFlight(Base):
    """Tickets already moving when this lands: nothing slips past the stricter user check."""

    def old_rules_pass(self, k, head=HEAD):
        # What a pass recorded before PR #154 looks like: no observations, no proof.
        tid = self.ts._id_of(k)
        with self.ts.db:
            crit = [dict(c, state="pass", head=head, by="agent:user-reviewer") for c in self.pl.work(k)["criteria"]]
            self.pl._flow_set(tid, 1.0, criteria=crit, user_check={"result": "pass", "head": head, "pr": None,
                                                                    "by": "agent:user-reviewer", "session": "old",
                                                                    "at": 1.0, "note": "looked fine"})

    def old_approval(self, k, head=HEAD):
        with self.ts.db:
            self.ts.db.execute("UPDATE ticket_work SET review_verdict='APPROVE', review_head=? WHERE ticket_id=?",
                               (head, self.ts._id_of(k)))

    def test_an_old_pass_without_proof_no_longer_counts(self):
        k = self.approved()
        self.in_review(k)
        self.old_rules_pass(k)
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "userCheck")
        self.assertIn("user check", self.refused(409, self.pl.review, k, "APPROVE", HEAD, "agent:reviewer",
                                                 session="cr-1", pr=self.pr()))
        # Criteria passed under the old rules carry no observation, so the new check marks them again.
        self.save(k, HEAD, "out.txt")
        self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "ran it", [],
                     pr=self.pr(), session="ur-1", proof=["out.txt"])
        self.passed(k)
        self.assertEqual(self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1",
                                        pr=self.pr())[0]["status"], "READY_TO_MERGE")

    def test_an_approved_small_ticket_still_in_review_waits_for_the_user_check(self):
        k = self.sized("small")
        self.in_review(k)
        self.old_approval(k)
        self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "IN_REVIEW")                     # green CI alone no longer promotes it
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "userCheck")
        self.passed(k)
        self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")

    def test_a_ticket_already_ready_to_merge_stays_until_a_new_head(self):
        k = self.sized("small")
        self.in_review(k)
        self.old_approval(k)
        self.ts.update(k, {"status": "READY_TO_MERGE"}, "system:automation", trigger="approved before PR #154")
        self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.sync_pr(k, self.pr(HEAD2))                                # new commits: back to review ...
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "userCheck")   # ... and now through the user check


class Cli(unittest.TestCase):
    def test_proof_names_and_views_pass_through(self):
        _, _, body, actor = pipeline_cli.build(["user-check", "SV-1", "pass", "--head", HEAD, "--session", "u",
                                                "--note", "ok", "--criterion", "c1=pass:saw it",
                                                "--proof", "desktop=a.png", "--proof", "phone=b.png"])
        self.assertEqual((actor, body["proof"]), ("agent:user-reviewer", ["desktop=a.png", "phone=b.png"]))

    def test_parse(self):
        self.assertEqual(evidence.parse(["desktop=a.png", "out.txt", {"view": "phone", "ref": "b.png"}, "out.txt"]),
                         [("desktop", "a.png"), (None, "out.txt"), ("phone", "b.png")])
        with self.assertRaises(Exception):
            evidence.parse(["tablet=a.png"])
        self.assertEqual(json.loads(json.dumps(evidence.VIEWS)), {"desktop": 1280, "phone": 375})


if __name__ == "__main__":
    unittest.main()
