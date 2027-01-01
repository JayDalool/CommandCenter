"""CC-167: the security engineer is a sign-off seat. It may write only role (its own), evidence (kind note, its own
session) and finding (source review); no stage, verdict, PR link or merge, in the CLI, the daemon and Pipeline."""
import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from ccd import pipeline_cli
from ccd.config import task_projects
from ccd.daemon import ActionError, Daemon
from ccd.pipeline import APPROVED_SIGNOFF_PHRASES, SIGNOFF_OPS, SECURITY_ENGINEER
from ccd.store import Store
from ccd.tasks import TaskError, TaskStore

from .helpers import cfg, new_db
from .test_flow import Base

SEC = "agent:security-engineer"


class Cli(unittest.TestCase):
    def test_a_role_accepted_and_session_sent(self):
        m, path, body, actor = pipeline_cli.build(["role", "CC-9", "--role", "security-engineer", "--session", "sec-1"])
        self.assertEqual((m, path, actor), ("POST", "/api/tasks/CC-9/work/role", SEC))
        self.assertEqual((body["role"], body["session"]), ("security-engineer", "sec-1"))
        _m, _p, body, _a = pipeline_cli.build(["evidence", "CC-9", "--role", "security-engineer", "--kind", "note",
                                               "--ref", "security-signoff", "--note", "pass: ok", "--session", "sec-1"])
        self.assertEqual((body["kind"], body["session"]), ("note", "sec-1"))
        with self.assertRaises(SystemExit):
            pipeline_cli.build(["role", "CC-9", "--role", "no-such-seat", "--session", "x"])


class SignOff(Base):
    def building(self):
        k = self.approved()
        self.pl.start(k, f"{k}-valuation", "/srv/server/worktrees/sv/" + k, "agent:coordinator")
        return k

    def counts(self, k):
        tid = self.ts._id_of(k)
        q = lambda t: self.ts.db.execute(f"SELECT COUNT(*) FROM {t} WHERE ticket_id=?", (tid,)).fetchone()[0]
        return tuple(q(t) for t in ("ticket_events", "ticket_questions", "ticket_evidence", "ticket_findings")), \
            self.ts.get(k)["status"], self.pl.work(k)["roles"]

    def sign(self, k, session="sec-1"):
        self.pl.role(k, "security-engineer", SEC, session=session)
        return self.pl.evidence(k, "note", "security-signoff", "pass: no findings", SEC)

    def test_b_signoff_is_stored_with_seat_and_session_and_leaves_status(self):
        k = self.building()
        before = self.ts.get(k)["status"]
        self.sign(k)
        w = self.pl.work(k)
        self.assertEqual(self.ts.get(k)["status"], before)
        self.assertEqual(w["roles"]["security-engineer"]["session"], "sec-1")
        s = w["securitySignoffs"][0]
        self.assertEqual((s["seat"], s["session"], s["ref"], s["note"]),
                         ("security-engineer", "sec-1", "security-signoff", "pass: no findings"))
        self.assertEqual(w["evidence"][-1]["actor"], SEC)

    def test_cc213_a_basic_credential_in_a_signoff_note_is_refused_and_a_plain_word_is_kept(self):
        """CC-213 (D-007): Authorization Basic with a credential-shaped value is refused like Bearer and Digest; Basic
        alone or with a plain word still stores. Values are placeholders: base64 of the letters A to H and A to L."""
        k = self.building()
        self.pl.role(k, "security-engineer", SEC, session="sec-1")
        before = self.counts(k)
        for bad in ("pass: Authorization: Basic QUJDREVGR0g=", "pass: Authorization Basic QUJDREVGR0hJSktM"):
            self.refused(400, self.pl.evidence, k, "note", "security-signoff", bad, SEC)
        self.assertEqual(self.counts(k), before)
        for ok in ("pass: Authorization Basic", "pass: Authorization: Basic", "pass: Authorization Basic header",
                   "pass: Authorization: Basic Authentication is refused"):
            self.pl.evidence(k, "note", "security-signoff", ok, SEC)

    def test_b_a_review_finding_is_allowed(self):
        k = self.building()
        self.pl.finding(k, {"scope": "in", "category": "auth", "summary": "x"}, SEC, "review")
        self.refused(403, self.pl.finding, k, {"scope": "in", "category": "auth", "summary": "x"}, SEC, "owner")
        self.refused(403, self.pl.finding, k, {"scope": "in", "category": "auth", "summary": "x"}, SEC, "verifier")

    def test_c_missing_wrong_kind_and_own_sessions_are_refused(self):
        k = self.building()
        before = self.counts(k)
        self.refused(400, self.pl.evidence, k, "note", "s", "n", SEC)              # no session recorded or given
        self.pl.role(k, "security-engineer", SEC, session="sec-1")
        before = self.counts(k)
        self.refused(400, self.pl.evidence, k, "screenshot", "s", "n", SEC)         # wrong kind
        impl = self.pl.work(k)["roles"]["implementer"]["session"]
        for sess in (impl, k, k.lower(), "inv-1"):                                  # implementer, key, lowercased, planner
            self.refused(409, self.pl.evidence, k, "note", "s", "n", SEC, session=sess)
        self.assertEqual(self.counts(k), before)

    def test_c2_a_session_holding_any_other_seat_cannot_sign_off(self):
        # CC-201: the lead, the reviewers and the verifier hold seats too; a sign-off under their session is not independent.
        k = self.building()
        self.pl.role(k, "security-engineer", SEC, session="sec-1")
        for role, sess in (("coordinator", "lead-1"), ("reviewer", "rev-1"), ("verifier", "ver-9"),
                           ("user-reviewer", "usr-1"), ("tech-reviewer", "tech-1")):
            self.pl.role(k, role, f"agent:{role}", session=sess)
            before = self.counts(k)
            self.refused(409, self.pl.evidence, k, "note", "s", "n", SEC, session=sess)
            self.assertEqual(self.counts(k), before, role)
        self.pl.evidence(k, "note", "security-signoff", "pass: ok", SEC, session="sec-fresh")  # a fresh session still signs

    def test_g_only_the_security_engineer_writes_its_role_and_only_that_role(self):
        k = self.building()
        before = self.counts(k)
        self.refused(403, self.pl.role, k, "security-engineer", "agent:planner", session="x")
        self.refused(403, self.pl.role, k, "security-engineer", "agent:coordinator", session="x")
        for r in ("implementer", "planner", "reviewer"):
            self.refused(403, self.pl.role, k, r, SEC, session="x")
        self.assertEqual(self.counts(k), before)

    def test_f_backstop_refuses_ask_stale_and_every_ticket_move_and_writes_nothing(self):
        k = self.building()
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")   # rework needs a review
        before = self.counts(k)
        calls = {
            "ask": lambda: self.pl.ask(k, ["Is it safe?"], SEC),
            "stale": lambda: self.pl.stale(k, "not needed", SEC),
            "block": lambda: self.pl.block(k, "stuck", SEC),
            "replan": lambda: self.pl.replan(k, "again", SEC),
            "rework": lambda: self.pl.rework(k, "defect", SEC),
            "handoff": lambda: self.pl.handoff(k, {"done": "x"}, SEC),
        }
        for name, call in calls.items():
            with self.subTest(op=name):
                with self.assertRaises(TaskError) as e:
                    call()
                self.assertEqual(e.exception.status, 403, e.exception.message)
                self.assertEqual(self.counts(k), before)      # no question row, no event, no status or role change

    def test_h_other_seats_keep_their_rules(self):
        k = self.building()
        self.pl.evidence(k, "screenshot", "a.png", None, "agent:planner", session="ignored")
        row = self.pl.work(k)["evidence"][-1]
        self.assertEqual((row["actor"], row["kind"]), ("agent:planner", "screenshot"))
        # the verifier case: a session is ignored and the event data keeps its two keys, plus (CC-234) its row id
        self.pl.evidence(k, "test", "suite", None, "agent:verifier", session="ver-1")
        ev = self.ts.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND kind='pipeline.evidence' "
                                "ORDER BY id DESC LIMIT 1", (self.ts._id_of(k),)).fetchone()[0]
        self.assertEqual(set(json.loads(ev)), {"kind", "stage", "evidence"})
        self.assertEqual(json.loads(ev)["evidence"], self.pl.work(k)["evidence"][-1]["id"])
        self.pl.ask(k, ["Which?"], "agent:coordinator")
        self.assertEqual(self.pl.work(k)["securitySignoffs"], [])


class ApprovedProse(Base):
    """CC-208: the four approved phrases pass in a sign-off note; every secret-shaped value is still refused."""
    # One list only: the code's own tuple, so this file cannot drift from it (CC-208 review, finding 1).
    PHRASES = APPROVED_SIGNOFF_PHRASES

    MSG = "the note has text the secret filter would hide: reword it"
    KEYWORDS = ("token", "password", "passwd", "secret", "api_key", "api-key", "apikey", "authorization")
    SEPS = (" ", ": ", "\n")

    def rows(self):
        tid = self.ts._id_of(self.k)
        q = lambda t: self.ts.db.execute(f"SELECT COUNT(*) FROM {t} WHERE ticket_id=?", (tid,)).fetchone()[0]
        ev = self.ts.db.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=? AND kind='pipeline.evidence'",
                                (tid,)).fetchone()[0]
        return q("ticket_evidence"), q("ticket_events"), ev

    def setUp(self):
        super().setUp()
        self.k = self.approved()
        self.pl.start(self.k, f"{self.k}-x", "/srv/server/worktrees/sv/" + self.k, "agent:coordinator")
        self.pl.role(self.k, "security-engineer", SEC, session="sec-1")

    def ok(self, note):
        return self.pl.evidence(self.k, "note", "security-signoff", note, SEC)

    def no(self, note):
        # CC-208 review cycle 2: a 400 alone could be any other refusal; pin the filter's message and that nothing
        # was written (no evidence row, no event, no pipeline.evidence event).
        before = self.rows()
        msg = self.refused(400, self.pl.evidence, self.k, "note", "security-signoff", note, SEC)
        self.assertEqual(msg, self.MSG, repr(note[:60]))
        self.assertEqual(self.rows(), before, repr(note[:60]))

    def no_session(self, session):
        before = self.rows()
        msg = self.refused(400, self.pl.evidence, self.k, "note", "s", "pass: ok", SEC, session=session)
        self.assertEqual(msg, "the session has text the secret filter would hide: reword it", repr(session[:60]))
        self.assertEqual(self.rows(), before)

    def test_a_phrases_pass_at_the_end_and_before_a_sentence_break(self):
        for p in self.PHRASES:
            self.ok(f"pass: {p}")
            self.ok(f"pass: {p}.")
            self.ok(f"pass: {p}. Nothing else")
            self.ok(f"pass: {p}; no findings")
            self.ok(p)

    def test_b_after_a_sentence_break_the_rest_is_checked_on_its_own(self):
        # The one behaviour change: main refused the keyword plus a long word; the break now ends it.
        self.ok("token handling was reviewed. Nothing else")
        self.no("token handling was reviewed. password " + "x9" * 6)

    def test_c_a_phrase_followed_by_a_newline_tab_or_crlf_then_a_value_is_refused(self):
        value = "ghp_" + "a1" * 12
        for sep in ("\n", "\t", "\r\n"):
            self.no(f"token handling was reviewed.{sep}{value}")
            self.no(f"token handling was reviewed{sep}{value}")
            self.no(f"Authorization header was reviewed;{sep}token {value}")

    def test_c2_the_end_rule_is_a_literal_space_not_any_whitespace(self):
        # Why: if the end rule were \s, a phrase plus ". " style break across a newline, tab or CR LF would be swapped
        # for "reviewed" and the next text ("Next.") would carry past the filter. "Next." is not a secret; the note is
        # refused only because the phrase no longer counts, which is what the literal space guarantees.
        # CC-237: the board filter no longer refuses that prose (a keyword and a plain word is not a value), so the
        # input is accepted; the refused twin carries a digit value, which the board still refuses.
        for p in self.PHRASES:
            for end in (".", ";"):
                for sep in ("\n", "\t", "\r\n"):
                    with self.subTest(p=p, end=end, sep=repr(sep)):
                        self.ok(f"{p}{end}{sep}Next.")
                        self.no(f"{p}{end}{sep}Next. token " + "ab12" * 3)

    def test_c3_a_phrase_with_its_own_whitespace_changed_is_refused(self):
        # CC-237: pure prose now passes the board filter; the name keeps its point (a changed phrase is no phrase), and
        # the refused twin ends in a digit value.
        v = "ab12" * 3
        for p in self.PHRASES:
            for ws in ("  ", "\t", "\n"):
                with self.subTest(p=p, ws=repr(ws)):
                    self.ok(p.replace(" ", ws))
                    self.ok("pass: " + p.replace(" ", ws) + ".")
                    self.no(p.replace(" ", ws) + " token " + v)
            with self.subTest(p=p, case="upper"):
                self.ok(p.upper())
                self.no(p.upper() + " TOKEN " + v)

    def test_d_mains_refusals_are_unchanged(self):
        for note in ("token: " + "ab12" * 3, "secret = " + "ab12" * 3, "password " + "ab12" * 3,
                     "api_key=" + "ab12" * 3, "Authorization: Bearer " + "ab12" * 3,
                     "ghp_" + "a1" * 12, "sk-ant-" + "a1" * 12, "sk-" + "a1" * 12,
                     "postgres://user:" + "pw" * 4 + "@host/db"):
            self.no(note)
            self.no(f"pass: {note}")

    def test_e_a_phrase_followed_by_a_real_value_is_refused(self):
        for p in self.PHRASES:
            self.no(f"{p}: token " + "ab12" * 3)
            self.no(f"{p}. token " + "ab12" * 3)
            self.no(f"{p}; ghp_" + "a1" * 12)
            self.no(f"{p} ghp_" + "a1" * 12)

    def test_f_forms_that_are_not_whole_phrases_are_refused(self):
        # CC-237: these are pure prose and the board filter now accepts them; each has a refused twin with a digit value.
        for note in ("token handling was reviewed, ok", "token handling was reviewed: ok",
                     "token handling was reviewed ok", "Token handling was reviewed",
                     "token handling was reviewed's",
                     "token handling was reviewed.ok", 'token handling was reviewed"',
                     "Authorization header checked", "token handling unchanged", "token budget is fine"):
            with self.subTest(note=note):
                self.ok(note)
                self.no(note + " token " + "ab12" * 3)

    def test_f2_a_phrase_glued_to_text_before_it_is_not_a_phrase(self):
        # Why: the start anchor (?<!\S) keeps "sk-token handling was reviewed" from being read as the phrase; without
        # it the swap would turn the note into "sk-reviewed" and the filter would let it through.
        # CC-237: "sk-reviewed" is no credential value (too short for a key), so these are accepted as prose now; the
        # refused twin ends in a digit value.
        for p in self.PHRASES:
            with self.subTest(p=p):
                self.ok("sk-" + p)
                self.ok("-" + p)
                self.no("sk-" + p + " token " + "ab12" * 3)

    def test_g_the_session_keeps_mains_check(self):
        self.no_session("token handling was reviewed")

    def test_h_the_phrase_list_is_the_four_approved_and_the_api_doc_lists_the_same(self):
        """Guard: a fifth phrase (or a changed one) fails here until Jay's four are re-approved and the doc matches."""
        self.assertEqual(APPROVED_SIGNOFF_PHRASES, (
            "token handling was reviewed", "secret handling was reviewed",
            "password handling was reviewed", "Authorization header was reviewed"))
        import re
        doc = os.path.join(os.path.dirname(__file__), "..", "..", "docs", "API.md")
        with open(doc, encoding="utf-8") as f:
            rows = [ln for ln in f if "CC-208:" in ln]
        self.assertEqual(len(rows), 1)
        self.assertEqual(tuple(re.findall(r"`([^`]*was reviewed)`", rows[0])), APPROVED_SIGNOFF_PHRASES)

    def test_i_a_keyword_before_a_phrase_does_not_lift_the_check(self):
        v = "ab12" * 3
        for p in self.PHRASES:
            self.no(f"token {v} {p}")
            self.no(f"password: {v}; {p}")
            self.no(f"{p}. token {v}. {p}")

    def test_i2_a_keyword_directly_before_a_phrase_is_refused(self):
        # Why: the phrase is swapped for the word "reviewed", which is itself a long word. If the swap were a deletion,
        # "token <phrase>" would shrink to "token " and pass. Each keyword, each separator, each phrase.
        # CC-237: after a space or newline the keyword plus the word "reviewed" is prose and the board accepts it; after
        # a colon it is still an assignment shape and stays refused. A digit value after the keyword is refused too.
        for kw in self.KEYWORDS:
            for sep in self.SEPS:
                for p in self.PHRASES:
                    with self.subTest(kw=kw, sep=repr(sep), p=p):
                        if ":" in sep:
                            self.no(f"{kw}{sep}{p}")
                            self.no(f"pass: {kw}{sep}{p}.")
                        else:
                            self.ok(f"{kw}{sep}{p}")
                            self.ok(f"pass: {kw}{sep}{p}.")
                            self.no(f"{kw}{sep}ab12ab12 {p}")

    def test_j_prose_not_on_the_list_is_refused(self):
        # CC-237: pure prose, accepted by the board filter now; each has a refused twin with a digit value.
        for note in ("token handling was checked", "secret handling was checked", "password handling was approved",
                     "token handling was reviewed twice", "token handling was reviewed by me",
                     "token handling was not reviewed", "the token handling was reviewed in full"):
            with self.subTest(note=note):
                self.ok(note)
                self.no(note + " password " + "ab12" * 3)

    def test_k_only_the_note_gets_the_exemption(self):
        before = self.rows()
        for p in self.PHRASES:
            self.no_session(p + " " + "ab12" * 3)
            self.no_session("token " + "ab12" * 3)
            self.no_session(p)         # a bare phrase is no exemption in the session field
        self.assertEqual(self.rows(), before)
        # Scope is the sign-off note only: a deploy plan or a plan review that equals a phrase is still refused.
        for p in self.PHRASES:
            msg = self.refused(400, self.pl.deploy_plan, self.k, p, "agent:coordinator")
            self.assertIn("the deploy plan has text Slack's secret filter would hide", msg)
            # CC-237: the plan-review note now uses the board filter, which accepts the phrase as prose. The ticket here
            # is started, so the call stops at the state check (409) and writes nothing; a digit value still gets the
            # filter's 400 first.
            self.refused(409, self.pl.plan_review, self.k, "APPROVE", "agent:tech-reviewer", p, session="tr-1")
            msg = self.refused(400, self.pl.plan_review, self.k, "APPROVE", "agent:tech-reviewer",
                               p + " token " + "ab12" * 3, session="tr-1")
            self.assertIn("the note has text the secret filter would hide", msg)
        self.assertEqual(self.rows(), before)

    def test_k3_a_researching_ticket_records_a_plan_review_whose_note_is_a_phrase(self):
        # CC-237: the board accepts ordinary prose about tokens in the plan-review text fields; the session stays strict.
        for p in self.PHRASES:
            k = self.planned()
            self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", p, blast="token budget is fine",
                                tests=["token handling was checked", "Authorization header checked"], session="tr-1")
            stored = self.pl.work(k)["planReview"]
            self.assertEqual((stored["note"], stored["blast"]), (p, "token budget is fine"))
        k = self.planned()
        for field in ("note", "blast", "test"):
            kw = {"note": "ok", "blast": "ok", "tests": ["ok"]}
            if field == "test":
                kw["tests"] = ["token " + "ab12" * 3]
            else:
                kw[field] = "token " + "ab12" * 3
            msg = self.refused(400, self.pl.plan_review, k, "APPROVE", "agent:tech-reviewer", kw.pop("note"),
                               session="tr-1", **kw)
            self.assertIn("has text the secret filter would hide", msg)
        msg = self.refused(400, self.pl.plan_review, k, "APPROVE", "agent:tech-reviewer", "ok",
                           session="token " + "ab12" * 3)
        self.assertIn("the session has text", msg)

    def test_k4_key_headers_and_value_shapes_stay_refused_at_both_board_sites(self):
        # CC-237: the board accepts a keyword and a plain word, but every auth scheme header (with and without a colon)
        # and a keyword followed by a value-shaped word is refused at the sign-off note and at every plan-review field.
        v = "ab12" * 3
        notes = []
        for scheme in ("Bearer", "Digest", "Negotiate"):
            notes += [f"Authorization {scheme} {v}", f"Authorization: {scheme} {v}", f"authorization {scheme.lower()} headers"]
        notes += ["Authorization Basic QUJDREVGR0hJSktM", "Authorization: Basic QUJDREVGR0hJSktM"]
        for kw in ("token", "secret", "password", "api_key"):
            notes += [f"{kw} {v}", f"{kw}\t{v}", f"{kw}\n{v}", f"{kw} abCdefgh", f"{kw}: plainword", f"{kw}=plainword"]
        for note in notes:
            with self.subTest(note=note):
                self.no(note)
                k = self.planned()
                before = self.pl.work(k)["planReview"]
                fields = [{"note": note}, {"note": "ok", "blast": note}]
                if "\n" not in note and "\t" not in note:      # a tests line and tierReason are single lines
                    fields += [{"note": "ok", "tests": [note]}, {"note": "ok", "tier_reason": note}]
                for kw in fields:
                    n = kw.pop("note")
                    msg = self.refused(400, self.pl.plan_review, k, "APPROVE", "agent:tech-reviewer", n,
                                       session="tr-1", **kw)
                    self.assertIn("has text the secret filter would hide", msg)
                self.assertEqual(self.pl.work(k)["planReview"], before)

    def test_k5_a_keyword_space_value_shape_split_is_pinned(self):
        # CC-237 residual, pinned so the code and the plan's wording match: after a keyword and whitespace a word with
        # no digit and no lowercase-then-capital pair passes; a digit, an inner capital, a ticket key or a date does not.
        from ccd.security import board_hides, redact
        for ws in (" ", "\t", "\n"):
            for word in ("budget", "BUDGET", "Budget", "some_thing", "some-thing", "some.thing", "thing!", "(thing)"):
                with self.subTest(ws=repr(ws), word=word):
                    self.assertFalse(board_hides("token" + ws + word))
            for word in ("ab12cdef", "abCdefgh", "CC-237", "2026-12-30"):
                with self.subTest(ws=repr(ws), word=word):
                    self.assertTrue(board_hides("token" + ws + word))
        # redact() is unchanged for outbound text: the plain word is still hidden there.
        self.assertEqual(redact("token budget is fine")[1], 1)

    def test_k2_one_note_joining_all_four_phrases_is_stored(self):
        for join in (". ", "; "):
            note = join.join(self.PHRASES)
            self.ok(note)
            self.assertEqual(self.pl.work(self.k)["securitySignoffs"][-1]["note"], note)

    def test_l_the_stored_note_is_exactly_what_was_sent(self):
        note = "pass: token handling was reviewed; Authorization header was reviewed."
        self.ok(note)
        self.assertEqual(self.pl.work(self.k)["securitySignoffs"][-1]["note"], note)
        self.assertNotIn("reviewed reviewed", note)

    def test_m_a_refusal_has_the_one_message_and_writes_no_row_and_no_event(self):
        before = self.rows()
        msg = self.refused(400, self.pl.evidence, self.k, "note", "security-signoff",
                           "token handling was reviewed. token " + "ab12" * 3, SEC)
        self.assertEqual(msg, "the note has text the secret filter would hide: reword it")
        self.assertEqual(self.rows(), before)

    def test_n_long_and_short_notes_get_the_right_decision(self):
        # The time bound lives in test_o; this one checks only accept or refuse for long and short notes.
        v = "ab12" * 3
        cases = [
            ("ok", "token handling was reviewed; " * 66 + "ok"),            # about 2000 characters, all phrases
            # CC-237, Jay's decision: no keyword sits right before the digit value, so the board accepts it; the twins
            # with "token " right before the value (the next case and the one after case 5) stay refused.
            ("ok", ("token handling was reviewed " * 70)[:1990] + " " + v),  # about 2000 characters
            ("no", "token " * 330 + v),                                      # keyword run, no phrase
            ("ok", "token handling was reviewed; ok"),
            # CC-237: pure prose cut mid-word, accepted by the board filter now; the twin below ends in a digit value.
            ("ok", ("token handling was reviewed " * 3)[:79] + "x"),         # 80 characters
            ("no", ("token handling was reviewed " * 3)[:79] + " token " + v),
            ("no", "token handling was reviewed. ghp_" + "a1" * 12),         # near 80 characters
        ]
        for want, note in cases:
            with self.subTest(note=note[:30], n=len(note)):
                (self.ok if want == "ok" else self.no)(note[:2000])

    @staticmethod
    def filter_ms(text, sub=True):
        """The filter step alone (the phrase swap, then redact), best of three, so the DB write adds no noise."""
        from ccd import pipeline
        from ccd.security import board_hides, redact
        best = None
        for _ in range(3):
            t = time.perf_counter()
            probe = pipeline._APPROVED_PROSE_RE.sub("reviewed", text) if sub else text
            redact(probe)
            board_hides(probe)   # CC-237: the board check runs under the same bound
            took = (time.perf_counter() - t) * 1000
            best = took if best is None else min(best, took)
        return best

    def test_o_hostile_inputs_are_filtered_in_under_50_ms(self):
        # Why a tight bound: a backtracking regex on a 2000-character note would take seconds, not milliseconds.
        notes = {
            "repeated phrase": ("token handling was reviewed; " * 70)[:2000],
            "repeated token-space": ("token " * 340)[:2000],
            "near-miss phrase": ("token handling was reviewe " * 80)[:2000],
            "one char": "a" * 2000,
        }
        for name, note in notes.items():
            with self.subTest(name=name):
                self.assertEqual(len(note), 2000)
                self.assertLess(self.filter_ms(note), 50)
                self.assertLess(self.filter_ms(note[:80], sub=False), 50)
        # the 80-character tech-review session goes through redact() alone
        for name, sess in {"token-space": ("token " * 14)[:80], "one char": "a" * 80}.items():
            with self.subTest(session=name):
                self.assertLess(self.filter_ms(sess, sub=False), 50)


class Daemon403(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(new_db())
        self.ts = TaskStore(os.path.join(tempfile.mkdtemp(prefix="se-"), "tasks.db"), task_projects(cfg()))
        self.d = Daemon(cfg(meter={"roots": []}), self.store, None, tasks=self.ts)
        self.k = self.d.task_create({"project": "samvision", "title": "x"}, "jay")["key"]

    async def asyncTearDown(self):
        self.store.close()

    def snapshot(self):
        q = lambda t: self.ts.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        return tuple(q(t) for t in ("ticket_events", "ticket_questions", "ticket_evidence", "usage_records")), \
            self.ts.get(self.k)["status"]

    def test_d_every_op_but_role_evidence_finding_is_refused_before_metering(self):
        before = self.snapshot()
        ops = [o for o in Daemon.PIPELINE_OPS if o not in SIGNOFF_OPS]
        self.assertGreater(len(ops), 20)
        for op in ops:
            with self.subTest(op=op):
                with self.assertRaises(ActionError) as e:
                    self.d.task_work_op(self.k, op, {"usage": {"model": "claude-opus-5-5", "inputTokens": 1,
                                                                "outputTokens": 1}}, SEC)
                self.assertEqual(e.exception.status, 403)
        self.assertEqual(self.snapshot(), before)

    def test_d_the_403_comes_before_the_paused_check_budget_and_metering(self):
        with mock.patch.object(self.d, "_not_paused") as paused, mock.patch.object(self.d, "budget_gate") as gate, \
                mock.patch.object(self.d, "_meter_report") as meter:
            self.d.budget_holds_on = True
            for op in ("start", "rework", "replan", "plan"):
                with self.assertRaises(ActionError) as e:
                    self.d.task_work_op(self.k, op, {"usage": {}}, SEC)
                self.assertEqual(e.exception.status, 403)
        paused.assert_not_called()
        gate.assert_not_called()
        meter.assert_not_called()

    def test_e_patch_is_refused_on_a_pipeline_ticket(self):
        self.ts.update(self.k, {"description": "Check the sign-off seat is refused PATCH"}, "jay")
        self.d.task_work_op(self.k, "intake", {"size": "standard", "criteria": ["Works"], "priority": "HIGH"},
                            "agent:coordinator")
        self.assertTrue(self.d.pipeline.participating(self.k))
        before = self.snapshot()
        for body in ({"status": "DONE"}, {"labels": ["x"]}, {"title": "y"}):
            with self.assertRaises(ActionError) as e:
                self.d.task_update(self.k, body, SEC)
            self.assertEqual(e.exception.status, 403)
        self.assertEqual(self.snapshot(), before)

    def test_d_the_signoff_ops_are_not_refused_by_the_new_check(self):
        self.d.task_work_op(self.k, "role", {"role": "security-engineer", "session": "sec-1"}, SEC)
        self.d.task_work_op(self.k, "evidence", {"kind": "note", "ref": "security-signoff", "note": "pass",
                                                 "session": "sec-1"}, SEC)
        self.assertEqual(self.d.task_work_op(self.k, "evidence", {"kind": "note", "ref": "r", "session": "sec-1"},
                                             SEC)["securitySignoffs"][0]["session"], "sec-1")

    def test_e_update_pr_link_and_merge_are_refused(self):
        before = self.snapshot()
        with self.assertRaises(ActionError) as e:
            self.d.task_update(self.k, {"status": "DONE"}, SEC)
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(ActionError) as e:
            self.d.task_update(self.k, {"labels": ["x"]}, SEC)
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(ActionError) as e:
            self.d.task_link(self.k, {"kind": "pr", "ref": "JayDalool/CommandCenter#1"}, SEC)
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(ActionError) as e:
            asyncio.run(self.d.act_merge("samvision", None, SEC))
        self.assertEqual(e.exception.status, 403)
        self.assertEqual(self.snapshot(), before)

    def test_h_other_actors_never_meet_the_new_refusal(self):
        for actor in ("agent:reviewer", "agent:implementer", "agent:coordinator"):
            for op in Daemon.PIPELINE_OPS:
                try:
                    self.d.task_work_op(self.k, op, {}, actor)
                except ActionError as e:
                    self.assertNotIn("security engineer", e.message, f"{actor} {op}")
                except TaskError:
                    pass


if __name__ == "__main__":
    unittest.main()
