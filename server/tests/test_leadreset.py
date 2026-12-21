"""CC-077: alert-only lead reset (ccd/leadreset.py). ccd saves "reset due" and tells Jay once; it never types into a
pane. Every test drives the real tick over a fake herdr with a temporary home for the lead's transcripts."""
import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from ccd import config, leadreset, notify, sources
from ccd.leadreset import LeadReset, SESSION_RE, context_tokens, transcript_active

from .test_api import ApiBase
from .test_notify import JAY, FakeSlack, at

SID = "ae9345c7-8e20-474f-9d2a-de7c3828a8dc"      # the samvision lead in tests/fixtures/snapshot_named.json
NEW_SID = "11111111-2222-3333-4444-555555555555"
ROOT = "/srv/server/apps/samvisionai"
SLUG = "-srv-server-apps-samvisionai"
CANARY = "CANARY-private-health-note-7731"
EMPTY = "assistant text\n╭" + "─" * 20 + "╮\n│ > " + " " * 16 + "│\n╰" + "─" * 20 + "╯"
DRAFT = "assistant text\n╭" + "─" * 20 + "╮\n│ > half a thought   │\n╰" + "─" * 20 + "╯"
TRY = "assistant text\n╭" + "─" * 20 + "╮\n│ > Try \"fix the tests\"  │\n╰" + "─" * 20 + "╯"
HOUR = 3600


def usage_line(tokens, sidechain=False, text=CANARY):
    return json.dumps({"type": "assistant", "isSidechain": sidechain, "message": {
        "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": tokens, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}})


class Base(ApiBase):
    def equip(self, daemon):
        daemon.cfg["lead_reset_alerts"] = True
        self.home = tempfile.mkdtemp(prefix="lr-home-")
        daemon.leadreset.home = self.home
        self.fake.tails["wE:p2"] = EMPTY

    # ---- helpers ----
    def pl(self):
        return self.daemon.pipeline

    def sync(self):
        self.client.portal.call(self.daemon.resync, "test")

    def tick(self, now):
        self.client.portal.call(self.daemon.reset_tick, now)

    def baseline(self):
        """The first tick with the flag on: tickets done before it never count."""
        self.t0 = time.time()
        self.tick(self.t0)
        return self.t0

    def done(self, n, closing=True, evidence=True):
        k = self.tickets.create("samvision", f"ticket {n}", number=n, status="IN_PROGRESS")[0]["key"]
        self.tickets.update(k, {"status": "DONE"}, "jay")
        if closing:
            self.pl().close(k, "closing note", "agent:coordinator")
        if evidence:
            self.pl().evidence(k, "note", "tests ran", "ok", "agent:coordinator")
        return k

    def events(self, key, kind=None):
        tid = self.tickets._id_of(key)
        return [r for r in self.tickets.db.execute(
            "SELECT kind, data FROM ticket_events WHERE ticket_id=? AND kind LIKE 'lead.reset_%' ORDER BY id", (tid,))
            if kind is None or r[0] == f"lead.reset_{kind}"]

    def needs(self):
        return [n for n in self.daemon.state()["needs"] if n["kind"] in ("reset", "reset_blocked")]

    def transcript(self, sid, lines, age=2 * HOUR):
        d = os.path.join(self.home, ".claude", "projects", SLUG)
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, f"{sid}.jsonl")
        with open(p, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.utime(p, (time.time() - age, time.time() - age))     # old: written long ago, so the lead is not "running"
        return p

    def lead(self):
        proj = self.daemon._project("samvision")
        return proj, self.daemon.leadreset._lead(proj, list(self.daemon.panes))

    def guards(self, prev=None, now=None):
        proj, lead = self.lead()
        now = now or time.time()
        prev = (lead["seq"], now - 120) if prev is None else prev
        return self.client.portal.call(self.daemon.leadreset._session_guards, proj, lead, prev, now,
                                       list(self.daemon.panes))

    def prompts(self):
        return [m for m, _p in self.fake.calls if m in ("agent.prompt", "pane.send_text", "pane.send_keys")]

    def notifier(self, slack):
        """A notifier over the real daemon and store, with a fake Slack: what a (re)started ccd would build."""
        n = notify.Notifier(self.daemon, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=slack,
                            ntfy=lambda *a, **k: None, clock=lambda: at(12),
                            env_path=os.path.join(tempfile.mkdtemp(), "none.env"))
        n.update_settings({"slack": True})
        return n

    def check(self, n):
        self.client.portal.call(n.check_needs)


class OffByDefault(Base):
    def equip(self, daemon):
        super().equip(daemon)
        daemon.cfg["lead_reset_alerts"] = False

    def test_off_means_no_events_no_kv_no_pane_read_no_transcript_no_needs(self):
        with mock.patch("ccd.leadreset.context_tokens") as ct, mock.patch("ccd.leadreset.transcript_active") as ta:
            self.tick(time.time())
            self.done(1)
            self.tick(time.time() + 600)
            self.assertFalse(ct.called or ta.called)
        self.assertEqual(self.events("SV-001"), [])
        self.assertEqual([k for k in ("leadreset:baseline:samvision", "leadreset:size:samvision")
                          if self.store.get(k)[1] is not None], [])
        self.assertFalse([m for m, _p in self.fake.calls if m == "agent.read"])
        self.assertEqual(self.needs(), [])


class StrictFlag(Base):
    """CC-177: the alert flag fails closed. bool("false") is True, so a hand-edited config.json with a string
    must not switch alerts on; same rule as budget_holds and auto_merge (daemon.py)."""

    def test_default_is_off(self):
        self.assertIs(config.DEFAULTS["lead_reset_alerts"], False)

    def test_enabled_only_for_json_true(self):
        lr = self.daemon.leadreset
        for value in ("false", "true", "0", 1, None):
            with self.subTest(value=value):
                self.daemon.cfg["lead_reset_alerts"] = value
                self.assertIs(lr.enabled(), False)
        self.daemon.cfg.pop("lead_reset_alerts")
        self.assertIs(lr.enabled(), False)
        self.daemon.cfg["lead_reset_alerts"] = True
        self.assertIs(lr.enabled(), True)

    def test_string_false_and_missing_key_tick_does_nothing(self):
        for setter in (lambda c: c.__setitem__("lead_reset_alerts", "false"), lambda c: c.pop("lead_reset_alerts")):
            setter(self.daemon.cfg)
            with mock.patch("ccd.leadreset.context_tokens") as ct, mock.patch("ccd.leadreset.transcript_active") as ta:
                self.tick(time.time())
                self.done(1 if "lead_reset_alerts" in self.daemon.cfg else 2)
                self.tick(time.time() + 600)
                self.assertFalse(ct.called or ta.called)
            self.assertEqual(self.needs(), [])
            self.assertIsNone(self.store.get("leadreset:baseline:samvision")[1])


class TicketTrigger(Base):
    def test_all_guards_pass_gives_one_due_one_item_and_nothing_typed(self):                 # c9, c12
        self.baseline()
        k = self.done(1)
        self.tick(self.t0 + 100)
        self.assertEqual([e[0] for e in self.events(k)], ["lead.reset_due"])
        items = self.needs()
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]["kind"], items[0]["ref"]), ("reset", k))
        self.assertIn("type /clear in its pane while it is idle with an empty input line", items[0]["text"])
        self.tick(self.t0 + 200)
        self.client.portal.call(self._both, self.t0 + 300)
        self.assertEqual(len(self.events(k, "due")), 1)
        self.assertEqual(len(self.needs()), 1)
        self.assertEqual(self.prompts(), [])                                  # c9: no agent.prompt, send_text or send_keys
        self.assertNotIn("pane.input", [e["kind"] for e in self.daemon.store.recent(limit=200)] if hasattr(
            self.daemon.store, "recent") else [])
        due = json.loads(self.events(k, "due")[0][1])
        self.assertEqual(due["sessionId"], SID)

    async def _both(self, now):
        await asyncio.gather(self.daemon.reset_tick(now), self.daemon.reset_tick(now))

    def test_a_due_reset_changes_nothing_but_updated_at(self):
        self.baseline()
        k = self.done(1)
        before = self.pl().work(k)
        self.tick(self.t0 + 100)
        after = self.pl().work(k)
        self.assertEqual(len(self.events(k, "due")), 1)
        for f in ("status", "stage", "confirmed", "merge", "verification", "closing", "gate", "review"):
            self.assertEqual(before[f], after[f], f)

    def test_before_the_flag_was_on_does_not_count(self):
        k = self.done(1)
        self.baseline()
        self.tick(self.t0 + 100)
        self.assertEqual(self.events(k), [])
        self.assertEqual(self.needs(), [])

    def test_no_pane_read_unless_a_trigger_is_pending(self):
        self.baseline()
        self.tick(self.t0 + 100)
        self.assertFalse([m for m, _p in self.fake.calls if m == "agent.read"])
        self.done(1)
        self.tick(self.t0 + 200)
        self.assertTrue([m for m, _p in self.fake.calls if m == "agent.read"])

    def test_each_missing_note_blocks_and_is_named_after_four_hours(self):                    # c8, c6
        for kw, name in (({"closing": False}, "no closing note on SV-001"),
                         ({"evidence": False}, "no evidence or link on SV-001")):
            with self.subTest(name):
                self.setUp_again()
                self.baseline()
                k = self.done(1, **kw)
                self.tick(self.t0 + 100)
                self.assertEqual(self.events(k), [])                          # nothing due, not yet 4 h
                self.assertEqual(self.needs(), [])
                self.tick(self.t0 + 4 * HOUR - 60)                            # c6: none at 3 h 59 min
                self.assertEqual(self.events(k), [])
                self.assertEqual(self.needs(), [])
                self.tick(self.t0 + 4 * HOUR + 600)
                blocked = self.events(k, "blocked")
                self.assertEqual(len(blocked), 1)
                self.assertIn(name, json.loads(blocked[0][1])["guards"])
                self.assertEqual(self.needs()[0]["kind"], "reset_blocked")
                self.assertIn(name, self.needs()[0]["text"])
                lr = self.pl().work(k)["leadReset"]                           # c7: the lead sees it in `work KEY`
                self.assertEqual((lr["state"], name in lr["guards"]), ("blocked", True))
                self.tick(self.t0 + 5 * HOUR)
                self.assertEqual(len(self.events(k, "blocked")), 1)

    def setUp_again(self):
        self.tearDown()
        self.setUp()

    def test_a_lead_note_on_each_held_ticket_is_required(self):                               # c8
        self.baseline()
        k = self.done(1)
        held = self.tickets.create("samvision", "held", number=2, status="IN_PROGRESS")[0]["key"]
        t = self.tickets.get(held)
        fl = {"holder": {"seat": "lead", "since": time.time() - 10}}
        with mock.patch.object(self.pl(), "in_flight", return_value=[(dict(t, id=self.tickets._id_of(held)), {}, fl, [])]):
            self.assertEqual(leadreset.ticket_guards(self.pl(), k), [f"no lead note on {held}"])
            self.pl().evidence(held, "note", "saved state", "ok", "agent:coordinator")
            self.assertEqual(leadreset.ticket_guards(self.pl(), k), [])
            # a note written before the lead took the ticket does not count
            fl["holder"]["since"] = time.time() + 60
            self.assertEqual(leadreset.ticket_guards(self.pl(), k), [f"no lead note on {held}"])

    def test_newer_done_supersedes_and_a_new_session_clears(self):                            # c12
        self.baseline()
        a = self.done(1)
        self.tick(self.t0 + 100)
        self.assertEqual(len(self.events(a, "due")), 1)
        b = self.done(2)
        self.tick(self.t0 + 200)
        self.assertEqual([e[0] for e in self.events(a)], ["lead.reset_due", "lead.reset_superseded"])
        self.assertEqual(len(self.events(b, "due")), 1)
        self.assertEqual([n["ref"] for n in self.needs()], [b])
        self.fake.agent("wE:p2")["agent_session"]["value"] = NEW_SID           # the lead started a new session
        self.sync()
        self.tick(self.t0 + 300)
        self.assertEqual([e[0] for e in self.events(b)], ["lead.reset_due", "lead.reset_cleared"])
        self.assertEqual(self.needs(), [])

    def test_a_second_closing_note_does_not_alert_again(self):                                # c12
        self.baseline()
        k = self.done(1)
        self.tick(self.t0 + 100)
        self.pl().close(k, "closing note again", "agent:coordinator")
        self.tick(self.t0 + 200)
        self.assertEqual(len(self.events(k, "due")), 1)
        self.assertFalse(self.pl().lead_reset(k, "due", {"sessionId": SID}))

    def test_due_survives_a_restart_and_is_not_repeated(self):                                # c11
        slack = FakeSlack()
        n = self.notifier(slack)
        self.check(n)                                                            # the notifier's own baseline
        self.baseline()
        k = self.done(1)
        self.tick(self.t0 + 100)
        self.check(n)
        self.assertEqual(len(slack.posts), 1)                                     # the one DM
        self.assertIn("Lead reset due", slack.posts[0]["text"])
        first = self.needs()
        self.daemon.leadreset = LeadReset(self.daemon, home=self.home)           # what a new process starts with
        self.check(self.notifier(slack))                                         # no tick in between: saved records only
        self.assertEqual(self.needs(), first)
        self.assertEqual(len(slack.posts), 1)                                     # still one DM, no second
        self.tick(self.t0 + 400)
        self.check(self.notifier(slack))
        self.assertEqual(len(self.events(k, "due")), 1)
        self.assertEqual(len(slack.posts), 1)

    def test_paused_project_and_night_shift_are_skipped(self):
        self.baseline()
        self.done(1)
        with mock.patch("ccd.registry.paused", return_value="paused by Jay"):
            self.tick(self.t0 + 100)
            self.assertEqual(self.needs(), [])
        self.daemon.night = mock.Mock()
        self.daemon.night.active.return_value = True
        self.tick(self.t0 + 200)
        self.assertEqual(self.events("SV-001"), [])
        self.daemon.night = None

    def test_daemon_event_is_not_a_slack_thread_line_or_pipeline_record(self):
        self.baseline()
        self.done(1)
        self.tick(self.t0 + 100)
        kinds = {e["kind"] for e in self.get("/api/activity?limit=100").json()["events"]}
        self.assertIn("lead.reset", kinds)
        self.assertNotIn("task.pipeline", {e["kind"] for e in self.get("/api/activity?limit=100").json()["events"]
                                           if "lead reset" in (e.get("text") or "")})

    def test_the_pane_text_and_transcript_never_leave(self):                                  # leaks
        self.fake.tails["wE:p2"] = EMPTY + "\n" + CANARY
        self.transcript(SID, [usage_line(300000)])
        self.baseline()
        k = self.done(1)
        self.tick(self.t0 + 100)
        blob = json.dumps(self.daemon.state()) + json.dumps(self.get("/api/activity?limit=500").json())
        blob += json.dumps(self.store.get("leadreset:size:samvision")) + json.dumps(self.events(k))
        blob += json.dumps(self.pl().work(k), default=str)
        self.assertNotIn(CANARY, blob)

    def test_the_lead_not_identified_blocks(self):
        self.fake.remove_agent("wE:p2")
        self.sync()
        self.baseline()
        k = self.done(1)
        self.tick(self.t0 + 100)
        self.assertEqual(self.events(k), [])
        self.tick(self.t0 + 4 * HOUR + 600)
        self.assertIn("lead not identified", json.loads(self.events(k, "blocked")[0][1])["guards"])


class SessionGuards(Base):
    def test_a_quiet_idle_lead_with_an_empty_box_has_no_guard(self):
        self.assertEqual(self.guards(), [])

    def test_a_missing_state_change_seq_is_not_quiet(self):
        # Fail closed: both sides None must not read as "unchanged".
        proj, lead = self.lead()
        now = time.time()
        blind = dict(lead, seq=None)
        got = self.client.portal.call(self.daemon.leadreset._session_guards, proj, blind, (None, now - 120), now,
                                      list(self.daemon.panes))
        self.assertEqual(got, ["lead is not quiet"])

    def test_busy_lead(self):
        self.fake.set_status("wE:p2", "working")
        self.sync()
        self.assertEqual(self.guards(), ["lead is busy"])

    def test_not_quiet_when_state_change_seq_moved_or_the_ticks_are_close(self):
        _proj, lead = self.lead()
        now = time.time()
        self.assertEqual(self.guards(prev=(lead["seq"] - 1, now - 120), now=now), ["lead is not quiet"])
        self.assertEqual(self.guards(prev=(lead["seq"], now - 30), now=now), ["lead is not quiet"])
        self.assertEqual(self.guards(prev=None, now=now), [])
        proj = self.daemon._project("samvision")
        self.assertEqual(self.client.portal.call(self.daemon.leadreset._session_guards, proj, lead, None, now,
                                                 list(self.daemon.panes)), ["lead is not quiet"])

    def test_draft_unreadable_and_suggestion_lines_all_block_but_an_empty_box_does_not(self):
        for text, blocked in ((DRAFT, True), (TRY, True), ("no prompt at all", True), (EMPTY, False)):
            with self.subTest(text[-30:]):
                self.fake.tails["wE:p2"] = text
                self.assertEqual(self.guards(), ["draft or unreadable input line"] if blocked else [])

    def test_a_named_lead_box_blocks_unless_named_lead_reminders_is_exactly_true(self):
        """CC-176: default off; "true" and 1 stay off (strict `is True`), like lead_reset_alerts."""
        from ccd import config
        self.assertIs(config.DEFAULTS["named_lead_reminders"], False)
        self.fake.tails["wE:p2"] = "done\n" + "─" * 20 + " samvision ─\n❯ \n" + "─" * 30
        for value in (None, False, "true", 1):
            with self.subTest(value=value):
                self.daemon.cfg["named_lead_reminders"] = value
                self.assertEqual(self.guards(), ["draft or unreadable input line"])
        self.daemon.cfg["named_lead_reminders"] = True
        self.assertEqual(self.guards(), [])

    def test_messages_waiting(self):
        from ccd import chat as chat_mod
        base = tempfile.mkdtemp(prefix="lr-chat-")
        self.daemon.chat = chat_mod.Chat(os.path.join(base, "chat.db"), os.path.join(base, "files"), 1 << 20)
        self.daemon.chat.add("samvision", "jay", "jay", "hello lead")
        self.assertEqual(self.guards(), ["Messages waiting"])

    def test_seat_panes_idle_do_not_block_working_or_blocked_do(self):
        self.fake.add_agent("wE:p9", ROOT + "/.claude/worktrees/SV-001", name="sv-001", status="idle")
        self.sync()
        self.assertEqual(self.guards(), [])
        for status in ("working", "blocked"):
            self.fake.set_status("wE:p9", status)
            self.sync()
            self.assertEqual(self.guards(), ["a seat or subagent is running"], status)
        # named after a ticket, working somewhere else entirely
        self.fake.pane("wE:p9")["cwd"] = self.fake.agent("wE:p9")["cwd"] = "/home/jay/elsewhere"
        self.fake.pane("wE:p9")["foreground_cwd"] = self.fake.agent("wE:p9")["foreground_cwd"] = "/home/jay/elsewhere"
        self.sync()
        self.assertEqual(self.guards(), ["a seat or subagent is running"])
        self.fake.agent("wE:p9")["name"] = "other"
        self.sync()
        self.assertEqual(self.guards(), [])

    def test_a_fresh_transcript_or_subagent_file_blocks_and_old_ones_do_not(self):
        p = self.transcript(SID, [usage_line(10)], age=2 * HOUR)
        self.assertEqual(self.guards(), [])
        os.utime(p, None)
        self.assertEqual(self.guards(), ["a seat or subagent is running"])
        self.transcript(SID, [usage_line(10)], age=2 * HOUR)
        sub = os.path.join(os.path.dirname(p), SID, "subagents")
        os.makedirs(sub)
        s = os.path.join(sub, "agent-1.jsonl")
        open(s, "w").write("{}\n")
        os.utime(s, (time.time() - 2 * HOUR,) * 2)
        self.assertEqual(self.guards(), [])
        os.utime(s, None)
        self.assertEqual(self.guards(), ["a seat or subagent is running"])

    def test_a_failed_stat_or_a_symlinked_subagents_folder_counts_as_running(self):
        p = self.transcript(SID, [usage_line(10)])
        elsewhere = tempfile.mkdtemp(prefix="lr-else-")
        os.makedirs(os.path.join(os.path.dirname(p), SID))
        os.symlink(elsewhere, os.path.join(os.path.dirname(p), SID, "subagents"))
        self.assertEqual(self.guards(), ["a seat or subagent is running"])
        with mock.patch("os.stat", side_effect=PermissionError):
            self.assertTrue(transcript_active(SID, [ROOT], self.home, time.time()))


class SizeTrigger(Base):
    def test_over_the_threshold_gives_one_due_per_session_and_clears_on_a_new_one(self):      # c13
        self.transcript(SID, [usage_line(10), usage_line(250000)])
        self.baseline()
        self.tick(self.t0 + 100)
        rec = self.store.get("leadreset:size:samvision")[0]
        self.assertEqual((rec["state"], rec["sessionId"], rec["tokens"]), ("due", SID, 250000))
        items = self.needs()
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]["kind"], items[0]["ref"]), ("reset", "size:" + SID[:8]))
        self.assertIn("context 250k tokens", items[0]["text"])
        self.tick(self.t0 + 200)
        self.assertEqual(len(self.needs()), 1)
        self.assertEqual(self.store.get("leadreset:size:samvision")[0]["since"], rec["since"])  # same session: nothing again
        # no ticket event, no Messages, nothing typed
        self.assertEqual(self.prompts(), [])
        self.assertEqual(self.tickets.db.execute("SELECT COUNT(*) FROM ticket_events WHERE kind LIKE 'lead.reset_%'")
                         .fetchone()[0], 0)
        self.fake.agent("wE:p2")["agent_session"]["value"] = NEW_SID
        self.sync()
        self.tick(self.t0 + 300)
        self.assertEqual(self.store.get("leadreset:size:samvision")[0]["state"], "cleared")
        self.assertEqual(self.needs(), [])

    def test_size_due_survives_a_restart_with_no_second_dm(self):                              # c11/c12
        self.transcript(SID, [usage_line(250000)])
        slack = FakeSlack()
        n = self.notifier(slack)
        self.check(n)
        self.baseline()
        self.tick(self.t0 + 100)
        self.check(n)
        self.assertEqual(len(slack.posts), 1)
        self.assertIn("context 250k tokens", slack.posts[0]["text"])
        first = self.needs()
        self.assertEqual(len(first), 1)
        self.daemon.leadreset = LeadReset(self.daemon, home=self.home)
        self.assertEqual(self.needs(), first)                                    # saved records only: the item survives
        self.check(self.notifier(slack))                                         # a new process, no tick yet
        self.assertEqual(len(slack.posts), 1)
        self.tick(self.t0 + 400)                                                 # the new process's first ticks
        self.check(self.notifier(slack))
        self.assertEqual(self.needs(), first)
        self.assertEqual(len(slack.posts), 1)                                    # still one DM

    def test_the_threshold_is_the_configured_one(self):
        self.transcript(SID, [usage_line(150000)])
        self.baseline()
        self.tick(self.t0 + 100)
        self.assertEqual(self.needs(), [])                                      # 150k < the 200k default
        self.daemon.cfg["lead_context_reset_tokens"] = 100000
        self.tick(self.t0 + 200)
        self.assertEqual(len(self.needs()), 1)

    def test_over_with_a_guard_blocking_for_four_hours_is_blocked_once(self):                 # c13 + c6
        self.fake.tails["wE:p2"] = DRAFT
        self.transcript(SID, [usage_line(250000)])
        self.baseline()
        self.tick(self.t0 + 100)
        self.assertEqual(self.needs(), [])
        self.assertEqual(self.store.get("leadreset:size:samvision")[0]["state"], "over")
        self.tick(self.t0 + 4 * HOUR - 60)                                   # c6 (over since the baseline tick at t0): none at 3 h 59 min
        self.assertEqual(self.store.get("leadreset:size:samvision")[0]["state"], "over")
        self.assertEqual(self.needs(), [])
        self.tick(self.t0 + 100 + 4 * HOUR + 60)
        self.assertEqual(self.store.get("leadreset:size:samvision")[0]["state"], "blocked")
        n = self.needs()
        self.assertEqual((n[0]["kind"], "draft or unreadable input line" in n[0]["text"]), ("reset_blocked", True))
        self.fake.tails["wE:p2"] = EMPTY                                           # the guard clears: now it is due
        self.tick(self.t0 + 100 + 4 * HOUR + 200)
        self.assertEqual(self.needs()[0]["kind"], "reset")


class Transcripts(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lr-home-")
        self.dir = os.path.join(self.home, ".claude", "projects", SLUG)
        os.makedirs(self.dir)

    def write(self, lines, sid=SID):
        p = os.path.join(self.dir, f"{sid}.jsonl")
        with open(p, "w") as f:
            f.write("\n".join(lines) + "\n")
        return p

    def tokens(self, sid=SID):
        return context_tokens(sid, [ROOT], self.home)

    def test_session_ids_that_could_build_a_path_are_refused(self):
        for bad in ("../x", SID + "/..", "a/b", "", None, 5, "not-a-uuid"):
            self.assertFalse(SESSION_RE.match(bad) if isinstance(bad, str) else False)
            self.assertIsNone(context_tokens(bad, [ROOT], self.home))
        self.assertTrue(SESSION_RE.match(SID))

    def test_sums_the_newest_main_thread_usage_and_skips_sidechains(self):
        self.write([usage_line(5), usage_line(100), usage_line(999999, sidechain=True)])
        self.assertEqual(self.tokens(), 100)
        self.write([json.dumps({"type": "assistant", "message": {"usage": {
            "input_tokens": 1, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 300}}})])
        self.assertEqual(self.tokens(), 321)

    def test_malformed_bool_or_negative_counts_are_none(self):
        for bad in (True, -1, "9", 1.5, None, 10 ** 12):
            self.write([json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": bad}}})])
            self.assertIsNone(self.tokens(), bad)
        self.write(["not json", "{}", json.dumps({"type": "assistant", "message": {"content": "x"}})])
        self.assertIsNone(self.tokens())

    def test_only_the_last_256_kib_is_read_and_the_cut_first_line_is_dropped(self):
        big = json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 7}, "pad": "x" * 300000}})
        self.write([usage_line(5), big])
        # the newest line is bigger than the tail and cut in half: it is dropped, and the older line is out of reach
        self.assertIsNone(self.tokens())
        self.write([big, usage_line(42)])
        self.assertEqual(self.tokens(), 42)

    def test_a_symlinked_file_slug_folder_or_projects_folder_is_refused(self):
        real = self.write([usage_line(100)], sid=NEW_SID)
        os.symlink(real, os.path.join(self.dir, f"{SID}.jsonl"))
        self.assertIsNone(self.tokens())
        other = tempfile.mkdtemp(prefix="lr-other-")
        with open(os.path.join(other, f"{SID}.jsonl"), "w") as f:
            f.write(usage_line(100) + "\n")
        os.rename(self.dir, self.dir + ".real")
        os.symlink(other, self.dir)
        self.assertIsNone(self.tokens())
        os.unlink(self.dir)
        os.rename(self.dir + ".real", self.dir)
        projects = os.path.join(self.home, ".claude", "projects")
        os.rename(projects, projects + ".real")
        os.symlink(projects + ".real", projects)
        self.assertIsNone(self.tokens())
        self.assertTrue(transcript_active(SID, [ROOT], self.home, time.time()))   # fails closed

class OffTheLoop(Base):
    def test_the_transcript_reads_run_off_the_event_loop(self):
        """reset_tick must hand both transcript reads to a thread: they open and read files."""
        self.transcript(SID, [usage_line(10)])
        seen = {}
        real_ct, real_ta = leadreset.context_tokens, leadreset.transcript_active

        def ct(*a):
            seen["tokens"] = threading.get_ident()
            return real_ct(*a)

        def ta(*a):
            seen["active"] = threading.get_ident()
            return real_ta(*a)

        async def go():
            seen["loop"] = threading.get_ident()
            with mock.patch("ccd.leadreset.context_tokens", ct), mock.patch("ccd.leadreset.transcript_active", ta):
                await self.daemon.reset_tick(self.t0 + 100)
        self.baseline()
        self.done(1)                                  # a pending trigger, so the session guards (and the stat) run
        self.client.portal.call(go)
        self.assertEqual(set(seen), {"loop", "tokens", "active"})
        self.assertNotEqual(seen["tokens"], seen["loop"])
        self.assertNotEqual(seen["active"], seen["loop"])


class SlackReplies(Base):
    def test_a_reply_to_a_reset_dm_never_approves_merges_deploys_or_answers(self):
        self.baseline()
        k = self.done(1)
        for ref, kind in ((k, "reset"), (k, "reset_blocked"), ("size:" + SID[:8], "reset"),
                          ("size:" + SID[:8], "reset_blocked")):
            item = {"type": "need", "project": "samvision", "kind": kind, "gate": None, "ref": ref, "stale": False,
                    "qids": [], "textHash": "x", "since": 1}
            for text in ("approve", "approve " + k, "merge", "merge " + k, "deploy", "go live", "ok", "1", k + " 1"):
                with self.subTest(ref=ref, kind=kind, text=text):
                    n = self.notifier(FakeSlack())
                    d = self.daemon
                    with mock.patch.object(d, "slack_confirm", mock.AsyncMock()) as conf, \
                            mock.patch.object(d, "slack_merge", mock.AsyncMock()) as merge, \
                            mock.patch.object(d, "slack_deploy", mock.AsyncMock()) as deploy, \
                            mock.patch.object(d, "task_answers", mock.AsyncMock()) as ans, \
                            mock.patch.object(d, "slack_unblock", mock.AsyncMock()) as unblock, \
                            mock.patch.object(d, "deliver_to_lead", mock.AsyncMock(return_value={"ok": True})):
                        r = self.client.portal.call(lambda: n.handle_reply("DJAY", item, text))
                    self.assertFalse(conf.called or merge.called or deploy.called or ans.called or unblock.called)
                    self.assertNotIn(r.get("did"), ("approved", "merged", "deployed", "answered", "answer", "merge",
                                                    "deploy", "approve"))
        self.assertEqual(self.pl().work(k)["status"], "DONE")


class Records(Base):
    def test_records_follow_the_rules_one_due_one_blocked_and_only_open_ones_close(self):
        self.baseline()
        k = self.done(1)
        pl = self.pl()
        self.assertFalse(pl.lead_reset(k, "superseded", {"by": "SV-002"}))        # nothing open yet
        self.assertTrue(pl.lead_reset(k, "blocked", {"guards": ["a"]}))
        self.assertFalse(pl.lead_reset(k, "blocked", {"guards": ["a"]}))
        self.assertTrue(pl.lead_reset(k, "due", {"sessionId": SID}))              # blocked may later become due
        self.assertFalse(pl.lead_reset(k, "due", {"sessionId": SID}))
        self.assertTrue(pl.lead_reset(k, "cleared", {}))
        self.assertFalse(pl.lead_reset(k, "cleared", {}))
        self.assertFalse(pl.lead_reset(k, "due", {}))
        with self.assertRaises(ValueError):
            pl.lead_reset(k, "other", {})
        open_ = self.tickets.create("samvision", "open", number=9, status="IN_PROGRESS")[0]["key"]
        self.assertFalse(pl.lead_reset(open_, "due", {}))                         # only a DONE ticket

    def test_sources_carry_state_change_seq_and_reject_junk(self):
        rows = {p["pane_id"]: p for p in sources.panes_from({"agents": [
            {"pane_id": "a:1", "state_change_seq": 9}, {"pane_id": "a:2", "state_change_seq": True},
            {"pane_id": "a:3"}]})}
        self.assertEqual([rows["a:1"]["state_change_seq"], rows["a:2"]["state_change_seq"],
                          rows["a:3"]["state_change_seq"]], [9, None, None])

    def test_work_loop_runs_each_tick_even_when_the_other_raises(self):
        d = self.daemon

        async def run(bad):
            calls = []
            d.NIGHT_TICK = 0.01

            async def work(*a):
                calls.append("work")
                if bad == "work":
                    raise RuntimeError("x")

            async def reset(*a):
                calls.append("reset")
                if bad == "reset":
                    raise RuntimeError("x")
            d.work_tick, d.reset_tick = work, reset
            d._stopping = False
            task = asyncio.ensure_future(d.work_loop())
            await asyncio.sleep(0.1)
            d._stopping = True
            await task
            return calls
        for bad in ("work", "reset"):
            calls = self.client.portal.call(run, bad)
            self.assertIn("work", calls)
            self.assertIn("reset", calls)
        d._stopping = False


if __name__ == "__main__":
    unittest.main()
