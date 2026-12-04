"""HQ QC (CC-122): the live release, shipped-to-live by git ancestry, Jay's pass and fail as ticket events, and
the fail's one note to the lead. Synthetic tickets and a throw-away git repo; no live data."""
import json
import os
import subprocess
import tempfile
import unittest

from ccd import qc
from ccd.daemon import ActionError, Daemon
from ccd.tasks import TaskStore

PROJECTS = [{"key": "commandcenter", "name": "Command Center"}]


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout.strip()


def make_repo():
    """main has A; release r1 is A; a PR commit B lands on main; release r2 is B. C is never merged."""
    repo = tempfile.mkdtemp(prefix="qc-repo-")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "A")
    a = git(repo, "rev-parse", "HEAD")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "B")
    b = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "side", a)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "C")
    c = git(repo, "rev-parse", "HEAD")
    return repo, a, b, c


class Ancestry(unittest.TestCase):
    def setUp(self):
        self.repo, self.a, self.b, self.c = make_repo()

    def test_a_merged_commit_is_an_ancestor_of_a_later_release(self):
        self.assertTrue(qc.is_ancestor(self.repo, self.a, self.b))
        self.assertFalse(qc.is_ancestor(self.repo, self.b, self.a))

    def test_an_unmerged_commit_is_not_shipped(self):
        self.assertFalse(qc.is_ancestor(self.repo, self.c, self.b))

    def test_a_value_that_is_not_a_commit_is_refused_without_git(self):
        self.assertFalse(qc.is_ancestor(self.repo, "--all", self.b))
        self.assertFalse(qc.is_ancestor(self.repo, "main", self.b))

    def test_shipped_is_only_what_the_live_release_contains_with_its_release_time(self):
        releases = [("20261201T000000Z", self.a), ("20261202T000000Z", self.b)]
        merges = [{"key": "CC-1", "sha": self.a}, {"key": "CC-2", "sha": self.b}, {"key": "CC-3", "sha": self.c}]
        out = qc.shipped_records(self.repo, merges, releases, self.b)
        keys = [m["key"] for m in out]
        self.assertEqual(keys, ["CC-1", "CC-2"])
        self.assertEqual(out[0]["shippedAt"], "20261201T000000Z")   # the earliest release containing it
        self.assertEqual(out[1]["shippedAt"], "20261202T000000Z")
        self.assertEqual(out[1]["userCheck"], qc.USER_CHECK_NONE)  # no user check: still a card, said plainly


class LiveRelease(unittest.TestCase):
    def test_the_release_name_web_current_points_at(self):
        d = tempfile.mkdtemp(prefix="qc-web-")
        os.makedirs(os.path.join(d, "releases", "20261204T020958Z-c061d90"))
        os.symlink("releases/20261204T020958Z-c061d90", os.path.join(d, "current"))
        self.assertEqual(qc.live_release(os.path.join(d, "current")), ("20261204T020958Z", "c061d90"))
        self.assertEqual(qc.live_release(os.path.join(d, "missing")), (None, None))


class Verdicts(unittest.TestCase):
    """act_qc and the event rows, on a real TaskStore; the daemon method is called on a stand-in object."""

    def setUp(self):
        self.store = TaskStore(os.path.join(tempfile.mkdtemp(prefix="qc-tasks-"), "tasks.db"), PROJECTS)
        self.t, _ = self.store.create("commandcenter", "synthetic card")
        self.key = self.t["key"]
        self.fake = type("D", (), {"tasks": self.store})()

    def decide(self, result, note="", developer=True, actor="jay"):
        return Daemon.act_qc(self.fake, self.key, result, note, actor, developer=developer)

    def test_pass_and_fail_are_refused_without_developer_unlock(self):
        with self.assertRaises(ActionError) as ctx:
            self.decide("pass", developer=False)
        self.assertEqual(ctx.exception.status, 403)

    def test_only_jay_may_decide(self):
        with self.assertRaises(ActionError) as ctx:
            self.decide("pass", actor="cto")
        self.assertEqual(ctx.exception.status, 403)

    def test_a_fail_needs_a_note_and_a_note_over_the_limit_is_refused(self):
        with self.assertRaises(ActionError) as ctx:
            self.decide("fail", "")
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(ActionError) as ctx:
            self.decide("fail", "x" * (qc.MAX_NOTE + 1))
        self.assertEqual(ctx.exception.status, 400)

    def test_a_second_fail_on_a_failed_card_is_refused_so_the_lead_gets_it_once(self):
        self.decide("fail", "the button does nothing")
        with self.assertRaises(ActionError) as ctx:
            self.decide("fail", "again")
        self.assertEqual(ctx.exception.status, 409)

    def test_a_pass_is_recorded_as_a_ticket_event_that_survives_a_reopen(self):
        self.decide("pass")
        path = self.store.db.execute("PRAGMA database_list").fetchone()[2]
        again = TaskStore(path, PROJECTS)
        kinds = [r[0] for r in again.db.execute(
            "SELECT e.kind FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id WHERE t.key=? "
            "AND e.kind LIKE 'qc.%'", (self.key,))]
        self.assertEqual(kinds, ["qc.pass"])

    def test_an_unknown_ticket_is_404(self):
        with self.assertRaises(ActionError) as ctx:
            Daemon.act_qc(self.fake, "CC-99999", "pass", "", "jay", developer=True)
        self.assertEqual(ctx.exception.status, 404)


class Cards(unittest.TestCase):
    def test_no_live_release_means_no_cards_and_the_query_still_runs(self):
        store = TaskStore(os.path.join(tempfile.mkdtemp(prefix="qc-cards-"), "tasks.db"), PROJECTS)
        fake = type("D", (), {"tasks": store})()
        share = tempfile.mkdtemp(prefix="qc-share-")
        old = os.environ.get("CCD_SHARE_DIR")
        os.environ["CCD_SHARE_DIR"] = share
        try:
            out = Daemon.qc_state(fake)
        finally:
            if old is None:
                os.environ.pop("CCD_SHARE_DIR", None)
            else:
                os.environ["CCD_SHARE_DIR"] = old
        self.assertEqual(out["cards"], [])
        self.assertEqual(out["live"], {"stamp": None, "sha": None})


if __name__ == "__main__":
    unittest.main()
