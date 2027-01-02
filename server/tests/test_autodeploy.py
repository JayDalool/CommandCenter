"""CC-128: Jay's standing auto-deploy policy (ccd/autodeploy.py, Pipeline.auto_deployed, launch_context.py).

Fake clocks, git, journal, context and GitHub throughout: no real repository, token, network or release data.
Fixture tokens only (the signer is an HMAC under a made-up secret)."""
import asyncio
import hashlib
import hmac
import itertools
import json
import os
import shutil
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

from ccd import audit as audit_mod
from ccd import autodeploy, launch_context
from ccd.autodeploy import AutoDeploy, Switch, SwitchError
from ccd.pipeline import Pipeline
from ccd.store import Store
from ccd.tasks import TaskError, TaskStore
from tests.helpers import verify_as

PROJECTS = [{"key": "gyst", "name": "GYST", "prefix": "GYST"}, {"key": "commandcenter", "name": "Command Center", "prefix": "CC"}]
TO, FROM = "b" * 40, "a" * 40
SHAS = ["b" * 40, "c" * 40, "d" * 40]
WEB = "20261210-bbbbbbbbbbbb"
PREV_AT, PRESS_AT, START_AT = 1000.0, 1500.0, 2000.0


def sign(msg):
    return hmac.new(b"fixture-secret", b"ccd-sign\0" + msg.encode(), hashlib.sha256).hexdigest()


class Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock(10.0)
        self.ts = TaskStore(":memory:", PROJECTS)
        self.audit = audit_mod.Audit(self.ts.db, clock=self.clock)
        self.pl = Pipeline(self.ts)
        self.switch = Switch(self.audit, sign)
        self.pl.auto_authority = self.switch.read

    def ticket(self, project="commandcenter", sha=None, status="VERIFYING", size=None):
        t, _ = self.ts.create(project, "A change")
        if size:
            # CC-128 review: a "risky" test needs a ticket that is risky, or it only tests the small path.
            self.ts.db.execute("INSERT INTO ticket_flow (ticket_id, size, updated_at) VALUES (?, ?, 1.0)", (t["id"], size))
        if sha:
            self.pl._tx(t["key"], "system:automation", lambda tid, tk, w, at: (
                {"status": status}, {"merge": {"pr": "x#1", "sha": sha, "at": 1.0, "reviewed": True, "reviewedPr": "x#1"}}, []))
        return t["key"]


class SwitchTests(Base):
    def test_default_is_off_with_no_record(self):
        self.assertEqual(self.switch.read(full=True), {"on": False, "auditId": None, "invalid": None, "reason": None})

    def test_on_off_on_writes_signed_rows_and_a_repeat_writes_nothing(self):
        a = self.switch.turn(True)
        self.assertTrue(a["on"])
        self.assertIsNotNone(a["auditId"])
        self.assertEqual(self.switch.turn(True)["auditId"], a["auditId"])
        self.assertFalse(self.switch.turn(False)["on"])
        b = self.switch.turn(True)
        self.assertNotEqual(b["auditId"], a["auditId"])                      # a new enable, not the old one
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM audit_events WHERE method='SWITCH'").fetchone()[0], 3)

    def test_no_signer_cannot_turn_on_and_reads_off(self):
        self.switch.turn(True)
        blind = Switch(self.audit, None)
        self.assertFalse(blind.read()["on"])
        self.assertIsNotNone(blind.read()["invalid"])
        with self.assertRaises(SwitchError) as e:
            blind.turn(True)
        self.assertEqual(e.exception.status, 503)

    def test_a_press_with_no_signer_writes_no_row_for_on_or_off(self):
        self.switch.turn(True)
        blind = Switch(self.audit, None)
        count = lambda: self.ts.db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
        before = count()
        for want in (True, False):
            with self.assertRaises(SwitchError) as e:
                blind.turn(want)
            self.assertEqual(e.exception.status, 503)
        self.assertEqual(count(), before)

    def test_an_audit_failure_leaves_it_off_and_says_500(self):
        class Boom(audit_mod.Audit):
            def record(self, **kw):
                raise sqlite3.OperationalError("disk full")
        sw = Switch(Boom(self.ts.db), sign)
        with self.assertRaises(SwitchError) as e:
            sw.turn(True)
        self.assertEqual(e.exception.status, 500)
        self.assertFalse(sw.read()["on"])

    def _plant(self, summary, actor="jay"):
        # Through ccd's own Audit.record so the audit hash chain stays valid: the strongest same-user insert.
        self.audit.record(actor=actor, verified=True, via="developer", method="SWITCH", path=autodeploy.SWITCH_PATH,
                          status=200, summary=summary)

    def test_planted_row_link_oracle_never_yields_an_on(self):
        # From the security seat's probe. Fixture secret only; in-memory DB; never the live token file.
        genesis, hexre = autodeploy.GENESIS, re.compile(r"[0-9a-f]{64}")
        for plant in ["|1|on|jay|10|" + genesis, "auto-deploy|1|on|jay|10|" + genesis,
                      "auto-deploy on seq=1 at=10 prev=" + genesis + " sig=" + "f" * 64]:
            self._plant(plant)
            self.assertFalse(self.switch.read(full=True)["on"])
            self.assertTrue(self.switch.turn(True)["on"])
            self.assertFalse(self.switch.turn(False)["on"])
        for rid, summ in self.ts.db.execute("SELECT id, summary FROM audit_events WHERE method='SWITCH'").fetchall():
            link_msg = f"auto-deploy-link|{rid}|{summ}"
            for seq, on in itertools.product(range(1, 12), (True, False)):
                self.assertNotEqual(link_msg, Switch.message(seq, on, "jay", 10, genesis))
        stolen = set()
        for (summ,) in self.ts.db.execute("SELECT summary FROM audit_events WHERE method='SWITCH'"):
            stolen.update(hexre.findall(summ or ""))
        stolen.discard(genesis)
        self.assertGreaterEqual(len(stolen), 12)
        newest = self.ts.db.execute("SELECT id, summary FROM audit_events WHERE method='SWITCH' "
                                    "ORDER BY id DESC LIMIT 1").fetchone()
        need_seq = Switch._seq_of(newest[1]) + 1
        self.assertNotIn(self.switch._link(*newest), stolen)
        self.assertNotIn(sign(Switch.message(need_seq, True, "jay", 10, self.switch._link(*newest))), stolen)
        accepted = 0
        for seq in sorted({1, 2, 3, need_seq, need_seq + 1}):
            for prev in sorted(stolen | {genesis}):
                for sig in sorted(stolen):
                    self._plant(f"auto-deploy on seq={seq} at=10 prev={prev} sig={sig}")
                    if self.switch.read(full=True)["on"]:
                        accepted += 1
        self.assertEqual(accepted, 0)

    def test_a_planted_row_with_the_largest_number_does_not_make_any_press_fail(self):
        # seq has at most 9 digits; the next number after 999999999 wraps to 1, and later presses carry on from there.
        self._plant("auto-deploy on seq=999999999 at=10 prev=" + autodeploy.GENESIS + " sig=" + "f" * 64, actor="x")
        for want in (False, True, False, True):
            self.assertEqual(self.switch.turn(want)["on"], want)
            r = self.switch.read(full=True)
            self.assertEqual((r["on"], r["invalid"]), (want, None))

    def test_off_over_a_stray_row_writes_a_signed_off_that_survives_the_stray_rows_removal(self):
        self.switch.turn(True)
        self._plant("stray", actor="x")                                     # a stray row over Jay's signed On
        self.assertFalse(self.switch.read(full=True)["on"])
        n = self.ts.db.execute("SELECT COUNT(*) FROM audit_events WHERE method='SWITCH'").fetchone()[0]
        self.assertFalse(self.switch.turn(False)["on"])
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM audit_events WHERE method='SWITCH'").fetchone()[0], n + 1)
        for (t,) in self.ts.db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_events'").fetchall():
            self.ts.db.execute(f"DROP TRIGGER {t}")
        self.ts.db.execute("DELETE FROM audit_events WHERE summary='stray'")
        self.assertFalse(Switch(self.audit, sign).read(full=True)["on"])    # the old On is not back

    def test_off_after_a_token_change_sticks_when_the_old_token_comes_back(self):
        self.switch.turn(True)
        new = Switch(self.audit, lambda m: sign("rotated" + m))
        self.assertTrue(new.read(full=True)["invalid"])
        self.assertFalse(new.turn(False)["on"])                             # Jay's Off under the new token
        self.assertFalse(Switch(self.audit, sign).read(full=True)["on"])    # the old token: not On again

    def test_off_over_a_broken_chain_says_it_counts_as_off_and_was_not_saved(self):
        self.switch.turn(True)
        self.ts.db.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
        for (t,) in self.ts.db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_events'").fetchall():
            self.ts.db.execute(f"DROP TRIGGER {t}")
        self.ts.db.execute("UPDATE audit_events SET path='/tampered' WHERE method='SWITCH'")
        self.assertEqual(self.switch.read(full=True)["invalid"], "the audit chain is broken")
        before = self.ts.db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
        with self.assertRaises(SwitchError) as e:
            self.switch.turn(False)
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0], before)           # a refused press writes no row
        self.assertEqual(e.exception.status, 409)
        for part in ("counts as off now", "could not be saved", "runbooks/auto-deploy-policy.md"):
            self.assertIn(part, e.exception.message)

    def test_turning_off_over_a_read_error_does_not_report_success(self):
        # CC-128 review: an unreadable record is not "already off"; the caller must hear it.
        sw = Switch(self.audit, sign)
        unreadable = {"on": False, "auditId": None, "invalid": autodeploy.READ_ERROR}
        before = self.ts.db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
        with mock.patch.object(sw, "read", return_value=unreadable):
            with self.assertRaises(SwitchError) as e:
                sw.turn(False)
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0], before)           # a refused press writes no row
        self.assertEqual(e.exception.status, 500)
        for part in ("not confirmed", "Nothing is recorded automatically", "Try again", "do not press Go Live until Off shows"):
            self.assertIn(part, e.exception.message)

    def test_a_change_the_record_does_not_show_is_not_acknowledged(self):
        sw = Switch(self.audit, sign)
        sw.turn(True)
        real = sw.read
        # the write succeeds, but the read afterwards still says On (a transient read problem)
        with mock.patch.object(sw, "read", side_effect=[real(full=True), real(full=True),
                                                         {"on": True, "auditId": 1, "invalid": None}]):
            with self.assertRaises(SwitchError) as e:
                sw.turn(False)
        self.assertEqual(e.exception.status, 500)

    def test_a_forged_row_with_a_wrong_signature_reads_off_until_jay_signs_again(self):
        self.audit.record(actor="jay", verified=True, via="developer", method="SWITCH", path=autodeploy.SWITCH_PATH,
                          status=200, summary="auto-deploy on seq=1 at=10 prev=" + "0" * 64 + " sig=" + "0" * 64)
        r = self.switch.read(full=True)
        self.assertFalse(r["on"])
        self.assertIn("wrong signature", r["invalid"])
        self.assertFalse(self.switch.turn(False)["on"])                     # Jay's Off over a bad record is a signed row
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM audit_events WHERE method='SWITCH'").fetchone()[0], 2)
        # CC-128: Jay's On re-signs with the current developer.token; the forged row is history, never believed
        now = self.switch.turn(True)
        self.assertTrue(now["on"])
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM audit_events WHERE method='SWITCH'").fetchone()[0], 3)
        self.assertTrue(self.switch.read(full=True)["on"])
        self.assertFalse(self.switch.turn(False)["on"])
        self.assertTrue(self.switch.turn(True)["on"])

    def test_after_a_token_rotation_the_old_rows_read_off_and_jay_signs_again(self):
        self.switch.turn(True)
        self.assertTrue(self.switch.read(full=True)["on"])

        def sign2(msg):
            return hmac.new(b"rotated-secret", b"ccd-sign\0" + msg.encode(), hashlib.sha256).hexdigest()
        rotated = Switch(self.audit, sign2)
        r = rotated.read(full=True)
        self.assertFalse(r["on"])
        self.assertIn("wrong signature", r["invalid"])
        self.assertTrue(rotated.turn(True)["on"])                            # a new row, signed with the new token
        self.assertTrue(rotated.read(full=True)["on"])
        self.assertFalse(self.switch.read(full=True)["on"])                  # the old token no longer reads it
        self.assertFalse(rotated.turn(False)["on"])
        self.assertTrue(rotated.turn(True)["on"])

    def _count(self):
        return self.ts.db.execute("SELECT COUNT(*) FROM audit_events WHERE method='SWITCH'").fetchone()[0]

    @staticmethod
    def _rotated():
        return lambda msg: hmac.new(b"rotated-secret", b"ccd-sign\0" + msg.encode(), hashlib.sha256).hexdigest()

    def test_cc139_one_earlier_key_row_reads_off_signature_mismatch_and_on_appends_one_linked_row(self):
        # c1: after a rotation the switch reads off, and signing with the new token turns it on again.
        self.switch.turn(True)
        first = self.ts.db.execute("SELECT id, summary FROM audit_events WHERE method='SWITCH'").fetchone()
        rotated = Switch(self.audit, self._rotated())
        r = rotated.read(full=True)
        self.assertEqual((r["on"], r["auditId"], r["reason"]), (False, None, "signature-mismatch"))
        self.assertIn("wrong signature", r["invalid"])
        self.assertEqual(self._count(), 1)                                   # reading writes nothing
        now = rotated.turn(True)
        self.assertEqual((now["on"], now["reason"], now["invalid"]), (True, None, None))
        self.assertEqual(self._count(), 2)
        row = self.ts.db.execute("SELECT summary FROM audit_events WHERE method='SWITCH' ORDER BY id DESC LIMIT 1").fetchone()[0]
        m = autodeploy.SWITCH_RE.fullmatch(row)
        self.assertEqual((m.group(2), m.group(4)), ("2", rotated._link(*first)))
        self.assertEqual(rotated.read(full=True)["reason"], None)
        self.assertEqual(self.ts.db.execute("SELECT id, summary FROM audit_events WHERE method='SWITCH' ORDER BY id").fetchone(), first)

    def test_cc139_a_history_of_earlier_key_rows_reads_wrong_signature_not_out_of_order_and_on_links_to_the_newest(self):
        # c1/c2: three rows from before a rotation. Before CC-139 the link check came first and this read "out of order".
        for want in (True, False, True):
            self.switch.turn(want)
        old = self.ts.db.execute("SELECT id, summary FROM audit_events WHERE method='SWITCH' ORDER BY id").fetchall()
        rotated = Switch(self.audit, self._rotated())
        r = rotated.read(full=True)
        self.assertEqual((r["on"], r["reason"]), (False, "signature-mismatch"))
        self.assertIn("wrong signature and link", r["invalid"])
        self.assertEqual(self._count(), 3)
        self.assertTrue(rotated.turn(True)["on"])
        self.assertEqual(self._count(), 4)
        newest = self.ts.db.execute("SELECT summary FROM audit_events WHERE method='SWITCH' ORDER BY id DESC LIMIT 1").fetchone()[0]
        m = autodeploy.SWITCH_RE.fullmatch(newest)
        self.assertEqual((m.group(2), m.group(4)), ("4", rotated._link(*old[2])))
        self.assertEqual(self.ts.db.execute("SELECT id, summary FROM audit_events WHERE method='SWITCH' ORDER BY id LIMIT 3").fetchall(), old)

    def test_cc139_off_over_a_mismatch_record_writes_one_signed_off_row_linked_to_the_newest_and_keeps_earlier_rows(self):
        self.switch.turn(True)
        rotated = Switch(self.audit, self._rotated())
        rows = lambda: self.ts.db.execute("SELECT id, summary FROM audit_events WHERE method='SWITCH' ORDER BY id").fetchall()  # noqa: E731
        before = rows()
        self.assertEqual(rotated.read(full=True)["reason"], "signature-mismatch")
        r = rotated.turn(False)
        self.assertEqual((r["on"], r["reason"], r["invalid"]), (False, None, None))
        after = rows()
        self.assertEqual((after[:1], len(after)), (before, 2))
        m = autodeploy.SWITCH_RE.fullmatch(after[1][1])
        self.assertEqual((m.group(1), m.group(2), m.group(4)), ("off", "2", rotated._link(*before[0])))
        self.assertEqual(m.group(5), rotated.signer(Switch.message(2, False, "jay", int(m.group(3)), m.group(4))))
        again = rotated.read(full=True)
        self.assertEqual((again["on"], again["reason"]), (False, None))

    def test_cc139_a_forged_well_formed_row_reads_the_same_as_the_rotation_case_and_is_never_called_safe(self):
        # c2: ccd cannot tell a forged row from one left over from a rotation; both stay off and are not deleted.
        at = int(self.clock())
        self.audit.record(actor="jay", verified=True, via="developer", method="SWITCH", path=autodeploy.SWITCH_PATH, status=200,
                          summary=f"auto-deploy on seq=1 at={at} prev={'0' * 64} sig={'a' * 64}")
        r = self.switch.read(full=True)
        self.assertEqual((r["on"], r["reason"]), (False, "signature-mismatch"))
        self.assertNotIn("safe", r["invalid"])
        self.assertEqual(self._count(), 1)

    def test_cc139_a_replay_with_a_verifying_signature_in_the_wrong_place_stays_out_of_order_with_no_reason(self):
        # The row's own signature verifies with this key but its link does not: a replay, definite, never a mismatch.
        self.switch.turn(True)
        self.switch.turn(False)
        at = int(self.clock())
        self.audit.record(actor="jay", verified=True, via="developer", method="SWITCH", path=autodeploy.SWITCH_PATH, status=200,
                          summary=f"auto-deploy on seq=3 at={at} prev={autodeploy.GENESIS} "
                                  f"sig={sign(Switch.message(3, True, 'jay', at, autodeploy.GENESIS))}")
        r = self.switch.read(full=True)
        self.assertEqual((r["on"], r["reason"]), (False, None))
        self.assertIn("out of order", r["invalid"])

    def test_cc139_every_other_invalid_case_has_no_reason(self):
        self.assertIsNone(Switch(self.audit, None).read()["reason"])
        self._plant("auto-deploy on seq=1 at=10 prev=" + "0" * 64 + " sig=" + "f" * 64, actor="x")   # wrong actor
        self.assertEqual(Switch(self.audit, sign).read(full=True)["reason"], None)
        self.assertEqual(Switch(None, sign).read()["reason"], None)                                 # unreadable
        self.ts.db.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
        for (t,) in self.ts.db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_events'").fetchall():
            self.ts.db.execute(f"DROP TRIGGER {t}")
        self.ts.db.execute("UPDATE audit_events SET path='/edited' WHERE method='SWITCH'")
        r = self.switch.read(full=True)
        self.assertEqual((r["invalid"], r["reason"]), ("the audit chain is broken", None))

    def test_a_row_removed_from_the_middle_fails_closed(self):
        # CC-128 review L2: each row signs the previous row's signature. Taking a row out (here with the audit
        # triggers dropped and the audit chain re-made, the strongest same-user attempt) leaves a gap the switch sees.
        self.switch.turn(True)
        self.switch.turn(False)
        self.switch.turn(True)
        ids = [r[0] for r in self.ts.db.execute("SELECT id FROM audit_events WHERE method='SWITCH' ORDER BY id")]
        for (name,) in self.ts.db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_events'").fetchall():
            self.ts.db.execute(f"DROP TRIGGER {name}")
        self.ts.db.execute("DELETE FROM audit_events WHERE id=?", (ids[1],))
        # the audit chain would also notice; take it out of the picture so this proves the switch's own check
        self.switch.audit = type("NoChain", (), {"db": self.ts.db, "clock": self.audit.clock,
                                                 "verify": staticmethod(lambda full=False: {"ok": True}),
                                                 "record": self.audit.record})()
        r = self.switch.read(full=True)
        self.assertFalse(r["on"])
        self.assertIn("out of order", r["invalid"])

    def test_deleting_the_newest_rows_is_not_detected_in_this_slice(self):
        # Stated plainly in docs/SECURITY.md: a same-user process that removes the newest rows restores the earlier state.
        self.switch.turn(True)
        self.switch.turn(False)
        newest = self.ts.db.execute("SELECT MAX(id) FROM audit_events WHERE method='SWITCH'").fetchone()[0]
        for (name,) in self.ts.db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_events'").fetchall():
            self.ts.db.execute(f"DROP TRIGGER {name}")
        self.ts.db.execute("DELETE FROM audit_events WHERE id=?", (newest,))
        self.switch.audit = type("NoChain", (), {"db": self.ts.db, "clock": self.audit.clock,
                                                 "verify": staticmethod(lambda full=False: {"ok": True}),
                                                 "record": self.audit.record})()
        self.assertTrue(self.switch.read(full=True)["on"])

    def test_a_copy_of_jays_last_on_row_inserted_after_an_off_reads_off_without_the_token(self):
        # CTO delta on c615b11: a same-user process inserts copies of Jay's rows through ccd's own Audit.record, so the
        # audit chain is fine and (the test clock never moves) so is the time. Only the number and the link give it away.
        for state in (True, False, True, False):
            self.switch.turn(state)
        originals = [r[0] for r in self.ts.db.execute("SELECT summary FROM audit_events WHERE method='SWITCH' ORDER BY id")]
        self.assertFalse(self.switch.read(full=True)["on"])

        def insert(summary):
            self.audit.record(actor="jay", verified=True, via="developer", method="SWITCH",
                              path=autodeploy.SWITCH_PATH, status=200, summary=summary)
        # one copy of the last On row, after the Off
        insert(originals[2])
        r = self.switch.read(full=True)
        self.assertFalse(r["on"])
        self.assertIn("out of order", r["invalid"])
        # the whole record replayed in order, ending on an On: each copy has a new audit id, so the link in the next
        # copy does not match and the last one cannot read On
        for text in originals[:3]:
            insert(text)
        r = self.switch.read(full=True)
        self.assertFalse(r["on"])
        self.assertIn("out of order", r["invalid"])

    def test_rows_from_before_prev_existed_read_off_until_jay_presses_on(self):
        old = f"auto-deploy on seq=1 at=10 sig={sign('x')}"
        self.audit.record(actor="jay", verified=True, via="developer", method="SWITCH", path=autodeploy.SWITCH_PATH,
                          status=200, summary=old)
        r = self.switch.read(full=True)
        self.assertFalse(r["on"])
        self.assertIsNotNone(r["invalid"])
        self.assertTrue(self.switch.turn(True)["on"])

    def test_a_replayed_old_on_row_fails(self):
        # L2: the signature covers seq, state, actor, time and the previous row's signature, and the row must have
        # been written when it says. A copy of an old "on" row keeps its old time, so it cannot pass as a new one.
        self.switch.turn(True)
        old = self.ts.db.execute("SELECT summary FROM audit_events WHERE method='SWITCH'").fetchone()[0]
        self.switch.turn(False)
        self.switch.turn(True)
        self.assertTrue(self.switch.read(full=True)["on"])
        for bad in (old.replace("seq=1", "seq=4"), old.replace("at=10", "at=11")):
            self.assertNotEqual(bad, old)
            ts = TaskStore(":memory:", PROJECTS)
            a = audit_mod.Audit(ts.db, clock=self.clock)
            a.record(actor="jay", verified=True, via="developer", method="SWITCH", path=autodeploy.SWITCH_PATH,
                     status=200, summary=bad)
            r = Switch(a, sign).read(full=True)
            self.assertFalse(r["on"])
        # the same old row replayed later, after an "off": the copy must not turn it back on
        clock = Clock(10.0)
        ts = TaskStore(":memory:", PROJECTS)
        a = audit_mod.Audit(ts.db, clock=clock)
        sw = Switch(a, sign)
        sw.turn(True)
        clock.t = 100.0
        sw.turn(False)
        clock.t = 500.0
        a.record(actor="jay", verified=True, via="developer", method="SWITCH", path=autodeploy.SWITCH_PATH,
                 status=200, summary=old)
        r = sw.read(full=True)
        self.assertFalse(r["on"])
        self.assertIn("out of order", r["invalid"])

    def test_a_row_by_someone_else_or_unverified_reads_off(self):
        seq_sig = sign(Switch.message(1, True, "agent:coordinator", 10))
        self.audit.record(actor="agent:coordinator", verified=True, via="token", method="SWITCH", path="/x", status=200,
                          summary=f"auto-deploy on seq=1 at=10 prev={'0' * 64} sig={seq_sig}")
        self.assertFalse(self.switch.read()["on"])
        self.assertIn("not a switch row Jay made", self.switch.read()["invalid"])

    def test_a_broken_chain_including_a_row_that_was_valid_reads_off(self):
        self.switch.turn(True)
        self.assertTrue(self.switch.read(full=True)["on"])
        self.ts.db.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
        for (name,) in self.ts.db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_events'").fetchall():
            self.ts.db.execute(f"DROP TRIGGER {name}")
        self.ts.db.execute("UPDATE audit_events SET path='/edited' WHERE method='SWITCH'")
        r = self.switch.read(full=True)
        self.assertFalse(r["on"])
        self.assertIn("chain", r["invalid"])


class AutoDeployedTests(Base):
    def release(self, enable, shas=(TO,)):
        return {"policy": autodeploy.POLICY_ID, "enableAuditId": enable, "from": FROM, "to": TO, "web": WEB,
                "shas": set(shas), "ci": {"run": 77, "attempt": 2}, "releasedAt": 5, "outsideWindow": False}

    def audit_fn(self):
        return lambda t, kind, text: self.audit.record(actor=autodeploy.ACTOR, verified=True, via="system", method="EVENT",
                                                       path=kind, status=0, project=t["project"], ref=t["key"], summary=text)

    def setUp(self):
        super().setUp()
        self.on = self.switch.turn(True)["auditId"]

    def test_records_pass_names_policy_release_and_enable_row_and_writes_the_system_audit_row(self):
        k = self.ticket(sha=TO)
        t, _, events = self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        d = self.pl.work(k)["deploy"]
        self.assertEqual((d["result"], d["deployedBy"], d["auto"]["policy"], d["auto"]["enableAuditId"]),
                         ("pass", "system:auto-deploy", autodeploy.POLICY_ID, self.on))
        self.assertEqual((d["auto"]["from"], d["auto"]["to"], d["auto"]["web"], d["auto"]["ci"]), (FROM, TO, WEB, {"run": 77, "attempt": 2}))
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM audit_events WHERE actor=? AND ref=?", (autodeploy.ACTOR, k)).fetchone()[0], 1)

    def test_a_live_request_gate_cleared_by_the_automatic_pass_does_not_strand_a_risky_ticket(self):
        k = self.ticket(sha=TO, size="risky")
        self.pl.deploy_request(k, "live", "ship it", "checked", "agent:verifier")
        self.assertEqual(self.pl.work(k)["gate"], "deploy")
        self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        self.assertIsNone(self.pl.work(k)["gate"])
        verify_as(self.pl, k, "pass", "checked it", "agent:verifier")
        self.pl.close(k, "closing note", "agent:coordinator")
        w = self.pl.work(k)
        self.assertEqual((self.ts.get(k)["status"], w["gate"]), ("DONE", None))

    def test_switching_off_between_verify_and_the_pass_leaves_jays_own_gate_which_he_can_clear(self):
        k = self.ticket(sha=TO, size="risky")
        verify_as(self.pl, k, "pass", "checked it", "agent:verifier")
        self.assertEqual(self.pl.work(k)["gate"], "deploy")
        self.switch.turn(False)
        with self.assertRaises(TaskError):
            self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        self.assertEqual(self.pl.work(k)["gate"], "deploy")          # Jay's gate, not an automatic one
        self.pl.confirm(k, "deploy", "jay", "gate")
        self.assertNotEqual(self.pl.work(k)["gate"], "deploy")

    def test_an_open_ui_gate_survives_the_automatic_pass(self):
        k = self.ticket(sha=TO, size="risky")
        self.pl._tx(k, "system:automation", lambda tid, tk, w, at: (
            {}, {"gate": "ui", "gate_reason": "owner check"}, []))
        self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        self.assertEqual(self.pl.work(k)["gate"], "ui")


    def _plan_gated(self):
        # CC-187: risky, merged, VERIFYING, with Jay's plan gate (a CC-179 raise after review) still open.
        k = self.ticket(sha=TO, size="risky")
        self.pl._tx(k, "system:automation", lambda tid, tk, w, at: (
            {}, {"gate": "plan", "gate_reason": "risky: plan approval"}, []))
        return k

    def test_cc187_a_failed_automatic_deploy_keeps_the_plan_gate_and_confirm_failure_restores_it(self):
        k = self._plan_gated()
        self.pl.auto_deployed(k, "fail", self.release(self.on), audit=self.audit_fn())
        w = self.pl.work(k)
        self.assertEqual((self.ts.get(k)["status"], w["gate"]), ("BLOCKED", "failure"))
        self.assertTrue(w["blocked"].get("planGate"))
        self.pl.confirm(k, "failure", "jay")
        self.assertEqual((self.ts.get(k)["status"], self.pl.work(k)["gate"]), ("VERIFYING", "plan"))

    def test_cc187_an_automatic_pass_after_a_verify_pass_keeps_the_plan_gate(self):
        k = self._plan_gated()
        verify_as(self.pl, k, "pass", "checked it", "agent:verifier")
        self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        self.assertEqual((self.ts.get(k)["status"], self.pl.work(k)["gate"]), ("VERIFYING", "plan"))

    def test_the_live_record_is_clean_and_a_manual_pass_after_off_needs_a_fresh_approval(self):
        for env in ("preview", "dev"):
            k = self.ticket(sha=TO if env == "preview" else "7" * 40)
            self.pl._tx(k, "system:automation", lambda tid, tk, w, at, env=env: (
                {}, {"deploy": {"env": env, "requestedAt": 1.0, "approvedAt": 1.0, "approvedBy": "policy"}}, []))
            rel = self.release(self.on, shas=(TO, "7" * 40))
            self.pl.auto_deployed(k, "pass", rel, audit=self.audit_fn())
            d = self.pl.work(k)["deploy"]
            self.assertEqual(d["env"], "live")
            self.assertEqual((d["auto"]["policy"], d["auto"]["enableAuditId"]), (autodeploy.POLICY_ID, self.on))
            self.assertNotIn("jay", json.dumps(d).lower().replace("jay:gate", ""))
            self.assertNotIn("approvedAt", d)
            self.assertNotIn("approvedBy", d)
            self.switch.turn(False)
            with self.assertRaises(TaskError):
                self.pl.deployed(k, "live", "pass", "by hand", "agent:coordinator")
            self.switch.turn(True)
            self.on = self.switch.read()["auditId"]

    def test_no_automatic_record_names_jay_without_a_live_request_he_approved(self):
        k = self.ticket(sha=TO)                                   # no earlier request
        self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        d = self.pl.work(k)["deploy"]
        self.assertNotIn("approvedBy", d)
        self.assertNotIn("approvedBy", d["auto"])
        k2 = self.ticket(sha="4" * 40)                            # earlier live request Jay approved: his, kept as is
        self.pl._tx(k2, "system:automation", lambda tid, tk, w, at: (
            {}, {"deploy": {"env": "live", "requestedAt": 1.0, "approvedAt": 1.0, "approvedBy": "jay:gate"}}, []))
        self.pl.auto_deployed(k2, "pass", self.release(self.on, shas=("4" * 40,)), audit=self.audit_fn())
        self.assertEqual(self.pl.work(k2)["deploy"]["approvedBy"], "jay:gate")
        self.assertNotIn("approvedBy", self.pl.work(k2)["deploy"]["auto"])

    def test_a_failed_ticket_recovers_by_a_new_request_and_closes_citing_the_new_release(self):
        k = self.ticket(sha=TO)
        self.pl.auto_deployed(k, "fail", self.release(self.on), audit=self.audit_fn())
        self.assertEqual(self.pl.work(k)["gate"], "failure")
        # auto_deployed refuses a ticket that already has a result, so recovery is Jay plus the manual path.
        with self.assertRaises(TaskError):
            self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        self.pl._tx(k, "jay", lambda tid, tk, w, at: ({"status": "VERIFYING"}, {"gate": None, "gate_reason": None,
                                                                                 "blocked": None}, []))
        verify_as(self.pl, k, "pass", "checked it", "agent:verifier")
        self.assertNotEqual(self.ts.get(k)["status"], "DONE")                  # the failed release still holds it
        self.pl.deploy_request(k, "live", "retry the release", "checked", "agent:coordinator")
        self.pl.confirm(k, "deploy", "jay", "gate")
        self.pl.deployed(k, "live", "pass", "second release healthy", "agent:coordinator")
        w = self.pl.work(k)
        self.assertEqual((self.ts.get(k)["status"], w["deploy"]["result"]), ("DONE", "pass"))
        self.assertEqual(w["deploy"]["evidence"], "second release healthy")
        self.assertNotIn("auto", w["deploy"])                                  # not the failed release's record

    def test_a_preview_record_cannot_replace_a_failed_live_one_and_close_the_ticket(self):
        # CC-128 review: only a live record closes the deploy; a preview or dev pass over a failed live release must
        # not let the ticket close without a successful live redeploy.
        k = self.ticket(sha=TO)
        self.pl.auto_deployed(k, "fail", self.release(self.on), audit=self.audit_fn())
        self.pl._tx(k, "jay", lambda tid, tk, w, at: ({"status": "VERIFYING"}, {"gate": None, "gate_reason": None,
                                                                                 "blocked": None}, []))
        verify_as(self.pl, k, "pass", "checked it", "agent:verifier")
        for env in ("preview", "dev"):
            with self.assertRaises(TaskError):
                self.pl.deploy_request(k, env, "try elsewhere", "checked", "agent:coordinator")
        w = self.pl.work(k)
        self.assertEqual((w["deploy"]["env"], w["deploy"]["result"]), ("live", "fail"))
        self.assertNotEqual(self.ts.get(k)["status"], "DONE")

    def test_another_project_with_a_failed_live_deploy_can_still_ask_for_a_preview(self):
        # CC-128 (P2): the refusal covers an automatic live failure in CommandCenter only; a GYST ticket whose own live
        # deploy failed keeps its preview request, and so does a CommandCenter one that failed by hand.
        for project, auto in (("gyst", None), ("gyst", {"policy": "p"}), ("commandcenter", None)):
            k = self.ticket(project=project, sha=TO)
            deploy = {"env": "live", "requestedAt": 1.0, "approvedAt": 1.0, "result": "fail", "evidence": "it broke"}
            if auto:
                deploy["auto"] = auto
            self.pl._tx(k, "system:automation", lambda tid, tk, w, at, d=deploy: ({}, {"deploy": d}, []))
            self.pl.deploy_request(k, "preview", "try it on preview", "checked", "agent:coordinator")
            self.assertEqual(self.pl.work(k)["deploy"]["env"], "preview")

    def test_a_manual_record_over_an_automatic_one_drops_the_policy_provenance(self):
        k = self.ticket(sha=TO)
        self.pl._tx(k, "system:automation", lambda tid, tk, w, at: (
            {}, {"deploy": {"env": "live", "requestedAt": 1.0, "approvedAt": 1.0, "approvedBy": "jay:gate"}}, []))
        self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        self.assertEqual(self.pl.work(k)["deploy"]["approvedBy"], "jay:gate")      # Jay's own request is kept
        self.pl.deployed(k, "live", "pass", "by hand", "agent:coordinator")
        self.assertNotIn("auto", self.pl.work(k)["deploy"])

    def test_a_small_ticket_with_an_automatic_failure_does_not_close_on_a_later_verify_pass(self):
        k = self.ticket(sha=TO)
        self.pl.auto_deployed(k, "fail", self.release(self.on), audit=self.audit_fn())
        self.pl._tx(k, "jay", lambda tid, tk, w, at: ({"status": "VERIFYING"}, {"gate": None, "gate_reason": None,
                                                                                 "blocked": None}, []))
        verify_as(self.pl, k, "pass", "checked it", "agent:verifier")
        self.assertNotEqual(self.ts.get(k)["status"], "DONE")
        # and when the verification came before the failure
        k2 = self.ticket(sha="6" * 40)
        verify_as(self.pl, k2, "pass", "checked it", "agent:verifier")
        self.pl.auto_deployed(k2, "fail", self.release(self.on, shas=("6" * 40,)), audit=self.audit_fn())
        self.pl._tx(k2, "jay", lambda tid, tk, w, at: ({"status": "VERIFYING"}, {"gate": None, "gate_reason": None,
                                                                                  "blocked": None}, []))
        self.pl.close(k2, "closing note", "agent:coordinator")      # reaches _after_verify
        self.assertNotEqual(self.ts.get(k2)["status"], "DONE")

    def test_a_risky_ticket_verified_before_the_automatic_pass_loses_the_satisfied_deploy_gate(self):
        k = self.ticket(sha=TO, size="risky")
        verify_as(self.pl, k, "pass", "checked it", "agent:verifier")
        self.assertEqual(self.pl.work(k)["gate"], "deploy")
        self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        self.assertIsNone(self.pl.work(k)["gate"])
        # the other ordering: the pass first, then verify, never opens it
        k2 = self.ticket(sha="5" * 40, size="risky")
        self.pl.auto_deployed(k2, "pass", self.release(self.on, shas=("5" * 40,)), audit=self.audit_fn())
        verify_as(self.pl, k2, "pass", "checked it", "agent:verifier")
        self.assertNotEqual(self.pl.work(k2)["gate"], "deploy")

    def test_the_verifier_then_closes_a_small_ticket_and_the_verification_carries_policy_and_release(self):
        k = self.ticket(sha=TO)
        self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        verify_as(self.pl, k, "pass", "checked it", "agent:verifier")
        self.assertIn(f"policy {autodeploy.POLICY_ID}; release {TO[:12]}", self.pl.work(k)["verification"]["evidence"])

    def test_no_per_ticket_approval_for_a_risky_ticket_while_the_policy_is_on_under_the_same_enable(self):
        k = self.ticket(sha=TO, size="risky")
        self.assertEqual(self.pl._flow(self.ts.get(k)["id"])["size"], "risky")
        # Without the policy a risky ticket stops at Jay's deploy gate.
        k0 = self.ticket(sha="8" * 40, size="risky")
        verify_as(self.pl, k0, "pass", "checked it", "agent:verifier")
        self.assertEqual(self.pl.work(k0)["gate"], "deploy")
        self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        verify_as(self.pl, k, "pass", "checked it", "agent:verifier")
        self.assertNotEqual(self.pl.work(k)["gate"], "deploy")
        # off, then on again: the old record no longer stands in for Jay's gate
        self.switch.turn(False)
        self.assertFalse(self.pl._auto_deploy_ok(self.pl.work(k)))
        self.switch.turn(True)
        self.assertFalse(self.pl._auto_deploy_ok(self.pl.work(k)))

    def test_fail_blocks_an_open_ticket_and_never_passes(self):
        k = self.ticket(sha=TO)
        t, _, _ = self.pl.auto_deployed(k, "fail", self.release(self.on), audit=self.audit_fn())
        self.assertEqual(t["status"], "BLOCKED")
        self.assertEqual(self.pl.work(k)["deploy"]["result"], "fail")

    def test_closed_ticket_keeps_its_status_and_gates_but_gets_the_record(self):
        k = self.ticket(sha=TO)
        self.ts.update(k, {"status": "DONE"}, "system:automation")
        before = self.pl.work(k)
        t, _, _ = self.pl.auto_deployed(k, "fail", self.release(self.on), audit=self.audit_fn())
        self.assertEqual(t["status"], "DONE")
        self.assertEqual((self.pl.work(k)["gate"], self.pl.work(k)["blocked"]), (before["gate"], before["blocked"]))
        self.assertEqual(self.pl.work(k)["deploy"]["result"], "fail")

    def test_refuses_gyst_out_of_range_no_sha_existing_result_and_replay(self):
        g = self.ticket("gyst", sha=TO)
        out = self.ticket(sha="e" * 40)
        none = self.ticket()
        for k in (g, out, none):
            with self.assertRaises(TaskError) as e:
                self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
            self.assertEqual(e.exception.status, 409)
        k = self.ticket(sha=TO)
        self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())
        with self.assertRaises(TaskError):
            self.pl.auto_deployed(k, "fail", self.release(self.on), audit=self.audit_fn())    # never overwritten
        self.assertEqual(self.pl.work(k)["deploy"]["result"], "pass")
        n = self.ts.db.execute("SELECT COUNT(*) FROM ticket_evidence WHERE kind='deploy'").fetchone()[0]
        with self.assertRaises(TaskError):
            self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())    # replay is a no-op
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM ticket_evidence WHERE kind='deploy'").fetchone()[0], n)

    def test_off_or_a_new_enable_refuses_every_later_write(self):
        k1, k2 = self.ticket(sha=TO), self.ticket(sha=TO)
        self.pl.auto_deployed(k1, "pass", self.release(self.on), audit=self.audit_fn())
        self.switch.turn(False)
        with self.assertRaises(TaskError):
            self.pl.auto_deployed(k2, "pass", self.release(self.on), audit=self.audit_fn())
        self.switch.turn(True)                                              # on again: never backfills the old enable
        with self.assertRaises(TaskError):
            self.pl.auto_deployed(k2, "pass", self.release(self.on), audit=self.audit_fn())
        self.assertIsNone(self.pl.work(k2)["deploy"])

    def test_a_system_audit_row_that_cannot_be_written_rolls_the_ticket_back(self):
        k = self.ticket(sha=TO)

        def boom(t, kind, text):
            raise sqlite3.OperationalError("disk full")
        with self.assertRaises(sqlite3.OperationalError):
            self.pl.auto_deployed(k, "pass", self.release(self.on), audit=boom)
        self.assertIsNone(self.pl.work(k)["deploy"])
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM ticket_evidence WHERE kind='deploy'").fetchone()[0], 0)

    def test_without_an_authority_nothing_is_written_or_honoured(self):
        k = self.ticket(sha=TO)
        self.pl.auto_authority = None
        with self.assertRaises(TaskError):
            self.pl.auto_deployed(k, "pass", self.release(self.on), audit=self.audit_fn())


class GoLiveTextTests(unittest.TestCase):
    """CC-128 review (P2): the Go Live message tells the coordinator not to record while ccd will."""

    def text(self, project, on):
        from ccd import daemon
        stub = mock.Mock()
        stub._auto_deploy_on.return_value = on
        return daemon.Daemon._go_live_text(stub, project, ["CC-1"])

    def test_on_for_commandcenter_says_wait_for_ccd_and_keeps_the_manual_fallback(self):
        t = self.text("commandcenter", True)
        self.assertIn("do NOT record tickets yourself", t)
        self.assertIn("record it by hand", t)

    def test_off_or_another_project_is_the_unchanged_template(self):
        from ccd import daemon
        want = daemon.GO_LIVE_TEMPLATE.format(project="commandcenter", approved="CC-1")
        self.assertEqual(self.text("commandcenter", False), want)
        self.assertNotIn("AUTOMATIC RECORDS", self.text("gyst", True))


class GoLiveLaunchIdTextTests(unittest.TestCase):
    LID = "0123456789abcdef" * 2

    def text(self, project, launch):
        from ccd import daemon
        stub = mock.Mock()
        stub._auto_deploy_on.return_value = False
        return daemon.Daemon._go_live_text(stub, project, ["CC-1"], launch)

    def test_the_id_is_in_the_go_live_command_and_jay_still_confirms_the_deploy_in_the_pane(self):
        t = self.text("commandcenter", self.LID)
        self.assertIn(f"scripts/go-live.sh --launch-id {self.LID}", t)
        self.assertIn("Jay will confirm the deploy himself in this pane", t)      # the template sentence, unchanged
        self.assertIn("not a permission to deploy: Jay still confirms the deploy in this pane", t)

    def test_the_text_says_the_id_is_for_the_real_run_only_never_a_dry_run(self):
        # CC-128 review: a --dry-run must not spend or carry the ID.
        t = self.text("commandcenter", self.LID)
        self.assertIn("on the real run only, never with --dry-run", t)
        self.assertIn("Jay still confirms the deploy in this pane", t)

    def test_no_id_or_another_project_leaves_the_text_as_it_was(self):
        from ccd import daemon
        want = daemon.GO_LIVE_TEMPLATE.format(project="commandcenter", approved="CC-1")
        self.assertEqual(self.text("commandcenter", None), want)
        self.assertNotIn("LAUNCH ID", self.text("gyst", self.LID))

    def test_the_press_issues_an_id_only_for_commandcenter_and_a_failure_to_make_one_refuses_it(self):
        from ccd import daemon
        stub = mock.Mock()
        stub._autodeploy.return_value.issue_launch_id.return_value = self.LID
        self.assertEqual(daemon.Daemon._issue_launch_id(stub, "commandcenter"), self.LID)
        self.assertIsNone(daemon.Daemon._issue_launch_id(stub, "gyst"))
        stub._autodeploy.return_value = None                 # no auto-deploy object: the press goes out as before
        self.assertIsNone(daemon.Daemon._issue_launch_id(stub, "commandcenter"))
        stub._autodeploy.side_effect = RuntimeError("no store")
        with self.assertRaises(daemon.ActionError) as cm:    # CC-128: a failure to make the ID refuses the press
            daemon.Daemon._issue_launch_id(stub, "commandcenter")
        self.assertEqual(cm.exception.status, 503)


class GoLivePressStoresIdTests(unittest.IsolatedAsyncioTestCase):
    """CC-128 review (P1): the ID is stored only once the coordinator has the press, so a failed press changes nothing."""

    def stub(self, send):
        from ccd import daemon
        s = mock.Mock()
        s.cfg = {"projects": [{"key": "commandcenter"}]}
        s._go_live_blocked.return_value = None
        s.go_live_review.return_value = {"approves": []}
        s._auto_deploy_on.return_value = False
        s._to_coordinator = send
        s.night = None
        s.ad = mock.Mock()
        s.ad.issue_launch_id.side_effect = ["a" * 32, "b" * 32]
        s._autodeploy.return_value = s.ad
        s._issue_launch_id = lambda project: daemon.Daemon._issue_launch_id(s, project)
        s._keep_launch_id = lambda project, lid: daemon.Daemon._keep_launch_id(s, project, lid)
        s._restore_launch_id = lambda *a: daemon.Daemon._restore_launch_id(s, *a)
        s._go_live_text = lambda *a, **k: daemon.Daemon._go_live_text(s, *a, **k)
        s._go_live_locks = {}
        s.going_live = 0
        s.store.get.return_value = ([], 0)
        s._go_live_locked = lambda *a: daemon.Daemon._go_live_locked(s, *a)
        return s

    async def test_a_failed_second_press_stores_nothing_and_the_first_ids_stays(self):
        from ccd import daemon
        sends = [mock.DEFAULT, daemon.ActionError(409, "the coordinator is busy")]

        async def send(*a):
            r = sends.pop(0)
            if isinstance(r, Exception):
                raise r
            return "lead"
        s = self.stub(send)
        await daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[])
        with self.assertRaises(daemon.ActionError):
            await daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[])
        # CC-128 round 3: B's ID is stored before the message and the older press's record is put back on failure.
        self.assertEqual([c.args for c in s.ad.store_launch_id.call_args_list], [("a" * 32,), ("b" * 32,)])
        s.ad.abandon_launch_id.assert_called_once_with("b" * 32, s.ad.store_launch_id.return_value)

    # -- the same press, no ID stored before the message
    async def test_the_id_is_in_the_text_and_given_back_when_the_message_fails(self):
        from ccd import daemon
        seen = []

        async def send(project, kind, text, data):
            seen.append(text)
            raise daemon.ActionError(502, "unreachable")
        s = self.stub(send)
        with self.assertRaises(daemon.ActionError):
            await daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[])
        self.assertIn("a" * 32, seen[0])
        s.ad.abandon_launch_id.assert_called_once_with("a" * 32, s.ad.store_launch_id.return_value)


class PulledStrictTests(unittest.TestCase):
    """CC-128 (Codex p3): a pulls record that is not what the writer makes is unreadable, never "none pulled"."""

    def read(self, row):
        from ccd import releasemail
        store = mock.Mock()
        store.get.return_value = (row, 1)
        return releasemail.pulled(store, "commandcenter")

    def test_malformed_records_raise(self):
        for pulls in ("CC-1", ["CC-1"], [None], None, {"not a key": {}}, {"CC-1": {}, 5: {}}, 5):
            with self.assertRaises(ValueError, msg=repr(pulls)):
                self.read([{"pulls": pulls}])
        for ledger in ({}, False, 0, "", None, "text", [["x"]], [None], {"pulls": {}}):
            with self.assertRaises(ValueError, msg=repr(ledger)):
                self.read(ledger)

    def test_a_real_record_a_missing_field_an_empty_ledger_and_no_key_at_all_are_none_pulled_or_the_keys(self):
        from ccd import releasemail
        self.assertEqual(self.read([{"pulls": {"CC-1": {"at": 1, "by": "jay:slack"}, "cc-22": {}}}]), {"CC-1", "cc-22"})
        self.assertEqual(self.read([{"sentAt": 1}]), set())          # a digest without pulls
        self.assertEqual(self.read([{"pulls": {}}]), set())
        self.assertEqual(self.read([]), set())
        with tempfile.TemporaryDirectory() as d:                      # a store that never had a digest for the app
            self.assertEqual(releasemail.pulled(Store(os.path.join(d, "x.db")), "commandcenter"), set())


class FakeChat:
    def __init__(self):
        self.sent = []

    def add(self, conv, side, author, text, **kw):
        self.sent.append((conv, text))
        return {"id": len(self.sent)}


class Flow(Base):
    """AutoDeploy end to end with fake git, journal, launch context, live link and CI."""

    def setUp(self):
        super().setUp()
        d = self.tmp.name
        self.journal, self.context = os.path.join(d, "releases.jsonl"), os.path.join(d, "launch-context.json")
        self.web_dir = os.path.join(d, "web")
        # The layout scripts/deploy-web.sh makes: web/releases/<name>, and web/current -> releases/<name>.
        os.makedirs(os.path.join(self.web_dir, "releases", WEB))
        self.link = os.path.join(self.web_dir, "current")
        os.symlink("releases/" + WEB, self.link)
        self.store = Store(os.path.join(d, "ccd.db"))
        self.chat, self.events = FakeChat(), []
        self.origin, self.range, self.ancestor = TO, list(SHAS), True
        self.ci_result = (True, "green", 55, 1)
        self.mono_t = 0.0
        self.results = []
        self.clock.t = PRESS_AT
        self.audit.record(actor="jay", verified=True, via="developer", method="POST", path=autodeploy.PRESS_PATH,
                          status=200, project="commandcenter")
        self.clock.t = START_AT
        self.on_id = self.switch.turn(True)["auditId"]
        self.ad = AutoDeploy(switch=self.switch, store=self.store, pipeline=self.pl, audit=self.audit, chat=self.chat,
                             releases=None, event=lambda k, t, s: self.events.append((k, s)),
                             on_result=lambda t, c, e: self.results.append(t["key"]), git=self.git,
                             journal_path=self.journal, context_path=self.context, web_link=self.link,
                             ci=lambda sha: self.ci_result, clock=self.clock, mono=lambda: self.mono_t)
        self.keys = [self.ticket(sha=s) for s in SHAS[:2]] + [self.ticket(sha="9" * 40)]
        self.clock.t = PRESS_AT                      # the press hands out its launch ID when it is accepted
        self.launch_id = self.ad.issue_launch_id()
        self.ad.store_launch_id(self.launch_id)      # the daemon stores it only after the coordinator has the text
        self.clock.t = START_AT

    def git(self, args):
        if args[0] == "merge-base":
            if not self.ancestor:
                raise RuntimeError("no")
            return ""
        if args[0] == "rev-list":
            if args[1].endswith(".." + "e" * 40):      # an old local origin/main: it holds none of the release
                return ""
            return "\n".join(self.range)
        return self.origin

    def line(self, result="healthy", to=TO, from_=FROM, web=WEB, extra=""):
        return json.dumps({"at": "2026-12-10T12:00:00Z", "from": from_, "to": to, "web": web, "result": result}) + "\n" + extra

    def append(self, text):
        with open(self.journal, "ab") as f:
            f.write(text.encode())

    def context_file(self, branch="main", launch="default", now=START_AT - 5, **kw):
        # launch: the press's ID by default, None for a go-live run without one, or any other value to try.
        launch = self.launch_id if launch == "default" else launch
        ctx = launch_context.build(branch, kw.get("to", TO), kw.get("from_", FROM), kw.get("web", WEB), now=now,
                                   launch=launch)
        launch_context.write(self.context, ctx)

    def start(self, journal_before=None, prev=(FROM, PREV_AT)):
        if journal_before is not None:
            self.append(journal_before)
        return self.ad.begin(TO, prev, START_AT)

    def decide(self):
        self.mono_t = 10_000.0
        p = self.ad.prepare()
        if p.get("done"):
            return p
        return self.ad.write_records(p, self.ad.check_external(p))

    def deploys(self):
        return {k: (self.pl.work(k)["deploy"] or {}).get("result") for k in self.keys}

    def notes(self):
        return " | ".join(t for _c, t in self.chat.sent)

    # -- the happy path and who is eligible
    def test_a_healthy_main_release_records_pass_on_exactly_the_carried_commandcenter_tickets(self):
        self.context_file()
        self.start()
        self.append(self.line())
        r = self.decide()
        self.assertEqual(r["recorded"], self.keys[:2])
        self.assertEqual(self.deploys(), {self.keys[0]: "pass", self.keys[1]: "pass", self.keys[2]: None})
        self.assertEqual(self.results, self.keys[:2])
        self.assertEqual(len(self.chat.sent), 1)                           # one release-scoped note
        self.assertEqual(self.store.get(autodeploy.RUN_KEY)[0]["state"], "finished")
        n = self.ts.db.execute("SELECT COUNT(*) FROM ticket_evidence WHERE kind='deploy'").fetchone()[0]
        self.assertEqual(self.ad.prepare(), {"done": True})                # replay is a no-op
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM ticket_evidence WHERE kind='deploy'").fetchone()[0], n)

    def test_a_context_changed_after_startup_does_not_change_what_the_decision_uses(self):
        # Codex review P3: the context is read once at startup; a later Go Live replacing or removing the file
        # cannot turn a matching release into a refusal, nor a foreign one into a pass.
        self.context_file()
        self.start()
        self.append(self.line())
        self.context_file(branch="feature")                    # a later non-main Go Live at the same sha
        r = self.decide()
        self.assertEqual(r["recorded"], self.keys[:2])
        # and the other way: no context at startup, a matching one written afterwards
        os.unlink(self.context)
        self.ad.done = False
        self.start()
        self.context_file()
        self.append(self.line())
        self.assertEqual(self.ad.prepare(), {"done": True})
        self.assertIn("no matching launch context", self.notes())

    def test_a_fifo_at_the_context_path_does_not_stall_startup(self):
        os.mkfifo(self.context)
        self.start()                                            # would hang forever on a blocking open
        self.append(self.line())
        self.assertEqual(self.ad.prepare(), {"done": True})
        self.assertIn("no matching launch context", self.notes())

    def test_a_fifo_at_the_journal_path_does_not_block_the_loop(self):
        import signal
        os.mkfifo(self.journal)
        self.context_file()
        self.start()
        hit = []
        old = signal.signal(signal.SIGALRM, lambda *a: (hit.append(1), (_ for _ in ()).throw(KeyboardInterrupt())))
        signal.alarm(3)
        try:
            r = self.ad.prepare()
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
        self.assertEqual(hit, [], "the journal read blocked on a FIFO")
        self.assertEqual(r, {"done": True})
        self.assertEqual(self.deploys()[self.keys[0]], None)

    def test_an_unterminated_fragment_before_startup_makes_the_next_healthy_append_unusable(self):
        self.context_file()
        self.start(journal_before='{"result": "healt')
        self.append(self.line())
        self.assertEqual(self.ad.prepare(), {"done": True})
        self.assertEqual(set(self.deploys().values()), {None})
        self.assertIn("release journal", self.notes())

    def test_an_error_on_the_second_ticket_reports_what_was_recorded_and_where_it_stopped(self):
        self.context_file()
        self.start()
        self.append(self.line())
        real, calls = self.pl.auto_deployed, []

        def flaky(key, *a, **kw):
            calls.append(key)
            if len(calls) == 2:
                raise sqlite3.OperationalError("disk I/O error")
            return real(key, *a, **kw)
        with mock.patch.object(self.pl, "auto_deployed", side_effect=flaky):
            r = self.decide()
        self.assertEqual(r["recorded"], self.keys[:1])
        self.assertIn(f"stopped on an error at {self.keys[1]}", self.notes())
        self.assertIn(self.keys[0], self.notes())

    def test_a_malformed_line_appended_during_the_checks_stops_the_final_recheck(self):
        for result in ("healthy", "failed"):
            with self.subTest(result):
                self.setUp()
                self.context_file()
                self.start()
                self.append(self.line(result))
                p = self.ad.prepare()
                facts = self.ad.check_external(p)
                self.append("{not json}\n")
                self.ad.write_records(p, facts)
                self.assertEqual(set(self.deploys().values()), {None})

    def test_an_announce_error_after_a_commit_still_counts_the_ticket_and_finishes_the_run(self):
        self.context_file()
        self.start()
        self.append(self.line())
        def boom(*a):
            raise sqlite3.OperationalError("ccd.db I/O error")
        self.ad.on_result = boom
        r = self.decide()
        self.assertEqual(r["recorded"], self.keys[:2])
        self.assertEqual(self.deploys()[self.keys[1]], "pass")
        self.assertEqual(self.store.get(autodeploy.RUN_KEY)[0]["state"], "finished")
        self.assertIn("recorded on 2", self.notes())

    def test_a_second_identical_healthy_line_during_the_checks_refuses_both_tickets(self):
        self.context_file()
        self.start()
        self.append(self.line())
        p = self.ad.prepare()
        facts = self.ad.check_external(p)
        self.append(self.line())
        self.ad.write_records(p, facts)
        self.assertEqual(set(self.deploys().values()), {None})

    def test_the_final_recheck_rereads_the_journal_so_a_late_failure_refuses_a_pass(self):
        self.context_file()
        self.start()
        self.append(self.line())
        p = self.ad.prepare()
        facts = self.ad.check_external(p)
        self.append(self.line("failed"))
        self.ad.write_records(p, facts)
        self.assertEqual(set(self.deploys().values()), {None})
        self.assertIn("journal changed", self.notes())

    def test_a_failure_is_still_recorded_when_main_moves_during_the_checks(self):
        self.context_file()
        self.start()
        self.append(self.line("failed"))
        p = self.ad.prepare()
        facts = self.ad.check_external(p)
        self.origin = "f" * 40               # moved after the thread's reads, before the final recheck
        self.ad.write_records(p, facts)
        self.assertEqual(set(self.deploys().values()) - {None}, {"fail"})
        self.assertIn("Main moved", self.notes())          # moved is read again at the final read and said

    def test_a_written_failure_records_fail_and_alerts_even_when_main_moved(self):
        self.context_file()
        self.start()
        self.append(self.line("failed"))
        self.origin = "f" * 40
        self.decide()
        self.assertEqual(set(self.deploys().values()) - {None}, {"fail"})
        self.assertIn("Main moved", self.notes())

    def test_healthy_then_failed_is_fail_never_pass(self):
        self.context_file()
        self.start()
        self.append(self.line() + self.line("failed"))
        self.decide()
        self.assertEqual(set(self.deploys().values()) - {None}, {"fail"})

    # -- what never records
    def assertNothing(self, why=None):
        self.assertEqual(set(self.deploys().values()), {None})
        self.assertTrue(self.chat.sent)
        if why:
            self.assertIn(why, self.notes())

    def test_two_healthy_lines_conflicting_identities_and_invalid_input_never_pass(self):
        for text, why in ((self.line() + self.line(), "not one clean healthy line"),
                          (self.line() + self.line(to="c" * 40), "more than one release"),
                          (self.line() + "{not json\n", "not one clean healthy line")):
            self.setUp()
            self.context_file()
            self.start()
            self.append(text)
            self.decide()
            self.assertNothing(why)

    def test_a_partial_line_no_line_and_a_line_from_before_startup_give_no_pass(self):
        for before, after, why in ((None, self.line()[:-1], "no release check verdict"), (None, "", "no release check verdict"),
                                   (self.line(), "", "no release check verdict")):
            self.setUp()
            self.context_file()
            self.start(journal_before=before)
            self.append(after)
            self.decide()
            self.assertNothing(why)

    def test_a_truncated_or_replaced_journal_gives_no_pass(self):
        self.context_file()
        self.start(journal_before=self.line())
        with open(self.journal, "wb") as f:
            f.write(b"")
        self.decide()
        self.assertNothing("replaced or truncated")
        self.setUp()
        self.context_file()
        self.start(journal_before=self.line())
        os.replace(self.journal, self.journal + ".1")
        self.append(self.line() * 2)
        self.decide()
        self.assertNothing("replaced or truncated")

    def test_branch_release_legacy_and_missing_context_and_stale_context_are_ineligible(self):
        for make, why in ((lambda: self.context_file("feature/x"), "no matching launch context"),
                          (lambda: None, "no matching launch context"),
                          (lambda: self.context_file(to="c" * 40), "no matching launch context")):
            self.setUp()
            make()
            self.start()
            self.append(self.line())
            self.decide()
            self.assertNothing(why)

    def test_a_branch_ref_at_mains_sha_with_a_branch_context_is_still_ineligible(self):
        self.context_file("feature/x")                                       # same `to` as main: only the context differs
        self.start()
        self.append(self.line())
        self.decide()
        self.assertNothing("no matching launch context")

    def test_no_audited_go_live_press_no_previous_start_or_a_press_before_the_previous_start(self):
        self.context_file()
        self.start(prev=(FROM, PRESS_AT + 1))                                # the press is older than the previous start
        self.append(self.line())
        self.decide()
        self.assertNothing("press is not on record")
        self.setUp()
        self.context_file()
        self.start(prev=(None, None))                                        # first start after rollout: stays manual
        self.append(self.line())
        self.decide()
        self.assertNothing()

    def test_a_press_made_long_before_the_launch_or_after_it_does_not_authorize_it(self):
        # CC-128 review (P1): an abandoned press stays inside (previous start, this start); it must be near the launch.
        self.start_at_late = PRESS_AT + 4000
        ctx = launch_context.build("main", TO, FROM, WEB, now=self.start_at_late - 5, launch=self.launch_id)
        launch_context.write(self.context, ctx)
        self.ad.begin(TO, (FROM, PREV_AT), self.start_at_late)             # the press is over an hour before the launch
        self.append(self.line())
        self.decide()
        self.assertNothing("press is not on record")
        self.setUp()
        launch_context.write(self.context, launch_context.build("main", TO, FROM, WEB, now=PRESS_AT - 100,
                                                                launch=self.launch_id))
        self.ad.begin(TO, (FROM, PREV_AT), START_AT)                       # the press came after the launch began
        self.append(self.line())
        self.decide()
        self.assertNothing("press is not on record")

    def test_the_live_link_must_resolve_to_the_verdicts_release_directory_not_just_its_name(self):
        # CC-128 review (P2): an absolute link elsewhere, or a dangling one, with the right file name is not it.
        elsewhere = os.path.join(self.tmp.name, "other", WEB)
        os.makedirs(elsewhere)
        for target in (elsewhere, "gone/" + WEB):
            self.setUp()
            os.unlink(self.link)
            os.symlink(target, self.link)
            self.context_file()
            self.start()
            self.append(self.line())
            self.decide()
            self.assertNothing("live UI release")

    def test_the_layout_deploy_web_makes_is_accepted_and_the_old_one_beside_the_link_is_not(self):
        # CC-128 (P1): deploy-web.sh points web/current at releases/<name>; a check that wants web/<name> refused every
        # real release. The old layout (the release directly beside the link) is not a release directory.
        self.assertTrue(self.ad._web_is(WEB))
        shutil.rmtree(os.path.join(self.web_dir, "releases"))
        os.makedirs(os.path.join(self.web_dir, WEB))
        os.unlink(self.link)
        os.symlink(WEB, self.link)
        self.assertFalse(self.ad._web_is(WEB))

    def test_a_link_into_releases_must_end_at_the_verdicts_own_directory_inside_releases(self):
        other = "20261201-aaaaaaaaaaaa"
        os.makedirs(os.path.join(self.web_dir, "releases", other))
        os.unlink(self.link)
        os.symlink("releases/" + other, self.link)
        self.assertFalse(self.ad._web_is(WEB))                              # live is another release
        # a release name that is itself a link out of releases resolves outside it
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside)
        shutil.rmtree(os.path.join(self.web_dir, "releases", WEB))
        os.symlink(outside, os.path.join(self.web_dir, "releases", WEB))
        os.unlink(self.link)
        os.symlink("releases/" + WEB, self.link)
        self.assertFalse(self.ad._web_is(WEB))

    def test_a_release_folder_that_is_itself_a_link_to_the_live_release_is_refused(self):
        # CC-128 review (P2): releases/A -> releases/B with web/current -> releases/B: "A" resolves to B, which is live,
        # but A is not the live release. The release folder must be a real directory.
        other = "20261201-aaaaaaaaaaaa"
        os.makedirs(os.path.join(self.web_dir, "releases", other))
        os.symlink(WEB, os.path.join(self.web_dir, "releases", other + "x"))
        self.assertTrue(self.ad._web_is(WEB))
        self.assertFalse(self.ad._web_is(other + "x"))

    # -- CC-128 review (P1): an exact one-time launch ID ties a release to one Go Live press
    def press_again(self, at):
        """A later accepted press: its audit row and a new ID (which replaces the older press's)."""
        self.clock.t = at
        self.audit.record(actor="jay", verified=True, via="developer", method="POST", path=autodeploy.PRESS_PATH,
                          status=200, project="commandcenter")
        lid = self.ad.issue_launch_id()
        self.ad.store_launch_id(lid)
        self.clock.t = START_AT
        return lid

    def run_release(self, **ctx):
        self.context_file(**ctx)
        self.start()
        self.append(self.line())
        return self.decide()

    def test_a_launch_with_the_presss_exact_id_is_recorded_and_the_id_is_random_hex(self):
        self.assertRegex(self.launch_id, r"^[0-9a-f]{32}$")
        self.assertEqual(self.run_release()["recorded"], self.keys[:2])

    def test_a_launch_without_an_id_records_nothing(self):
        self.run_release(launch=None)
        self.assertNothing("press is not on record")

    def test_a_launch_with_the_wrong_id_records_nothing_and_does_not_spend_the_right_one(self):
        self.run_release(launch="0" * 32)
        self.assertNothing("press is not on record")
        self.assertFalse(self.store.get(autodeploy.LAUNCH_KEY)[0]["used"])

    def test_an_id_older_than_an_hour_records_nothing_even_with_a_fresh_audited_press(self):
        # the audit row alone would pass here: a second press near the launch, but the ID is the first press's
        self.audit.record(actor="jay", verified=True, via="developer", method="POST", path=autodeploy.PRESS_PATH,
                          status=200, project="commandcenter")      # at START_AT: just before the launch
        late = START_AT + autodeploy.PRESS_WINDOW_S + 100
        self.clock.t = late - 10
        self.audit.record(actor="jay", verified=True, via="developer", method="POST", path=autodeploy.PRESS_PATH,
                          status=200, project="commandcenter")
        self.context_file(now=late - 5)
        self.ad.begin(TO, (FROM, PREV_AT), late)
        self.append(self.line())
        self.decide()
        self.assertNothing("press is not on record")

    def test_an_id_that_was_already_used_records_nothing_for_a_second_launch(self):
        self.context_file()
        self.start()
        self.ad.begin(TO, (FROM, PREV_AT), START_AT)                  # the same ID again: spent by the first start
        self.append(self.line())
        self.decide()
        self.assertNothing("press is not on record")

    def test_a_second_launch_within_the_hour_with_the_first_presss_id_is_not_authorized(self):
        # 12:00 press, 12:10 launch (recorded), 12:30 another launch carrying the same press's ID
        self.assertEqual(self.run_release()["recorded"], self.keys[:2])
        later = START_AT + 1200
        # an unrelated, audited press just before this launch: the audit row alone would pass, only the ID can refuse
        self.clock.t = START_AT + 100
        self.audit.record(actor="jay", verified=True, via="developer", method="POST", path=autodeploy.PRESS_PATH,
                          status=200, project="commandcenter")
        self.clock.t = later
        k2 = self.ticket(sha="e" * 40)
        self.journal_reset()
        self.context_file(to="f" * 40, from_=TO, web=WEB, now=later - 5)
        self.ad.begin("f" * 40, (TO, START_AT), later)
        self.append(self.line(to="f" * 40, from_=TO))
        self.ad.commit = "f" * 40
        self.range = ["e" * 40]
        self.origin = "f" * 40
        self.decide()
        self.assertIsNone((self.pl.work(k2)["deploy"] or {}).get("result"))
        self.assertIn("press is not on record", self.notes())

    def test_an_id_that_was_only_issued_and_never_stored_is_not_a_press(self):
        # CC-128 review (P1): issuing is not storing; a press whose message failed leaves the stored ID alone.
        stored = self.store.get(autodeploy.LAUNCH_KEY)[0]
        failed = self.ad.issue_launch_id()
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], stored)
        self.run_release(launch=failed)
        self.assertNothing("press is not on record")

    def test_the_audit_row_that_counts_is_the_one_of_the_press_whose_id_was_stored(self):
        # CC-128 review (P1): the audited press of the setUp is at PRESS_AT; an ID stored long after it belongs to a
        # press with no audit row of its own: the earlier audited press is not that press.
        self.store.put(autodeploy.LAUNCH_KEY, {"id": self.launch_id, "at": int(PRESS_AT) + 400, "used": False})
        self.run_release()
        self.assertNothing("press is not on record")

    def test_a_newer_press_replaces_the_older_ones_id(self):
        newer = self.press_again(PRESS_AT + 100)
        self.assertNotEqual(newer, self.launch_id)
        self.run_release(launch=self.launch_id)                         # the older press's ID no longer matches
        self.assertNothing("press is not on record")
        self.setUp()
        newer = self.press_again(PRESS_AT + 100)
        self.assertEqual(self.run_release(launch=newer)["recorded"], self.keys[:2])

    # -- CC-128 round 2: exactly one successful press near the stored one; a newer press whose ID never got stored cancels it
    def press_row(self, at, status=200):
        """An audit row of a press, with no ID stored for it (its store failed, or it was refused)."""
        self.clock.t = at
        self.audit.record(actor="jay", verified=True, via="developer", method="POST", path=autodeploy.PRESS_PATH,
                          status=status, project="commandcenter")
        self.clock.t = START_AT

    def test_a_second_successful_press_two_minutes_later_cancels_the_first_ones_id(self):
        self.press_row(PRESS_AT + 120)                                  # B went through but its ID was not stored
        self.run_release()
        self.assertNothing("press is not on record")

    def test_a_later_press_whose_store_failed_cancels_the_first_ones_launch_even_after_31_minutes(self):
        self.press_row(PRESS_AT + 1860)                                 # outside the 300 s tie, inside the launch window
        late = PRESS_AT + 1900
        self.context_file(now=late - 5)
        self.ad.begin(TO, (FROM, PREV_AT), late)
        self.append(self.line())
        self.decide()
        self.assertNothing("press is not on record")

    def test_a_refused_press_in_between_changes_nothing(self):
        self.press_row(PRESS_AT + 120, status=409)                      # refused: not a press, not counted
        self.assertEqual(self.run_release()["recorded"], self.keys[:2])

    def test_a_restart_without_a_launch_context_then_a_launch_with_the_unused_id_is_refused_by_the_press_check(self):
        # CC-128 round 3 (P2): a restart that carries no launch context spends no ID, so A's ID is still unused at the
        # launch and the ID check passes. What refuses it is _press: A's press is older than the previous start.
        self.ad.begin(FROM, (FROM, PREV_AT), PRESS_AT + 130)            # the plain restart, no context file
        self.assertIs(self.store.get(autodeploy.LAUNCH_KEY)[0]["used"], False)
        self.context_file()
        self.ad.begin(TO, (FROM, PRESS_AT + 130), START_AT)             # then the launch
        self.assertTrue(self.ad.id_ok)                                  # the ID matched: not the ID check
        self.assertFalse(self.ad._press(START_AT - 5))                  # the press check says no
        self.append(self.line())
        self.decide()
        self.assertNothing("press is not on record")

    # -- CC-128 round 3 (P1): the ID is stored before the delivery; a failed store sends nothing, a failed delivery
    # gives the older press back
    def real_daemon(self, send, lid="b" * 32, on=True, real_review=False):
        from ccd import daemon
        s = mock.Mock()
        s._go_live_locks = {}
        s.going_live = 0                            # CC-088: presses being sent (no Slack pull meanwhile)
        s.store.get.return_value = ([], 0)          # no release-mail pulls
        s.cfg = {"projects": [{"key": "commandcenter"}]}
        s._go_live_blocked.return_value = None
        s.go_live_review.return_value = {"approves": []}
        if real_review:
            # The real review and approval path over the Flow's tickets: a ticket with an open deploy gate is
            # approved (pipeline.confirm is recorded) unless Jay pulled it.
            import types
            s.tasks, s.store = self.ts, self.store
            s.pipeline = types.SimpleNamespace(compact=self.pl.compact, confirm=mock.Mock())
            s.go_live_review = lambda project: daemon.Daemon.go_live_review(s, project)
            s._wrap = lambda f, *a: (f, *a)
            s._pipeline_result = lambda f, *a, actor=None: f(*a)
        if not on:
            self.switch.turn(False)                 # a CONFIRMED off: the record reads, on is False, nothing invalid
        s.night = None
        s._to_coordinator = send
        s._autodeploy.return_value = self.ad
        self.ad.issue_launch_id = lambda: lid
        for n in ("_issue_launch_id", "_keep_launch_id", "_restore_launch_id", "_go_live_text", "_go_live_locked",
                  "_auto_deploy_on", "_policy_confirmed_off"):    # the real switch reads: the policy is what it says
            setattr(s, n, getattr(daemon.Daemon, n).__get__(s))
        return s

    def real_press(self, send, lid="b" * 32, on=True):
        from ccd import daemon
        s = self.real_daemon(send, lid, on)
        return lambda: asyncio.run(daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[]))

    # -- CC-128 fix 1: one press at a time; a second press while one is being delivered is refused at once
    def test_two_overlapping_presses_the_second_is_refused_and_the_first_keeps_its_id_and_launch(self):
        from ccd import daemon
        sent = []
        ids = iter(["a" * 32, "b" * 32])

        async def go():
            started, release = asyncio.Event(), asyncio.Event()

            async def send(*a):
                sent.append(a)
                started.set()
                await asyncio.wait_for(release.wait(), 5)     # the first delivery is held open
                return "lead"
            s = self.real_daemon(send)
            self.ad.issue_launch_id = lambda: next(ids)
            first = asyncio.ensure_future(daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[]))
            await asyncio.wait_for(started.wait(), 5)     # a harness error must fail the test, never hang the suite lock
            with self.assertRaises(daemon.ActionError) as cm:
                await asyncio.wait_for(daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[]), 5)
            release.set()
            return cm.exception, await asyncio.wait_for(first, 5)
        self.clock.t = PRESS_AT
        err, ok = asyncio.run(go())
        self.assertEqual(err.status, 409)
        self.assertIn("Go Live is already being sent", str(err))
        self.assertTrue(ok["ok"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0]["id"], "a" * 32)
        self.clock.t = START_AT                  # setUp's audit row (at PRESS_AT) is the one the API layer wrote for A
        self.assertEqual(self.run_release(launch="a" * 32)["recorded"], self.keys[:2])

    def test_a_failed_first_delivery_frees_the_next_press(self):
        from ccd import daemon
        results = [daemon.ActionError(502, "unreachable"), "lead"]
        sent = []

        async def send(*a):
            sent.append(a)
            r = results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        s = self.real_daemon(send)

        async def go():
            with self.assertRaises(daemon.ActionError):
                await daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[])
            return await daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[])
        self.assertTrue(asyncio.run(go())["ok"])
        self.assertEqual(len(sent), 2)

    def test_a_finished_press_frees_the_next_one(self):
        from ccd import daemon

        async def send(*a):
            return "lead"
        s = self.real_daemon(send)

        async def go():
            return [await daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[]) for _ in range(3)]
        self.assertTrue(all(r["ok"] for r in asyncio.run(go())))

    # -- CC-128 fix 2: an ID that cannot be made is a storage failure, not a press without an ID
    def test_a_press_whose_id_cannot_be_made_is_refused_and_delivers_nothing(self):
        from ccd import daemon
        sent = []

        async def send(*a):
            sent.append(a)
            return "lead"
        s = self.real_daemon(send)

        def boom():
            raise OSError("no entropy")
        self.ad.issue_launch_id = boom
        with self.assertRaises(daemon.ActionError) as cm:
            asyncio.run(daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[]))
        self.assertEqual(cm.exception.status, 503)
        self.assertEqual(sent, [])

    def test_a_press_whose_id_cannot_be_stored_sends_nothing_and_leaves_the_older_press_valid(self):
        from ccd import daemon
        sent = []

        async def send(*a):
            sent.append(a)
            return "lead"
        before = self.store.get(autodeploy.LAUNCH_KEY)[0]
        with mock.patch.object(self.store, "put", side_effect=OSError("disk")):
            with self.assertRaises(daemon.ActionError) as cm:
                self.real_press(send)()
        self.assertEqual(cm.exception.status, 503)
        self.assertIn("Go Live could not be recorded, nothing was sent", str(cm.exception))
        self.assertEqual(sent, [])
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], before)
        self.assertEqual(self.run_release()["recorded"], self.keys[:2])      # A's launch still counts

    def test_a_press_whose_delivery_fails_gives_the_older_press_its_id_back(self):
        from ccd import daemon
        seen = []

        async def send(project, kind, text, data):
            seen.append(self.store.get(autodeploy.LAUNCH_KEY)[0]["id"])      # B is on record while it is delivered
            raise daemon.ActionError(502, "unreachable")
        before = self.store.get(autodeploy.LAUNCH_KEY)[0]
        with self.assertRaises(daemon.ActionError):
            self.real_press(send)()
        self.assertEqual(seen, ["b" * 32])
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], before)
        self.assertEqual(self.run_release()["recorded"], self.keys[:2])

    def test_a_failed_delivery_does_not_overwrite_a_newer_press_or_revive_a_spent_id(self):
        prior = self.ad.store_launch_id("b" * 32)
        newer = self.press_again(PRESS_AT + 50)                          # a newer press stored its own ID meanwhile
        self.ad.abandon_launch_id("b" * 32, prior)
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0]["id"], newer)
        self.ad.store_launch_id("c" * 32)
        self.ad.abandon_launch_id("c" * 32, dict(prior, used=True))      # the older ID is already spent
        rec = self.store.get(autodeploy.LAUNCH_KEY)[0]
        self.assertTrue(rec["used"])
        self.assertNotEqual(rec["id"], self.launch_id)

    def test_a_press_delivered_whose_audit_row_failed_leaves_the_older_launch_recording_nothing(self):
        # B was stored and delivered; its audit row never landed. A's ID is replaced, so A's launch cannot match.
        async def send(*a):
            return "lead"
        self.real_press(send)()
        self.run_release(launch=self.launch_id)
        self.assertNothing("press is not on record")

    def test_a_press_delivered_whose_audit_row_failed_leaves_neither_the_older_nor_its_own_id_recording(self):
        # B was stored and delivered, its audit row never landed: A's ID is replaced and B's has no press behind it.
        # B is stored 30 s after A (inside the 60 s look-back) and before the launch context, so only the count and
        # the "own row" rule can refuse it, not the ID's own window (security read L5).
        async def send(*a):
            return "lead"
        self.clock.t = PRESS_AT + 30
        self.real_press(send)()
        self.clock.t = START_AT
        self.run_release(launch="b" * 32)
        self.assertNothing("press is not on record")
        self.run_release(launch=self.launch_id)
        self.assertNothing("press is not on record")

    def test_a_press_whose_store_and_audit_both_fail_delivers_nothing_and_a_launch_records_only_the_older_press(self):
        from ccd import daemon
        sent = []

        async def send(*a):
            sent.append(a)
            return "lead"
        with mock.patch.object(self.store, "put", side_effect=OSError("disk")):
            with self.assertRaises(daemon.ActionError):
                self.real_press(send)()
        self.assertEqual(sent, [])
        self.assertEqual(self.run_release()["recorded"], self.keys[:2])    # A is the only press that happened


    # -- CC-128 round 7 (security read f70b9a4)
    def known(self, rows):
        self.store.put(autodeploy.LAUNCH_KEY, dict(self.store.get(autodeploy.LAUNCH_KEY)[0], known=rows))

    def notice_count(self):
        return sum("Not recorded automatically, needs your approval" in t for _c, t in self.chat.sent)

    def test_the_press_stores_the_tickets_the_board_knew_as_merged_with_their_merge_sha(self):
        rec = self.store.get(autodeploy.LAUNCH_KEY)[0]
        self.assertEqual(sorted(rec["known"]), sorted([k, s] for k, s in zip(self.keys, [*SHAS[:2], "9" * 40])))
        self.assertNotIn("main", rec)

    def test_m1_an_old_local_origin_ref_at_the_press_changes_nothing_the_press_records_normally(self):
        # Round 8: the local origin/main ref can be old (nobody fetched). The press no longer reads git at all.
        self.origin = "e" * 40
        self.clock.t = PRESS_AT
        self.ad.store_launch_id(self.launch_id)           # the press again, with an old local ref
        self.clock.t = START_AT
        self.origin = TO
        self.assertEqual(self.run_release()["recorded"], self.keys[:2])
        self.assertEqual(self.notice_count(), 0)

    def test_m1_a_ticket_merged_after_the_press_is_not_recorded_and_is_named_in_one_notice(self):
        later = self.ticket(sha="d" * 40)                 # in the release range, merged after the press
        self.assertEqual(self.run_release()["recorded"], self.keys[:2])
        self.assertIsNone((self.pl.work(later)["deploy"] or {}).get("result"))
        self.assertEqual(self.notice_count(), 1)
        self.assertIn(later, self.notes())

    def test_m1_a_merge_sha_that_changed_after_the_press_is_not_recorded(self):
        key = self.keys[1]
        self.pl._tx(key, "system:automation", lambda tid, tk, w, at: (
            {}, {"merge": dict(w["merge"], sha="d" * 40)}, []))   # the poll recorded a different merge commit
        self.assertEqual(self.run_release()["recorded"], [self.keys[0]])
        self.assertIsNone((self.pl.work(key)["deploy"] or {}).get("result"))
        self.assertIn(key, self.notes())
        self.assertEqual(self.notice_count(), 1)

    def test_m1_an_empty_set_at_the_press_records_nothing_and_names_the_whole_release(self):
        self.known([])
        self.assertEqual(self.run_release()["recorded"], [])
        self.assertEqual(set(self.deploys().values()), {None})
        for key in self.keys[:2]:
            self.assertIn(key, self.notes())

    def test_m1_when_nothing_changed_since_the_press_every_ticket_of_the_release_is_recorded(self):
        self.assertEqual(self.run_release()["recorded"], self.keys[:2])

    def test_m1_a_set_that_cannot_be_read_refuses_the_press_with_the_policy_on_and_sends_it_without_an_id_off(self):
        from ccd import daemon
        sent = []

        async def send(project, kind, text, data):
            sent.append(text)
            return "lead"
        with mock.patch.object(self.ad, "known_merged", side_effect=RuntimeError("db")):
            with self.assertRaises(daemon.ActionError) as cm:
                self.real_press(send, on=True)()
            self.assertEqual(cm.exception.status, 503)
            self.assertEqual(sent, [])
            self.assertTrue(self.real_press(send, on=False)()["ok"])
        self.assertEqual(len(sent), 1)
        self.assertNotIn("LAUNCH ID", sent[0])

    def test_l1_a_later_press_without_its_own_audit_row_is_not_authorized_by_an_earlier_pressess_row(self):
        self.clock.t = PRESS_AT + 30                      # B, 30 s after A, whose row (at PRESS_AT) is the only one
        lid = self.ad.issue_launch_id()
        self.ad.store_launch_id(lid)
        self.clock.t = START_AT
        self.run_release(launch=lid)
        self.assertNothing("press is not on record")

    def test_l3_with_the_policy_off_a_store_failure_still_sends_the_press_without_an_id(self):
        sent = []

        async def send(project, kind, text, data):
            sent.append(text)
            return "lead"
        with mock.patch.object(self.store, "put", side_effect=OSError("disk")):
            r = self.real_press(send, on=False)()
        self.assertTrue(r["ok"])
        self.assertEqual(len(sent), 1)
        self.assertNotIn("LAUNCH ID", sent[0])
        self.assertNotIn("b" * 32, sent[0])

    def test_p3_a_store_failure_with_an_unreadable_switch_refuses_the_press_and_leaves_the_older_record(self):
        # Codex p3: an unreadable switch is not a confirmed Off, so the press must not go out without its ID.
        from ccd import daemon
        sent = []

        async def send(*a):
            sent.append(a)
            return "lead"
        before = self.store.get(autodeploy.LAUNCH_KEY)[0]
        readers = (mock.patch.object(self.ad.switch, "read", side_effect=RuntimeError("db")),
                   mock.patch.object(self.ad.switch, "read", return_value={"on": False, "auditId": None,
                                                                           "invalid": autodeploy.READ_ERROR}))
        for reader in readers:
            with mock.patch.object(self.store, "put", side_effect=OSError("disk")), reader:
                with self.assertRaises(daemon.ActionError) as cm:
                    self.real_press(send, on=True)()
            self.assertEqual(cm.exception.status, 503)
        self.assertEqual(sent, [])
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], before)

    def test_p3_a_store_failure_with_an_invalid_switch_record_refuses_the_press(self):
        from ccd import daemon
        sent = []

        async def send(*a):
            sent.append(a)
            return "lead"
        with mock.patch.object(self.store, "put", side_effect=OSError("disk")), \
                mock.patch.object(self.ad.switch, "read", return_value={"on": False, "auditId": None,
                                                                        "invalid": "the audit chain is broken"}):
            with self.assertRaises(daemon.ActionError) as cm:
                self.real_press(send, on=True)()
        self.assertEqual(cm.exception.status, 503)
        self.assertEqual(sent, [])

    def test_p3_a_confirmed_off_with_a_store_failure_still_sends_the_press_without_an_id(self):
        sent = []

        async def send(project, kind, text, data):
            sent.append(text)
            return "lead"
        with mock.patch.object(self.store, "put", side_effect=OSError("disk")):
            self.assertTrue(self.real_press(send, on=False)()["ok"])
        self.assertEqual(len(sent), 1)
        self.assertNotIn("LAUNCH ID", sent[0])

    # -- CC-088 x CC-128 merge: the order of the pull checks, the going_live counter and the launch ID
    def merged_press(self, send, pulled=None, **kw):                # kw: real_daemon options
        from ccd import daemon
        s = self.real_daemon(send, **kw)
        seen = {"counter": [], "stores": 0}
        real_known = self.ad.known_merged

        def known():
            seen["counter"].append(s.going_live)    # read while the press holds the CC-088 counter
            seen["stores"] += 1
            return real_known()
        self.ad.known_merged = known
        pull_patch = mock.patch.object(daemon.releasemail, "pulled", **(
            {"side_effect": pulled} if callable(pulled) else {"return_value": set(pulled or ())}))
        return s, seen, pull_patch

    def run_press(self, s, keys=()):
        from ccd import daemon
        return asyncio.run(daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=list(keys)))

    def test_merge_a_pull_check_that_stops_the_press_stores_no_id_and_replaces_no_older_one(self):
        async def send(*a):
            return "lead"

        def boom(store, project):
            raise RuntimeError("pull read failed")
        s, seen, pulls = self.merged_press(send, pulled=boom)
        before = self.store.get(autodeploy.LAUNCH_KEY)[0]
        from ccd import daemon
        with pulls, self.assertRaises(daemon.ActionError) as cm:     # unreadable pulls: a clear 503 (Codex p3)
            self.run_press(s)
        self.assertEqual(cm.exception.status, 503)
        self.assertEqual(seen["stores"], 0)
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], before)
        self.assertEqual(s.going_live, 0)

    def test_cc159_c4_a_go_live_refused_for_an_unreadable_release_mail_record_leaves_the_launch_id_as_it_was(self):
        from ccd import daemon

        async def send(*a):
            return "lead"
        # real_review: the daemon store is the real one, so the pull check reads the stored record. With a Mock
        # store it would read [] and the 503 would come from somewhere else.
        s, seen, _p = self.merged_press(send, real_review=True)
        # The real unreadable record, not a patched reader: a non-list, then a list holding a non-dict row.
        for bad in ("garbage", [None]):
            self.store.put("release_mail:commandcenter", bad)
            before = self.store.get(autodeploy.LAUNCH_KEY)[0]
            with self.assertRaises(daemon.ActionError) as cm:
                self.run_press(s)
            self.assertEqual(cm.exception.status, 503)
            self.assertIn("Slack pulls could not be read", str(cm.exception), bad)
            self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], before, bad)
            self.assertEqual(s.going_live, 0)

    def test_merge_a_refused_broker_check_stores_no_id_and_leaves_the_counter_clean(self):
        from ccd import daemon

        async def send(*a):
            return "lead"
        s, seen, pulls = self.merged_press(send)
        s._broker.side_effect = daemon.ActionError(403, "refused")
        before = self.store.get(autodeploy.LAUNCH_KEY)[0]
        with pulls, self.assertRaises(daemon.ActionError):
            self.run_press(s)
        self.assertEqual(seen["stores"], 0)
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], before)
        self.assertEqual(s.going_live, 0)

    def test_merge_the_set_is_stored_while_the_pull_hold_is_on_and_a_pulled_ticket_is_skipped_not_approved(self):
        from ccd import releasemail
        stored_at_send = []
        self.open_gate(self.keys[0])                          # really open deploy gates: the pulled one and another
        self.open_gate(self.keys[1])

        async def send(*a):
            stored_at_send.append((self.store.get(autodeploy.LAUNCH_KEY)[0]["id"], s.going_live))
            return "lead"
        s, seen, pulls = self.merged_press(send, pulled={self.keys[0]}, real_review=True)
        with pulls:
            r = self.run_press(s, self.keys[:2])
        self.assertEqual(seen["counter"], [1])               # taken with the hold on, as the message goes out
        self.assertEqual(stored_at_send, [("b" * 32, 1)])    # on record before the message, hold still on
        self.assertEqual(r["skipped"], [{"key": self.keys[0], "reason": releasemail.PULL_REASON}])
        self.assertEqual(r["approved"], [self.keys[1]])
        self.assertEqual([c.args[0] for c in s.pipeline.confirm.call_args_list], [self.keys[1]])   # never the pulled one
        self.assertEqual(s.going_live, 0)

    def test_merge_a_503_from_the_launch_id_leaves_the_counter_clean_and_a_failed_delivery_restores_the_older_record(self):
        from ccd import daemon
        sent = []

        async def send(*a):
            sent.append(a)
            raise daemon.ActionError(502, "unreachable")
        before = self.store.get(autodeploy.LAUNCH_KEY)[0]
        s, seen, pulls = self.merged_press(send)
        with pulls, mock.patch.object(self.store, "put", side_effect=OSError("disk")):
            with self.assertRaises(daemon.ActionError) as cm:
                self.run_press(s)
        self.assertEqual(cm.exception.status, 503)           # the store failed inside the hold ...
        self.assertEqual(seen["counter"], [1])
        self.assertEqual(s.going_live, 0)                    # ... and the counter went back
        self.assertEqual(sent, [])
        s2, seen2, pulls2 = self.merged_press(send)
        with pulls2, self.assertRaises(daemon.ActionError):
            self.run_press(s2)                               # delivery fails: the older record is restored
        self.assertEqual(len(sent), 1)
        self.assertEqual(s2.going_live, 0)
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], before)

    # -- CC-088 x CC-128 (Codex p3, P1): a ticket Jay pulled in Slack gets no automatic deploy record
    def open_gate(self, key):
        self.pl._tx(key, "system:automation", lambda tid, tk, w, at: ({}, {"gate": "deploy"}, []))

    def pulled_run(self, press_pulls, run_pulls, **ctx):
        """The press sees `press_pulls`; the release then runs while pulled() answers `run_pulls` (a set, or a list of
        sets taken one per call, or an exception)."""
        from ccd import releasemail
        with mock.patch.object(releasemail, "pulled", return_value=set(press_pulls)):
            self.clock.t = PRESS_AT
            self.ad.store_launch_id(self.launch_id)           # the press, with the pulls it saw
            self.clock.t = START_AT
        if isinstance(run_pulls, Exception):
            patch = mock.patch.object(releasemail, "pulled", side_effect=run_pulls)
        elif isinstance(run_pulls, list):
            patch = mock.patch.object(releasemail, "pulled", side_effect=[set(x) for x in run_pulls] + [set(run_pulls[-1])] * 9)
        else:
            patch = mock.patch.object(releasemail, "pulled", return_value=set(run_pulls))
        with patch:
            return self.run_release(**ctx)

    def assert_withheld(self, key, r):
        self.assertIsNone((self.pl.work(key)["deploy"] or {}).get("result"))
        self.assertEqual(self.pl.work(key)["gate"], "deploy")             # the gate stays open
        self.assertIn("Withheld by you in Slack, not recorded", self.notes())
        self.assertIn(key, self.notes().split("Withheld by you in Slack")[1])

    def test_pulled_the_press_stores_the_pulls_it_saw_next_to_the_launch_id(self):
        from ccd import releasemail
        with mock.patch.object(releasemail, "pulled", return_value={"CC-2", "CC-1"}):
            self.ad.store_launch_id("c" * 32)
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0]["pulled"], ["CC-1", "CC-2"])

    def test_pulled_before_the_press_the_ticket_is_not_recorded_and_its_gate_stays_open(self):
        self.open_gate(self.keys[0])
        r = self.pulled_run({self.keys[0]}, {self.keys[0]})
        self.assertEqual(r["recorded"], [self.keys[1]])
        self.assert_withheld(self.keys[0], r)

    def test_pulled_before_the_press_and_hidden_by_a_newer_digest_it_is_still_not_recorded(self):
        self.open_gate(self.keys[0])
        r = self.pulled_run({self.keys[0]}, set())            # the newest digest no longer lists the pull
        self.assertEqual(r["recorded"], [self.keys[1]])
        self.assert_withheld(self.keys[0], r)

    def test_pulled_after_the_press_the_ticket_is_not_recorded_and_its_gate_stays_open(self):
        self.open_gate(self.keys[0])
        r = self.pulled_run(set(), {self.keys[0]})
        self.assertEqual(r["recorded"], [self.keys[1]])
        self.assert_withheld(self.keys[0], r)

    def test_pulled_while_the_records_are_written_the_ticket_is_read_again_right_before_it(self):
        self.open_gate(self.keys[1])
        # reads: before the loop (none), before the first ticket (none), before the second (pulled)
        r = self.pulled_run(set(), [set(), set(), {self.keys[1]}])
        self.assertEqual(r["recorded"], [self.keys[0]])
        self.assert_withheld(self.keys[1], r)

    def test_pulled_a_failed_release_leaves_the_pulled_ticket_unrecorded_too(self):
        self.open_gate(self.keys[0])
        from ccd import releasemail
        with mock.patch.object(releasemail, "pulled", return_value={self.keys[0]}):
            self.clock.t = PRESS_AT
            self.ad.store_launch_id(self.launch_id)
            self.clock.t = START_AT
            self.context_file()
            self.start()
            self.append(self.line(result="failed"))
            r = self.decide()
        self.assertEqual(r["recorded"], [self.keys[1]])
        self.assert_withheld(self.keys[0], r)

    def test_pulled_unreadable_pulls_record_nothing_and_say_so(self):
        self.open_gate(self.keys[0])
        r = self.pulled_run(set(), RuntimeError("store"))
        self.assertEqual(r["recorded"], [])
        self.assertEqual(set(self.deploys().values()), {None})
        self.assertEqual(self.pl.work(self.keys[0])["gate"], "deploy")
        self.assertIn("The Slack pulls could not be read, so nothing was recorded automatically", self.notes())

    def test_pulled_unreadable_part_way_names_only_the_tickets_not_yet_recorded_or_withheld(self):
        from ccd import releasemail
        with mock.patch.object(releasemail, "pulled", return_value=set()):
            self.clock.t = PRESS_AT
            self.ad.store_launch_id(self.launch_id)
            self.clock.t = START_AT
        # reads: before the loop, before the first ticket (both fine), before the second (fails)
        with mock.patch.object(releasemail, "pulled", side_effect=[set(), set(), RuntimeError("store")]):
            r = self.run_release()
        self.assertEqual(r["recorded"], [self.keys[0]])
        note = self.notes().split("could not be read part-way")[1]
        self.assertIn("for the rest", note)
        self.assertIn(self.keys[1], note)
        self.assertNotIn(self.keys[0], note)

    def test_pulled_a_launch_record_whose_pull_list_is_not_ticket_keys_records_nothing(self):
        for bad in ("CC-1", [None], ["not a key"], {"CC-1": 1}):
            self.setUp()
            rec = dict(self.store.get(autodeploy.LAUNCH_KEY)[0], pulled=bad)
            self.store.put(autodeploy.LAUNCH_KEY, rec)
            self.assertEqual(self.run_release()["recorded"], [], bad)
            self.assertIn("The press record has no list of Slack pulls", self.notes())

    def test_pulled_unreadable_pulls_stop_the_press_with_a_503_and_nothing_is_approved_or_sent(self):
        from ccd import daemon, releasemail
        sent = []

        async def send(*a):
            sent.append(a)
            return "lead"
        self.open_gate(self.keys[0])
        s, seen, _p = self.merged_press(send, real_review=True)
        before = self.store.get(autodeploy.LAUNCH_KEY)[0]
        with mock.patch.object(releasemail, "pulled", side_effect=ValueError("bad")):
            with self.assertRaises(daemon.ActionError) as cm:
                self.run_press(s, self.keys[:1])
        self.assertEqual(cm.exception.status, 503)
        self.assertIn("Slack pulls could not be read", str(cm.exception))
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], before)      # CC-159: no launch ID stored
        self.assertEqual((sent, s.pipeline.confirm.call_count, s.going_live), ([], 0, 0))

    def test_pulled_unreadable_pulls_make_the_hq_review_say_so_instead_of_breaking(self):
        from ccd import daemon, releasemail
        self.open_gate(self.keys[0])
        s = self.real_daemon(None, real_review=True)
        with mock.patch.object(releasemail, "pulled", side_effect=ValueError("bad")):
            out = daemon.Daemon.go_live_review(s, "commandcenter")
        self.assertEqual(out["approves"], [])
        self.assertIn("Slack pulls could not be read", out["warnings"][0]["reason"])

    def test_pulled_unreadable_pulls_after_the_message_skip_the_ticket_instead_of_approving_it(self):
        from ccd import releasemail
        self.open_gate(self.keys[0])

        async def send(*a):
            return "lead"
        s, seen, _p = self.merged_press(send, real_review=True)
        # reads: the review, the press check, the stored set at the press, then the per-ticket read fails
        with mock.patch.object(releasemail, "pulled", side_effect=[set(), set(), set(), ValueError("bad")]):
            r = self.run_press(s, self.keys[:1])
        self.assertEqual(r["approved"], [])
        self.assertIn("could not be read", r["skipped"][0]["reason"])
        self.assertEqual(s.pipeline.confirm.call_count, 0)

    def test_pulled_a_press_record_without_the_pull_list_records_nothing_and_says_so(self):
        rec = dict(self.store.get(autodeploy.LAUNCH_KEY)[0])
        del rec["pulled"]
        self.store.put(autodeploy.LAUNCH_KEY, rec)            # a record written before the field existed
        r = self.run_release()
        self.assertEqual(r["recorded"], [])
        self.assertEqual(set(self.deploys().values()), {None})
        self.assertIn("The press record has no list of Slack pulls, so nothing was recorded automatically", self.notes())

    def test_pulled_nobody_pulled_everything_is_recorded_as_before(self):
        self.open_gate(self.keys[0])
        r = self.pulled_run(set(), set())
        self.assertEqual(r["recorded"], self.keys[:2])
        self.assertNotIn("Withheld by you", self.notes())
        self.assertNotEqual(self.pl.work(self.keys[0])["gate"], "deploy")   # the pass cleared the gate, as before

    def test_pulled_a_press_whose_pulls_cannot_be_read_is_refused_with_the_policy_on(self):
        from ccd import daemon, releasemail
        sent = []

        async def send(*a):
            sent.append(a)
            return "lead"
        before = self.store.get(autodeploy.LAUNCH_KEY)[0]
        # the daemon's own pull check reads fine; the read the press stores with its ID fails
        with mock.patch.object(releasemail, "pulled", side_effect=[set(), RuntimeError("store")]):
            with self.assertRaises(daemon.ActionError) as cm:
                self.real_press(send, on=True)()
        self.assertEqual(cm.exception.status, 503)
        self.assertEqual(sent, [])
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], before)

    def test_merge_a_text_that_cannot_be_built_restores_the_older_record_and_the_counter_and_sends_nothing(self):
        sent = []

        async def send(*a):
            sent.append(a)
            return "lead"
        s, seen, pulls = self.merged_press(send)
        s._go_live_text = mock.Mock(side_effect=RuntimeError("template"))
        before = self.store.get(autodeploy.LAUNCH_KEY)[0]
        with pulls, self.assertRaises(RuntimeError):
            self.run_press(s)
        self.assertEqual(sent, [])
        self.assertEqual(s.going_live, 0)
        self.assertEqual(self.store.get(autodeploy.LAUNCH_KEY)[0], before)

    def test_cancelling_a_press_while_it_is_being_sent_frees_the_lock_and_gives_the_older_id_back(self):
        from ccd import daemon
        before = self.store.get(autodeploy.LAUNCH_KEY)[0]
        sent = []

        async def go():
            started = asyncio.Event()

            async def send(project, kind, text, data):
                sent.append(text)
                if len(sent) == 1:
                    started.set()
                    await asyncio.sleep(60)            # held until it is cancelled
                return "lead"
            s = self.real_daemon(send)
            first = asyncio.ensure_future(daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[]))
            await asyncio.wait_for(started.wait(), 5)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(first, 5)
            return await asyncio.wait_for(daemon.Daemon.act_go_live(s, "commandcenter", developer=True, keys=[]), 5)
        self.assertTrue(asyncio.run(go())["ok"])
        self.assertEqual(len(sent), 2)
        # the second press stored its own ID; the cancelled one restored the older record first (no id of the first)
        self.assertNotEqual(self.store.get(autodeploy.LAUNCH_KEY)[0]["id"], before["id"])

    def journal_reset(self):
        open(self.journal, "wb").close()
        self.ad.cursor = self.ad._journal_stat()

    def test_a_stored_id_that_is_not_the_expected_record_never_matches(self):
        for junk in ("text", {"id": self.launch_id, "at": "x", "used": False}, {"id": self.launch_id, "at": 1500},
                     {"id": 5, "at": 1500, "used": False}, None):
            self.setUp()
            self.store.put(autodeploy.LAUNCH_KEY, junk)
            self.run_release()
            self.assertNothing("press is not on record")

    def test_a_stored_run_record_with_a_path_or_secret_as_its_commit_never_reaches_messages(self):
        # CC-128 review (P2): only a 40-hex commit is shown; anything else reads as unknown.
        bad = "/home/x/.secret-token-abcdef0123456789"
        self.store.put(autodeploy.RUN_KEY, {"state": "waiting", "commit": bad, "enable": 1})
        self.context_file()
        self.start()
        self.assertNotIn("secret", self.notes())
        self.assertNotIn("/home", self.notes())
        self.assertIn("release unknown", self.notes())
        self.ad.commit = bad
        self.assertEqual(self.ad._rel(), "unknown")
        self.ad._run("waiting")
        self.assertIsNone(self.store.get(autodeploy.RUN_KEY)[0]["commit"])

    def test_wrong_from_wrong_running_commit_bad_web_bad_range_and_bad_ancestry_record_nothing(self):
        cases = [(lambda: self.append(self.line(from_="c" * 40)), None),
                 (lambda: self.append(self.line(to="c" * 40)), None),
                 (lambda: self.append(self.line(web="other-web")), None),
                 (lambda: (setattr(self, "range", []), self.append(self.line())), None),
                 (lambda: (setattr(self, "ancestor", False), self.append(self.line())), None)]
        for do, _ in cases:
            self.setUp()
            self.context_file()
            self.start()
            do()
            self.decide()
            self.assertNothing()

    def test_a_pass_needs_main_at_the_release_and_green_ci_on_it(self):
        self.context_file()
        self.start()
        self.append(self.line())
        self.origin = "f" * 40
        self.decide()
        self.assertNothing("main moved")
        self.setUp()
        self.context_file()
        self.start()
        self.append(self.line())
        self.ci_result = (False, "red", 55, 1)
        self.decide()
        self.assertNothing("CI is not a green")

    def test_ci_ids_are_recorded_on_a_pass(self):
        self.context_file()
        self.start()
        self.append(self.line())
        self.decide()
        self.assertEqual(self.pl.work(self.keys[0])["deploy"]["auto"]["ci"], {"run": 55, "attempt": 1})

    # -- the switch during the wait
    def test_off_during_the_wait_records_nothing_and_on_again_does_not_backfill(self):
        self.context_file()
        self.start()
        self.append(self.line())
        self.switch.turn(False)
        self.switch.turn(True)
        self.decide()
        self.assertEqual(set(self.deploys().values()), {None})

    def test_off_between_two_tickets_of_one_release_stops_the_second(self):
        self.context_file()
        self.start()
        self.append(self.line())
        real = self.pl.auto_deployed

        def one_then_off(*a, **kw):
            out = real(*a, **kw)
            self.switch.turn(False)
            return out
        self.pl.auto_deployed = one_then_off
        self.decide()
        self.assertEqual(list(self.deploys().values()), ["pass", None, None])
        self.assertIn("switched off part-way", self.notes())

    def test_an_invalid_switch_record_alerts_once_at_start_and_never_schedules_a_decision(self):
        self.audit.record(actor="jay", verified=True, via="developer", method="SWITCH", path="/x", status=200,
                          summary="auto-deploy on seq=9 at=10 prev=" + "0" * 64 + " sig=" + "0" * 64)
        self.start()
        self.assertEqual(len(self.chat.sent), 1)
        self.assertEqual(self.ad.prepare(), {"done": True})

    def test_cc139_startup_over_a_multi_row_earlier_key_history_posts_the_notice_once_and_records_nothing(self):
        # c2: rows from before a rotation are shown as unverified at start; nothing is deleted or written.
        old = Switch(self.audit, lambda m: sign("earlier" + m))
        for want in (True, False, True):
            old.turn(want)
        n = self.ts.db.execute("SELECT COUNT(*) FROM audit_events WHERE method='SWITCH'").fetchone()[0]
        r = self.start()
        self.assertEqual((r["on"], r["reason"]), (False, "signature-mismatch"))
        self.assertEqual(len(self.chat.sent), 1)
        self.assertIn("docs/runbooks/auto-deploy-policy.md", self.notes())
        self.assertEqual(self.ad.prepare(), {"done": True})
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM audit_events WHERE method='SWITCH'").fetchone()[0], n)

    def test_a_stray_switch_row_fails_closed_and_alerts_jay_until_jay_signs_again(self):
        # CC-128 review: a bad SWITCH row leaves the policy off with Jay told; only Jay's On (the next signed row,
        # linked to the newest one) brings it back, and the stray row is then history.
        self.audit.record(actor="jay", verified=True, via="developer", method="SWITCH", path="/x", status=200,
                          summary="not a switch row at all")
        r = self.start()
        self.assertFalse(r["on"])
        self.assertIsNotNone(r["invalid"])
        self.assertIn("not valid", self.notes())
        self.assertIn("docs/runbooks/auto-deploy-policy.md", self.notes())
        self.assertFalse(self.switch.read(full=True)["on"])
        self.assertFalse(self.switch.turn(False)["on"])                     # off writes nothing over it
        self.assertEqual(self.ad.prepare(), {"done": True})
        self.assertEqual(set(self.deploys().values()), {None})
        self.assertTrue(self.switch.turn(True)["on"])                        # Jay re-signs
        self.assertTrue(self.switch.read(full=True)["on"])

    def test_switch_off_at_start_means_no_run_and_no_records(self):
        self.switch.turn(False)
        self.context_file()
        self.start()
        self.append(self.line())
        self.assertEqual(self.ad.prepare(), {"done": True})
        self.assertIsNone(self.store.get(autodeploy.RUN_KEY)[0])

    # -- F1: crash and restart alert
    def test_a_restart_that_finds_a_waiting_or_recording_run_alerts_and_never_replays_it(self):
        for state in ("waiting", "recording"):
            self.setUp()
            self.store.put(autodeploy.RUN_KEY, {"state": state, "commit": "e" * 40})
            self.context_file()
            self.start()
            self.assertIn("ccd restarted while its step", self.notes())
            self.assertIn(("e" * 12), self.notes())
            self.append(self.line())                                          # the new process decides its own release only
            self.decide()
            self.assertEqual(self.store.get(autodeploy.RUN_KEY)[0]["state"], "finished")

    def test_a_crash_mid_recording_leaves_a_recording_run_that_the_next_start_alerts_about(self):
        self.context_file()
        self.start()
        self.append(self.line())

        def crash(*a, **kw):
            raise KeyboardInterrupt
        self.pl.auto_deployed = crash
        with self.assertRaises(KeyboardInterrupt):
            self.decide()
        self.assertEqual(self.store.get(autodeploy.RUN_KEY)[0]["state"], "recording")
        # a fresh process reads the same store
        ad2 = AutoDeploy(switch=self.switch, store=self.store, pipeline=self.pl, audit=self.audit, chat=self.chat,
                         releases=None, event=lambda *a: None, on_result=lambda *a: None, git=self.git,
                         journal_path=self.journal, context_path=self.context, web_link=self.link)
        ad2.begin("e" * 40, (TO, START_AT), START_AT + 500)
        self.assertIn("was recording", self.notes())

    def test_records_hold_only_keys_ids_and_names_no_journal_text(self):
        self.context_file()
        self.start()
        self.append(json.dumps({"at": "2026-12-10T12:00:00Z", "from": FROM, "to": TO, "web": WEB, "result": "healthy",
                                "reason": "SECRET-LOOKING-TEXT", "check": "x"}) + "\n")
        self.decide()
        blob = json.dumps(self.pl.work(self.keys[0])["deploy"]) + self.notes()
        self.assertNotIn("SECRET-LOOKING-TEXT", blob)


class GithubCiTests(unittest.TestCase):
    """CC-128 review: autodeploy.github_ci is ccd's own read of the go-live CI gate; gh is replaced, never called."""

    def runs(self, **kw):
        r = {"id": 55, "head_sha": TO, "event": "push", "head_branch": "main", "status": "completed",
             "conclusion": "success", "run_number": 3, "run_attempt": 2}
        r.update(kw)
        return [r]

    def call(self, runs, jobs=None, raises=None):
        from ccd import ci_gate
        jobs = jobs if jobs is not None else [{"name": "backend", "status": "completed", "conclusion": "success"},
                                              {"name": "web", "status": "completed", "conclusion": "success"}]

        def gh_runs(slug, sha):
            if raises:
                raise raises
            return runs
        with mock.patch.object(ci_gate, "gh_runs", gh_runs), mock.patch.object(ci_gate, "gh_jobs", lambda *a: jobs):
            return autodeploy.github_ci(TO)

    def test_green_gives_the_run_and_attempt_the_record_carries(self):
        ok, reason, run, attempt = self.call(self.runs())
        self.assertEqual((ok, run, attempt), (True, 55, 2))
        self.assertIn("green", reason)

    def test_red_or_missing_ci_is_not_ok(self):
        self.assertFalse(self.call(self.runs(conclusion="failure"))[0])
        self.assertFalse(self.call([])[0])
        self.assertFalse(self.call(self.runs(), jobs=[])[0])

    def test_a_github_error_is_a_refusal_never_an_exception(self):
        from ccd import ci_gate
        self.assertEqual(self.call([], raises=ci_gate.GateError("gh is down")), (False, "gh is down", None, None))


class LaunchContextTests(unittest.TestCase):
    def test_the_optional_launch_id_is_strictly_checked_written_and_read_back(self):
        lid = "0123456789abcdef" * 2
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ctx.json")
            args = ["--file", p, "--branch", "main", "--to", TO, "--from", FROM, "--web", WEB]
            self.assertEqual(launch_context.main(args + ["--launch", lid]), 0)
            self.assertEqual(launch_context.read(p)["launch"], lid)
            # CC-128 review (P2): `--launch=<value>`, so a value that starts with a dash reaches our format check
            # instead of failing in argparse before it.
            for bad in ("", "g" * 32, lid.upper(), lid[:-1], lid + "0", "-" + lid[1:], lid + "\n"):
                self.assertEqual(launch_context.main(args + [f"--launch={bad}"]), 1, bad)
            self.assertEqual(launch_context.read(p)["launch"], lid)            # refusals wrote nothing
            self.assertEqual(launch_context.main(args), 0)
            self.assertNotIn("launch", launch_context.read(p))                  # without it, as today

    def test_a_context_file_with_a_malformed_launch_id_reads_as_no_context(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ctx.json")
            ctx = launch_context.build("main", TO, FROM, WEB, now=1)
            for bad in ("zz", 5, ["a" * 32], ""):
                with open(p, "w") as f:
                    json.dump(dict(ctx, launch=bad), f)
                self.assertIsNone(launch_context.read(p), repr(bad))

    def test_a_fifo_or_link_at_the_context_path_reads_as_no_context_and_never_blocks_startup(self):
        # Codex review of c615b11, P1: the startup snapshot must not wait on a FIFO left at the context path.
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "launch-context.json")
            os.mkfifo(path)
            self.assertIsNone(launch_context.read(path))
            os.unlink(path)
            real = os.path.join(d, "real.json")
            launch_context.write(real, launch_context.build("main", TO, FROM, WEB, now=1))
            os.symlink(real, path)
            self.assertIsNone(launch_context.read(path))
            self.assertIsNotNone(launch_context.read(real))

    def test_the_temp_file_is_exclusive_so_a_fifo_or_link_in_its_place_cannot_stall_or_redirect_the_write(self):
        # Codex review P1: the old PID-derived name could be a FIFO (an open would block) or a symlink (followed).
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "launch-context.json")
            ctx = launch_context.build("main", TO, FROM, WEB, now=1)
            with mock.patch.object(launch_context.secrets, "token_hex", lambda n: "f" * 16):
                tmp = f"{path}.{os.getpid()}.{'f' * 16}.tmp"
                os.mkfifo(tmp)
                with self.assertRaises(FileExistsError):
                    launch_context.write(path, ctx)
                os.unlink(tmp)
                victim = os.path.join(d, "victim")
                os.symlink(victim, tmp)
                with self.assertRaises(FileExistsError):
                    launch_context.write(path, ctx)
                self.assertFalse(os.path.exists(victim))
            launch_context.write(path, ctx)
            self.assertEqual(launch_context.read(path), ctx)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_written_atomically_read_back_and_refuses_bad_fields(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ctx.json")
            self.assertEqual(launch_context.main(["--file", p, "--branch", "main", "--to", TO, "--from", FROM, "--web", WEB]), 0)
            self.assertEqual(launch_context.read(p)["branch"], "main")
            self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")
            self.assertEqual(launch_context.main(["--file", p, "--branch", "main", "--to", "nope", "--web", WEB]), 1)
            self.assertEqual(launch_context.read(p)["to"], TO)             # the refusal wrote nothing
            self.assertEqual(launch_context.main(["--file", p, "--branch", "main", "--to", TO, "--from", "", "--web", "a b"]), 1)

    def test_a_missing_oversized_or_foreign_file_reads_as_none(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ctx.json")
            self.assertIsNone(launch_context.read(p))
            for text in ("x" * 5000, "{}", '{"v":2}', "[1]"):
                with open(p, "w") as f:
                    f.write(text)
                self.assertIsNone(launch_context.read(p))


if __name__ == "__main__":
    unittest.main()
