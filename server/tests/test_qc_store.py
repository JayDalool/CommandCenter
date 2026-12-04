"""HQ QC (CC-122): the live release, shipped-to-live by git ancestry, Jay's pass and fail as ticket events, and
the fail's one note to the lead. Synthetic tickets and a throw-away git repo; no live data."""
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from ccd import flow, qc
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
        # CC-1 is only in the oldest kept release: its date is "on or before" that stamp, not invented.
        self.assertEqual(out[0]["shippedAt"], "")
        self.assertEqual(out[0]["releaseNote"], "on or before 20261201T000000Z")
        self.assertEqual(out[1]["shippedAt"], "20261202T000000Z")
        self.assertEqual(out[1]["releaseNote"], "")
        self.assertEqual(out[1]["userCheck"], qc.USER_CHECK_NONE)  # no user check: still a card, said plainly


class LiveRelease(unittest.TestCase):
    def test_the_release_name_web_current_points_at(self):
        d = tempfile.mkdtemp(prefix="qc-web-")
        os.makedirs(os.path.join(d, "releases", "20261204T020958Z-c061d90"))
        os.symlink("releases/20261204T020958Z-c061d90", os.path.join(d, "current"))
        self.assertEqual(qc.live_release(os.path.join(d, "current")), ("20261204T020958Z", "c061d90"))
        self.assertEqual(qc.live_release(os.path.join(d, "missing")), (None, None))


UI_LINE = "- [ ] {key} · Check the thing · http://127.0.0.1:7777/#/budgets\n"


def live_release_fake():
    """The release check, faked: every merged ticket is in the live release. The real check is tested on a throw-away
    repo (ShowsWhatShipped, LiveRelease); these tests are about the decision that follows it."""
    return [mock.patch.object(qc, "live_release", return_value=("20261204T020958Z", "b" * 40)),
            mock.patch.object(qc, "shipped_records",
                              side_effect=lambda repo, merges, releases, live: [{"key": m["key"]} for m in merges])]


def ship(store, key, sha="0" * 40):
    """Make a ticket a shipped card: a merged PR in the store (the release check is tested separately)."""
    tid = store._id_of(key)
    store.db.execute("INSERT OR IGNORE INTO ticket_work(ticket_id, updated_at) VALUES (?, 0)", (tid,))
    store.db.execute("UPDATE ticket_work SET merge=? WHERE ticket_id=?", (json.dumps({"sha": sha}), tid))
    store.db.commit()


class Verdicts(unittest.TestCase):
    """act_qc and the event rows, on a real TaskStore; the daemon method is called on a stand-in object."""

    def setUp(self):
        self.store = TaskStore(os.path.join(tempfile.mkdtemp(prefix="qc-tasks-"), "tasks.db"), PROJECTS)
        self.t, _ = self.store.create("commandcenter", "synthetic card")
        self.key = self.t["key"]
        ship(self.store, self.key)
        self.fake = type("D", (), {"tasks": self.store, "_qc_ui_text": lambda self_: UI_LINE.format(key=self.key)})()
        for p in live_release_fake():
            p.start()
            self.addCleanup(p.stop)

    def test_a_merged_change_not_yet_in_the_live_release_is_not_decided(self):
        with mock.patch.object(qc, "shipped_records", return_value=[]):
            with self.assertRaises(ActionError) as ctx:
                self.decide("pass")
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("not live yet", ctx.exception.message)

    def test_a_note_that_is_not_text_is_refused(self):
        for bad in (["it crashes"], {"note": "x"}, 7):
            with self.assertRaises(ActionError) as ctx:
                self.decide("fail", note=bad)
            self.assertEqual(ctx.exception.status, 400)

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

    def test_a_second_fail_is_refused_once_the_lead_has_the_first(self):
        self.decide("fail", "the button does nothing")
        Daemon.qc_sent(self.fake, self.key, "nudged")
        with self.assertRaises(ActionError) as ctx:
            self.decide("fail", "again")
        self.assertEqual(ctx.exception.status, 409)

    def test_a_fail_that_did_not_reach_the_lead_can_be_sent_again(self):
        self.decide("fail", "the button does nothing")
        Daemon.qc_sent(self.fake, self.key, "lead-offline")
        self.decide("fail", "the button does nothing")     # no 409: nothing reached the lead

    def test_only_a_card_can_be_decided(self):
        other, _ = self.store.create("commandcenter", "not merged")
        with self.assertRaises(ActionError) as ctx:
            Daemon.act_qc(self.fake, other["key"], "pass", "", "jay", developer=True)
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
        fake = type("D", (), {"tasks": store, "pipeline": None, "_qc_ui_text": lambda self_: ""})()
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


class ShowsWhatShipped(unittest.TestCase):
    """A card carries what changed, the user check recorded for the ticket and its screenshots and links, and the
    version is the release web/current serves. Built on a throw-away repo and a throw-away release folder."""

    def test_a_ticket_with_a_user_check_shows_it_on_its_card(self):
        repo, a, b, _c = make_repo()
        share = tempfile.mkdtemp(prefix="qc-live-")
        os.makedirs(os.path.join(share, "web", "releases", "20261204T020958Z-" + b[:7]))
        os.symlink("releases/20261204T020958Z-" + b[:7], os.path.join(share, "web", "current"))
        store = TaskStore(os.path.join(tempfile.mkdtemp(prefix="qc-show-"), "tasks.db"), PROJECTS)
        t, _ = store.create("commandcenter", "Budgets: weekly amount")
        key, tid = t["key"], store._id_of(t["key"])
        store.db.execute("INSERT OR IGNORE INTO ticket_work(ticket_id, updated_at) VALUES (?, 0)", (tid,))
        store.db.execute("UPDATE ticket_work SET merge=?, plan=? WHERE ticket_id=?",
                         (json.dumps({"pr": "JayDalool/CommandCenter#999", "sha": a}),
                          json.dumps({"summary": "Weekly budget saves with a Developer Unlock check"}), tid))
        check = {"result": "pass", "by": "jay", "head": b}
        store.db.execute("INSERT OR IGNORE INTO ticket_flow(ticket_id, updated_at) VALUES (?, 0)", (tid,))
        store.db.execute("UPDATE ticket_flow SET user_check=? WHERE ticket_id=?", (json.dumps(check), tid))
        store.db.execute("INSERT INTO ticket_evidence(ticket_id, at, actor, stage, kind, ref, note) "
                         "VALUES (?,0,'jay','ui','screenshot','https://example.invalid/budgets.png','')", (tid,))
        store.db.commit()
        flow_row = {"userCheck": check, "criteria": [{"id": "c1", "text": "Weekly budget saves"}], "requirements": []}
        pipe = type("P", (), {"_has_flow": lambda self: True, "_flow": lambda self, _tid: flow_row})()
        fake = type("D", (), {"tasks": store, "pipeline": pipe, "_qc_ui_text": lambda self_: UI_LINE.format(key=key)})()
        old = os.environ.get("CCD_SHARE_DIR")
        os.environ["CCD_SHARE_DIR"] = share
        try:
            out = Daemon.qc_state(fake, repo=repo)
        finally:
            if old is None:
                os.environ.pop("CCD_SHARE_DIR", None)
            else:
                os.environ["CCD_SHARE_DIR"] = old
        card = next(c for c in out["cards"] if c["key"] == key)
        self.assertEqual(card["changed"], "Weekly budget saves with a Developer Unlock check")
        owed = flow.user_check_owed(flow_row, head=b)     # the verdict is flow's; the card shows it
        says = "counts" if owed is None else f"does not count yet ({owed})"
        self.assertEqual(card["evidence"]["userCheck"], f"user check {says} by jay on {b[:7]}")
        self.assertEqual(card["evidence"]["screenshots"], ["https://example.invalid/budgets.png"])
        self.assertEqual(card["version"], b[:7])
        self.assertEqual(card["expected"], "Weekly budget saves")   # the ticket's acceptance criteria


class CardLinksAndOrder(unittest.TestCase):
    """Through qc_state, not the builder alone: an absolute UI_TESTS URL reaches the card as written, and two cards in
    one release keep the same order across loads."""

    def test_absolute_ui_link_and_a_stable_order_across_loads(self):
        repo, a, b, _c = make_repo()
        share = tempfile.mkdtemp(prefix="qc-order-")
        os.makedirs(os.path.join(share, "web", "releases", "20261204T020958Z-" + b[:7]))
        os.symlink("releases/20261204T020958Z-" + b[:7], os.path.join(share, "web", "current"))
        store = TaskStore(os.path.join(tempfile.mkdtemp(prefix="qc-order-db-"), "tasks.db"), PROJECTS)
        ui = ""
        keys = []
        for n, url in enumerate(["https://example.invalid/budgets", "https://example.invalid/settings"]):
            t, _ = store.create("commandcenter", f"Card {n}")
            keys.append(t["key"])
            ship(store, t["key"], a)
            ui += f"- [ ] {t['key']} · Check card {n} · {url}\n"
        pipe = type("P", (), {"_has_flow": lambda self: False})()
        fake = type("D", (), {"tasks": store, "pipeline": pipe, "_qc_ui_text": lambda self_: ui})()
        old = os.environ.get("CCD_SHARE_DIR")
        os.environ["CCD_SHARE_DIR"] = share
        try:
            first = Daemon.qc_state(fake, repo=repo)
            second = Daemon.qc_state(fake, repo=repo)
        finally:
            if old is None:
                os.environ.pop("CCD_SHARE_DIR", None)
            else:
                os.environ["CCD_SHARE_DIR"] = old
        self.assertEqual([c["key"] for c in first["cards"]], [c["key"] for c in second["cards"]])
        self.assertEqual(sorted(c["key"] for c in first["cards"]), sorted(keys))
        by_key = {c["key"]: c for c in first["cards"]}
        self.assertEqual(by_key[keys[0]]["link"], "https://example.invalid/budgets")
        self.assertEqual(by_key[keys[1]]["link"], "https://example.invalid/settings")


if __name__ == "__main__":
    unittest.main()
