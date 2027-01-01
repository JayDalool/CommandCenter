"""CC-070: the automatic lead reset behind lead_auto_reset (ccd/leadreset.py run_reset). Every test drives the real
tick over a fake herdr that models Claude's input box (tests/fake_herdr.py: typing, Backspace, Enter, the slash menu,
styled and stripped reads), so what ccd would have typed into a pane is exactly what the fake's box holds."""
import asyncio
import inspect
import json
import logging
import os
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ccd import chat as chat_mod, coordinators, herdr as herdr_mod, leadreset, nightshift, pipeline, registry
from ccd.daemon import ActionError
from ccd.leadreset import (CLEAR, OPENER, LeadReset, cursor_at_end, slash_highlight, strip_sgr)

from .fake_herdr import FakeHerdr
from .test_api import JSON
from .test_leadreset import (CANARY, EMPTY, HOUR, NEW_SID, ROOT, SID, Base, usage_line)

LEAD = "wE:p2"
CCD = Path(__file__).resolve().parents[1] / "ccd"


class RunBase(Base):
    def equip(self, daemon):
        super().equip(daemon)
        daemon.cfg["lead_auto_reset"] = True
        daemon.broker_shadow_on = True
        lr = daemon.leadreset
        lr.poll, lr.confirm_for, lr.cleanup_limit = 0.01, 0.4, 1.0
        self.fake.boxes[LEAD] = {"text": "", "cursor": None}
        self.fake.clear_to = NEW_SID
        self.chat_dir = tempfile.mkdtemp(prefix="lrchat-")
        daemon.chat = chat_mod.Chat(os.path.join(self.chat_dir, "chat.db"), os.path.join(self.chat_dir, "files"), 1 << 20)

    def tearDown(self):
        super().tearDown()
        self.daemon.chat.close()
        shutil.rmtree(self.chat_dir, ignore_errors=True)

    # ---- helpers ----
    def due(self):
        """A due record for the live session, made with the auto reset off so nothing has been sent yet."""
        self.daemon.cfg["lead_auto_reset"] = False
        self.baseline()
        k = self.done(1)
        self.tick(self.t0 + 100)
        self.assertEqual(len(self.events(k, "due")), 1)
        self.daemon.cfg["lead_auto_reset"] = True
        self.assertEqual(self.writes(), [])
        return k

    def writes(self):
        return [(m, p) for m, p in self.fake.calls if m in ("agent.prompt", "pane.send_text", "pane.send_keys")]

    def keys(self):
        return [p.get("keys") for m, p in self.fake.calls if m == "pane.send_keys"]

    def texts(self):
        return [p.get("text") for m, p in self.fake.calls if m == "pane.send_text"]

    def kinds(self):
        return [e["data"].get("kind") for e in reversed(self.store.recent(limit=500, kind="lead.reset"))
                if e["data"].get("kind") in ("sent", "backspaced", "aborted", "unconfirmed")]

    def marker(self):
        return self.store.get("leadreset:sent:samvision")[0] or {}

    def run_at(self, extra=200):
        self.tick(self.t0 + extra)

    def broker_rows(self):
        return [r for r in self.daemon.broker.recent(500) if r["verb"] == "pane.input" and "lead reset" in r["target"]]

    def box(self):
        return self.fake.boxes[LEAD]["text"]

    def spy_read(self, action, only_first=True):
        """Run `action` (async, may raise) in the daemon's loop just before the first styled read-back, the point
        between typing /clear and pressing Enter."""
        herdr = self.daemon.herdr
        orig, seen = herdr.read_tail, []

        async def spy(target, lines, strip_ansi=True):
            if strip_ansi is False and (not seen or not only_first):
                seen.append(1)
                await action()
            return await orig(target, lines, strip_ansi)
        herdr.read_tail = spy
        self.addCleanup(setattr, herdr, "read_tail", orig)
        return seen

    def needs_attention(self):
        return [n for n in self.daemon.state()["needs"] if n["kind"] == "reset_attention"]


class Flags(RunBase):                                                                          # R1 (c1)
    def test_default_is_off_and_only_json_true_counts(self):
        from ccd import config
        self.assertIs(config.DEFAULTS["lead_auto_reset"], False)
        lr = self.daemon.leadreset
        for value in ("true", "false", 1, None):
            self.daemon.cfg["lead_auto_reset"] = value
            self.assertIs(lr.auto(), False, value)
        self.daemon.cfg["lead_auto_reset"] = True
        self.assertIs(lr.auto(), True)

    def test_either_flag_off_or_a_string_sends_and_reads_nothing_extra(self):
        k = self.due()
        before = len(self.fake.calls)
        for alerts, auto in ((False, True), (True, False), (True, "true")):
            with self.subTest(alerts=alerts, auto=auto):
                self.daemon.cfg["lead_reset_alerts"], self.daemon.cfg["lead_auto_reset"] = alerts, auto
                with mock.patch("ccd.leadreset.context_tokens") as ct, mock.patch("ccd.leadreset.transcript_active") as ta:
                    self.run_at()
                    if not alerts:
                        self.assertFalse(ct.called or ta.called)
                self.assertEqual(self.writes(), [])
                self.assertNotIn((LEAD, False), self.fake.reads)
                self.assertEqual(self.broker_rows(), [])
        self.assertEqual(self.marker(), {})
        self.assertEqual(len(self.events(k, "due")), 1)


class HappyPath(RunBase):
    def test_clear_then_one_opener_each_typed_read_back_and_entered(self):                     # c1, c2
        k = self.due()
        self.run_at()
        self.assertEqual(self.fake.submitted, [(LEAD, CLEAR), (LEAD, OPENER.format(name=registry.name_of("samvision")))])
        order = [m for m, p in self.fake.calls if m in ("pane.send_text", "pane.send_keys") or
                 (m == "agent.read" and p.get("strip_ansi") is False)]
        self.assertEqual(order[order.index("pane.send_text"):order.index("pane.send_text") + 3],
                         ["pane.send_text", "agent.read", "pane.send_keys"])                # no Enter before the read-back
        self.assertEqual(self.texts()[0], CLEAR)
        self.assertEqual(self.keys(), [["Enter"], ["Enter"]])
        self.assertEqual(self.kinds(), ["sent", "sent"])
        self.assertEqual(self.marker()["phase"], "opened")
        self.assertEqual(len(self.broker_rows()), 4)                                       # one pane.input per keystroke call
        self.run_at(300)
        self.assertEqual(len(self.fake.submitted), 2)                                      # never a second /clear for that session
        self.assertEqual(self.events(k, "cleared")[0][0], "lead.reset_cleared")

    def test_the_opener_is_one_constant_of_sixty_characters_or_fewer_from_the_registry_name(self):    # R10 c2
        text = OPENER.format(name=registry.name_of("samvision"))
        self.assertLessEqual(len(text), leadreset.OPENER_MAX)
        self.assertNotIn("SV-", text)
        self.due()
        self.run_at()
        self.assertEqual(self.fake.submitted[1][1], text)

    def test_reset_in_the_same_tick_as_the_due_record_uses_the_earlier_quiet_pair(self):       # R5 prev regression
        self.baseline()
        self.done(1)
        self.tick(self.t0 + 100)
        self.assertEqual(self.fake.submitted[:1], [(LEAD, CLEAR)])

    def test_a_pair_less_than_sixty_seconds_old_does_not_pass_the_quiet_check(self):
        self.baseline()
        self.tick(self.t0 + 30)
        self.done(1)
        self.tick(self.t0 + 60)                                                            # only 30 s since the last pair
        self.assertEqual(self.writes(), [])


class Guards(RunBase):                                                                         # R5
    def blocked(self, setup):
        self.due()
        setup()
        self.run_at()
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.marker(), {})

    def test_lead_busy(self):
        self.blocked(lambda: (self.fake.set_status(LEAD, "working"), self.sync()))

    def test_state_moved_since_the_pair(self):
        self.blocked(lambda: (self.fake.bump_seq(LEAD), self.sync()))

    def test_input_not_empty(self):
        self.blocked(lambda: self.fake.boxes[LEAD].update(text="half a thought"))

    def test_messages_waiting(self):
        self.due()
        with mock.patch.object(self.daemon.chat, "waiting_conversations", return_value=["samvision"]):
            self.run_at()
        self.assertEqual(self.writes(), [])

    def test_a_seat_pane_working_even_named_after_a_ticket_with_a_cwd_outside_the_root(self):
        self.blocked(lambda: (self.fake.add_agent("wE:p9", "/srv/elsewhere", name="sv-123", status="working"), self.sync()))

    def test_a_transcript_written_inside_ten_minutes(self):
        self.blocked(lambda: self.transcript(SID, [usage_line(1000)], age=60))

    def test_subagent_transcript_inside_ten_minutes(self):
        def setup():
            d = os.path.join(self.home, ".claude", "projects", leadreset._slug(ROOT), SID, "subagents")
            os.makedirs(d)
            open(os.path.join(d, "a.jsonl"), "w").close()
        self.blocked(setup)

    def test_a_named_lead_box_is_accepted_only_with_the_flag_as_cc_077_does(self):
        named = "assistant\n─── cto ─\n│ > │\n╰" + "─" * 8 + "╯"
        self.assertEqual(nightshift.box_text(named, named_border=True), "")
        self.assertIsNone(nightshift.box_text(named, named_border=False))


class Identity(RunBase):                                                                       # R6
    def test_a_due_for_another_session_is_never_acted_on(self):
        self.due()
        self.fake.agent(LEAD)["agent_session"]["value"] = NEW_SID
        self.fake.pane(LEAD)["agent_session"]["value"] = NEW_SID
        self.sync()
        self.run_at()
        self.assertEqual(self.writes(), [])

    def test_a_due_saved_for_another_pane_is_not_acted_on(self):
        self.daemon.cfg["lead_auto_reset"] = False
        self.baseline()
        k = self.done(1)
        self.assertTrue(self.pl().lead_reset(k, "due", {"paneId": "wE:p9", "sessionId": SID}))
        self.daemon.cfg["lead_auto_reset"] = True
        self.run_at()
        self.assertEqual(self.writes(), [])

    def test_ticket_due_and_size_due_for_the_same_session_send_one_clear(self):
        self.due()
        self.store.put("leadreset:size:samvision", {"sessionId": SID, "tokens": 300000, "state": "due",
                                                    "since": self.t0 + 150})
        self.run_at()
        self.assertEqual([t for _p, t in self.fake.submitted].count(CLEAR), 1)

    def test_two_concurrent_ticks_send_one_clear(self):
        self.due()

        async def both():
            await asyncio.gather(self.daemon.reset_tick(self.t0 + 200), self.daemon.reset_tick(self.t0 + 200))
        self.client.portal.call(both)
        self.assertEqual([t for _p, t in self.fake.submitted].count(CLEAR), 1)

    def test_the_marker_is_written_before_the_keystroke(self):
        self.due()
        phases = []
        orig = self.daemon.herdr.call

        async def spy(method, params=None):
            if method == "pane.send_text" and not phases:
                phases.append(self.marker().get("phase"))
            return await orig(method, params)
        self.daemon.herdr.call = spy
        self.addCleanup(setattr, self.daemon.herdr, "call", orig)
        self.run_at()
        self.assertEqual(phases, ["typed"])


class TwoProjects(RunBase):
    GM, GM_SID = "wE:p4", "76230988-02a9-4cea-bf4c-1367f75972bb"

    def two_due(self, draft_in=None, draft="half a thought"):
        """Both projects due, auto reset on, nothing sent yet. A draft is put in the `draft_in` pane's box last."""
        self.fake.boxes[self.GM] = {"text": "", "cursor": None}
        with mock.patch.object(registry, "paused", return_value=False):      # gauzemate is paused in the registry
            self.daemon.cfg["lead_auto_reset"] = False
            self.baseline()
            keys = [self.done(1), self.tickets.create("gauzemate", "ticket 1", number=1, status="IN_PROGRESS")[0]["key"]]
            self.tickets.update(keys[1], {"status": "DONE"}, "jay")
            self.pl().close(keys[1], "closing note", "agent:coordinator")
            self.pl().evidence(keys[1], "note", "tests ran", "ok", "agent:coordinator")
            self.tick(self.t0 + 100)
            for k in keys:
                self.assertEqual(len(self.events(k, "due")), 1, k)
            self.assertEqual(self.writes(), [])
            self.daemon.cfg["lead_auto_reset"] = True
        if draft_in:                          # typed after the due record, which a draft would have blocked
            self.fake.boxes[draft_in].update({"text": draft, "cursor": None})
        return keys

    def test_a_draft_in_one_projects_box_gets_no_keystroke_while_the_other_clears_in_the_same_tick(self):
        # CC-070 review 7: the refusal is per pane. One lead's draft must not stop the other project's reset, and
        # ccd must not type or press anything into the box that holds Jay's text.
        self.two_due(draft_in=LEAD)
        with mock.patch.object(registry, "paused", return_value=False):
            self.run_at(200)
        self.assertEqual([p for p, _t in self.fake.submitted if p == LEAD], [])
        self.assertEqual([t for p, t in self.fake.submitted if p == self.GM].count(CLEAR), 1)
        self.assertEqual([(m, p) for m, p in self.writes() if p.get("pane_id") == LEAD], [])
        self.assertEqual(self.box(), "half a thought")
        self.assertEqual(self.store.get("leadreset:sent:gauzemate")[0]["sessionId"], self.GM_SID)

    def test_two_projects_due_in_one_tick_each_get_their_own_reset_none_lost_or_doubled(self):
        # CC-070 review 6: the tick walks every project, and each one keeps its own marker, pane and /clear.
        # Review 7: both clear in the single first tick; later ticks add nothing.
        gm, gm_sid = self.GM, self.GM_SID
        self.two_due()
        with mock.patch.object(registry, "paused", return_value=False):
            self.run_at(200)
            self.assertEqual(sorted(self.kinds()).count("sent"), 4)           # after one tick, not two
            for pane in (LEAD, gm):
                self.assertEqual([t for p, t in self.fake.submitted if p == pane].count(CLEAR), 1, pane)
            for extra in (300,):                                               # the next tick must add nothing
                self.run_at(extra)
        for pane in (LEAD, gm):
            self.assertEqual([t for p, t in self.fake.submitted if p == pane].count(CLEAR), 1, pane)
        self.assertEqual(self.store.get("leadreset:sent:samvision")[0]["sessionId"], SID)
        self.assertEqual(self.store.get("leadreset:sent:gauzemate")[0]["sessionId"], gm_sid)
        self.assertEqual(sorted(self.kinds()).count("sent"), 4)               # /clear and the opener, for each lead
        self.assertEqual(self.kinds().count("unconfirmed"), 0)


class Drafts(RunBase):                                                                         # R4
    def drafted(self, box):
        self.due()
        orig = self.daemon.herdr.read_tail
        done = []

        async def spy(target, lines, strip_ansi=True):
            got = await orig(target, lines, strip_ansi)
            if strip_ansi and not done:
                done.append(1)              # the empty check just passed; now Jay types
                self.fake.boxes[LEAD].update(box)
            return got
        self.daemon.herdr.read_tail = spy
        self.addCleanup(setattr, self.daemon.herdr, "read_tail", orig)
        self.run_at()

    def assertUntouched(self, draft):
        self.assertEqual(self.keys(), [])                                  # no Enter, no Backspace
        self.assertTrue(self.box().startswith(draft) or draft in self.box())
        self.assertEqual(self.fake.submitted, [])
        self.assertEqual(self.marker()["phase"], "leftover")
        self.assertEqual(len(self.needs_attention()), 1)
        self.assertEqual(self.kinds(), ["aborted"])

    def test_draft_typed_after_the_empty_check_cursor_at_end(self):
        self.drafted({"text": "half a thought", "cursor": None})
        self.assertUntouched("half a thought")

    def test_draft_with_the_cursor_in_the_middle(self):
        self.drafted({"text": "half a thought", "cursor": 4})
        self.assertUntouched("half")

    def test_multi_line_draft_whose_later_line_is_only_a_prompt_mark(self):
        self.drafted({"text": "first line\n>", "cursor": None})
        self.assertUntouched("first line")

    def test_multi_line_draft_whose_later_line_starts_with_a_prompt_mark(self):
        self.drafted({"text": "first line\n> second", "cursor": None})
        self.assertUntouched("first line")


class Leftovers(RunBase):                                                                      # R3
    def test_another_command_highlighted_removes_exactly_our_slash_clear(self):
        self.due()
        self.fake.menu_selected = "/compact"
        self.run_at()
        self.assertEqual(self.box(), "")
        self.assertEqual(self.keys(), [["Backspace"] * 6])
        self.assertEqual(self.kinds(), ["backspaced"])
        self.assertEqual(self.fake.submitted, [])
        self.assertEqual(self.needs_attention(), [])

    def test_task_cancel_between_typing_and_enter_still_cleans_up(self):
        self.due()
        reached = []

        async def hold():
            reached.append(1)
            await asyncio.sleep(3600)
        self.spy_read(hold)

        async def go():
            t = asyncio.ensure_future(self.daemon.reset_tick(self.t0 + 200))
            while not reached:
                await asyncio.sleep(0.01)
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        self.client.portal.call(go)
        self.assertEqual(self.box(), "")
        self.assertEqual(self.keys(), [["Backspace"] * 6])
        self.assertEqual(self.kinds(), ["backspaced"])
        self.assertFalse(self.daemon._resetting)
        self.assertFalse(self.daemon.pane_lock(LEAD).locked())

    def test_a_backspaced_clear_is_never_typed_again_and_jay_is_told_to_clear_it_himself(self):
        # CC-070 review 5: one /clear per lead session, no automatic retry.
        self.due()
        self.fake.menu_selected = "/compact"
        self.run_at()
        self.assertEqual(self.kinds(), ["backspaced"])
        self.assertEqual(self.fake.submitted, [])
        self.assertEqual(self.marker()["phase"], "backspaced")
        self.fake.menu_selected = None                      # Jay's menu moved on; ccd still does not type again
        for extra in (300, 400, 500):
            self.run_at(extra)
        self.assertEqual(self.texts().count(CLEAR), 1)
        self.assertEqual(self.fake.submitted, [])
        item = [n for n in self.daemon.state()["needs"] if n["kind"] == "reset"]
        self.assertEqual(len(item), 1)
        self.assertNotIn("ccd clears it", item[0]["text"])
        self.assertIn("ccd did not clear it and will not type again; type /clear in its pane yourself", item[0]["text"])

    def test_an_aborted_clear_gets_the_same_one_try_and_the_same_text(self):
        self.due()
        self.store.put("leadreset:sent:samvision", {"sessionId": SID, "paneId": LEAD, "phase": "aborted", "at": 1})
        for extra in (200, 300):
            self.run_at(extra)
        self.assertEqual(self.texts().count(CLEAR), 0)
        item = [n for n in self.daemon.state()["needs"] if n["kind"] == "reset"]
        self.assertEqual(len(item), 1)
        self.assertIn("type /clear in its pane yourself", item[0]["text"])

    def test_a_stop_signal_during_cleanup_is_not_swallowed(self):
        self.due()
        self.fake.menu_selected = "/compact"                # the read-back aborts, so cleanup looks at the box
        reached, herdr = [], self.daemon.herdr
        orig, seen = herdr.read_tail, []

        async def spy(target, lines, strip_ansi=True):
            if strip_ansi is False:
                seen.append(1)
                if len(seen) == 2:                          # the cleanup's own look
                    reached.append(1)
                    await asyncio.sleep(3600)
            return await orig(target, lines, strip_ansi)
        herdr.read_tail = spy
        self.addCleanup(setattr, herdr, "read_tail", orig)
        result = []

        async def go():
            t = asyncio.ensure_future(self.daemon.reset_tick(self.t0 + 200))
            while not reached:
                await asyncio.sleep(0.01)
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            result.append(t.cancelled())
        self.client.portal.call(go)
        self.assertEqual(result, [True])                    # the tick ended; it did not go on to the next project
        self.assertEqual(self.marker()["phase"], "leftover")
        self.assertFalse(self.daemon._resetting)
        self.assertFalse(self.daemon.pane_lock(LEAD).locked())

    def test_the_time_limit_cleans_up_too(self):
        self.due()
        self.daemon.leadreset.limit = 0.3

        async def hold():
            await asyncio.sleep(3600)
        self.spy_read(hold)
        self.run_at()
        self.assertEqual(self.box(), "")
        self.assertEqual(self.kinds(), ["backspaced"])
        self.assertEqual(self.fake.submitted, [])

    def test_restart_with_phase_typed_removes_a_leftover_slash_clear(self):
        self.due()
        self.store.put("leadreset:sent:samvision", {"sessionId": SID, "paneId": LEAD, "phase": "typed", "at": 1})
        self.fake.boxes[LEAD]["text"] = CLEAR
        self.run_at()
        self.assertEqual(self.box(), "")
        self.assertEqual(self.keys(), [["Backspace"] * 6])
        self.assertEqual(self.kinds(), ["backspaced"])
        self.assertEqual(self.fake.submitted, [])                                          # and no second /clear

    def opener_marker(self):
        self.due()
        self.fake.agent(LEAD)["agent_session"]["value"] = NEW_SID
        self.fake.pane(LEAD)["agent_session"]["value"] = NEW_SID
        self.sync()
        self.store.put("leadreset:sent:samvision", {"sessionId": SID, "paneId": LEAD, "phase": "opener_typed",
                                                    "boxSession": NEW_SID, "at": 1})
        return OPENER.format(name=registry.name_of("samvision"))

    def test_restart_with_the_opener_typed_but_not_entered_removes_exactly_it(self):
        text = self.opener_marker()
        self.fake.boxes[LEAD]["text"] = text
        self.run_at()
        self.assertEqual(self.box(), "")
        self.assertEqual(self.keys(), [["Backspace"] * len(text)])
        self.assertEqual(self.fake.submitted, [])
        self.assertEqual(self.kinds(), ["backspaced"])

    def test_restart_with_the_opener_plus_other_text_or_other_text_is_left_alone_with_one_item(self):
        for content in (OPENER.format(name=registry.name_of("samvision")) + " and more", "something else"):
            with self.subTest(content=content):
                self.opener_marker()
                self.fake.boxes[LEAD]["text"] = content
                self.run_at()
                self.assertEqual(self.writes(), [])
                self.assertEqual(self.box(), content)
                self.assertEqual(len(self.needs_attention()), 1)
                self.tearDown()
                self.setUp()

    def test_restart_with_phase_entered_sends_nothing_and_no_opener(self):
        self.due()
        self.store.put("leadreset:sent:samvision", {"sessionId": SID, "paneId": LEAD, "phase": "entered", "at": 1})
        self.run_at()
        self.assertEqual(self.writes(), [])

    def test_slash_clear_plus_anything_is_left_alone_and_raises_one_item(self):
        self.due()
        self.store.put("leadreset:sent:samvision", {"sessionId": SID, "paneId": LEAD, "phase": "typed", "at": 1})
        self.fake.boxes[LEAD]["text"] = "/clear please"
        self.run_at()
        self.assertEqual(self.box(), "/clear please")
        self.assertEqual(self.writes(), [])
        self.assertEqual(len(self.needs_attention()), 1)

    def test_slash_clear_with_the_cursor_inside_is_left_alone(self):
        self.due()
        self.store.put("leadreset:sent:samvision", {"sessionId": SID, "paneId": LEAD, "phase": "typed", "at": 1})
        self.fake.boxes[LEAD].update(text=CLEAR, cursor=2)
        self.run_at()
        self.assertEqual(self.writes(), [])
        self.assertEqual(len(self.needs_attention()), 1)

    def test_an_empty_box_needs_no_keystroke_and_no_item(self):
        self.due()

        async def jay_clears_it():
            self.fake.boxes[LEAD]["text"] = ""
        self.spy_read(jay_clears_it)
        self.run_at()
        self.assertEqual(self.keys(), [])
        self.assertEqual(self.needs_attention(), [])
        self.assertEqual(self.marker()["phase"], "aborted")


class Captures(unittest.TestCase):                                                             # R7
    def screen(self, text, strip, selected=None, cursor=None):
        f = FakeHerdr()
        f.boxes["p"] = {"text": text, "cursor": cursor}
        f.menu_selected = selected
        return f.render_box("p", strip)

    def test_clear_with_the_menu_open_is_accepted_only_when_clear_is_highlighted(self):
        raw = self.screen(CLEAR, False)
        self.assertEqual(slash_highlight(raw), CLEAR)
        self.assertEqual(nightshift.box_text(strip_sgr(raw)), CLEAR)
        self.assertTrue(cursor_at_end(raw))
        self.assertEqual(slash_highlight(self.screen(CLEAR, False, selected="/compact")), "/compact")
        self.assertIsNone(slash_highlight(self.screen(CLEAR, True)))                       # stripped: no highlight to read

    def test_draft_plus_clear_and_unparseable_screens_are_rejected(self):
        self.assertEqual(nightshift.box_text(strip_sgr(self.screen("hello/clear", False))), "hello/clear")
        self.assertIsNone(nightshift.box_text("just some text\nno box"))
        self.assertIsNone(slash_highlight("just some text"))
        self.assertIsNone(slash_highlight(""))

    def test_truecolor_and_256_colour_highlights_are_read(self):
        # The 38;2;R;G;B form carries a 2 that is a colour value, not "dim" (CC-070 review 4).
        base = self.screen(CLEAR, False)
        for code in ("\x1b[38;2;177;185;249m", "\x1b[38;2;2;2;2m", "\x1b[1;38;2;215;119;87m", "\x1b[38;5;105m",
                     "\x1b[38:2::177:185:249m"):
            with self.subTest(code=code):
                self.assertEqual(slash_highlight(base.replace("\x1b[38;5;105m", code)), CLEAR)

    def test_a_dim_truecolor_row_and_a_background_only_row_are_not_highlighted(self):
        base = self.screen(CLEAR, False)
        for code in ("\x1b[2;38;2;136;136;136m", "\x1b[48;2;1;2;3m", "\x1b[48;5;7m"):
            with self.subTest(code=code):
                self.assertIsNone(slash_highlight(base.replace("\x1b[38;5;105m", code)))

    def test_reverse_video_is_read_from_attributes_not_from_colour_numbers(self):
        for codes, rev in (("7", True), ("1;7", True), ("38;2;7;7;7", False), ("38;5;7", False), ("48;2;7;7;7", False),
                           ("7;27", False), ("0", False)):
            with self.subTest(codes=codes):
                self.assertIs(leadreset._has_reverse(codes), rev)

    def test_the_cursor_inside_the_text_is_not_at_the_end(self):
        self.assertFalse(cursor_at_end(self.screen(CLEAR, False, cursor=2)))

    def test_local_strip_of_the_styled_capture_equals_the_stripped_capture(self):
        for text, cur in ((CLEAR, None), ("", None), ("hello", 2)):
            self.assertEqual(strip_sgr(self.screen(text, False, cursor=cur)), self.screen(text, True, cursor=cur))

    def test_multi_line_draft_with_a_later_prompt_line_has_no_box_text(self):
        self.assertIsNone(nightshift.box_text(self.screen("one\n>", True)))
        self.assertIsNone(nightshift.box_text(self.screen("one\n> two", True)))


class Unconfirmed(RunBase):                                                                    # R7 last
    def test_no_new_session_in_the_window_sends_no_opener_and_raises_one_item(self):
        self.fake.clear_to = None
        k = self.due()
        self.run_at()
        self.assertEqual(self.fake.submitted, [(LEAD, CLEAR)])
        self.assertEqual(self.kinds(), ["sent", "unconfirmed"])
        self.assertEqual(self.marker()["phase"], "unconfirmed")
        items = self.needs_attention()
        self.assertEqual(len(items), 1)
        self.assertNotIn(k, items[0]["text"])
        self.assertEqual(len([n for n in self.needs() if n["kind"] == "reset"]), 0)        # replaced by the attention item
        self.run_at(300)
        self.assertEqual(len(self.fake.submitted), 1)                                      # never a second /clear
        again = LeadReset(self.daemon)                                                     # a restart: same saved item
        self.assertEqual([n["kind"] for n in again.needs()], ["reset_attention"])


class Audit(RunBase):                                                                          # R8
    def test_no_screen_or_transcript_text_reaches_events_state_broker_or_logs(self):
        self.fake.boxes[LEAD]["text"] = ""
        self.transcript(SID, [usage_line(1000, text=CANARY)])
        orig = FakeHerdr.render_box
        with mock.patch.object(FakeHerdr, "render_box", lambda s, p, strip: orig(s, p, strip).replace(
                "assistant text", CANARY)):
            self.due()
            with self.assertLogs("ccd", level="DEBUG") as logs:
                logging.getLogger("ccd.leadreset").warning("probe")      # assertLogs needs one record to exist
                self.run_at()
        blob = json.dumps([self.store.recent(limit=1000), self.daemon.state(), self.daemon.broker.recent(500),
                           list(logs.output), self.fake.calls[-30:]], default=str)
        self.assertNotIn(CANARY, blob.replace('"agent.read"', ""))
        self.assertEqual(pipeline.Pipeline.RESET_EVENTS, ("lead.reset_due", "lead.reset_blocked",
                                                          "lead.reset_superseded", "lead.reset_cleared"))
        for e in self.store.recent(limit=500, kind="lead.reset"):
            if e["data"].get("kind") in ("sent", "backspaced", "aborted", "unconfirmed"):
                self.assertRegex(e["text"], r"^lead reset (opener )?(sent|backspaced|aborted|unconfirmed) for samvision$")

    def test_only_fixed_texts_are_ever_typed(self):
        self.due()
        self.run_at()
        self.assertEqual(self.texts(), [CLEAR, OPENER.format(name=registry.name_of("samvision"))])
        self.assertEqual({k for ks in self.keys() for k in ks}, {"Enter"})


class Bounded(RunBase):                                                                        # R9
    def test_a_hung_herdr_ends_within_the_limit_and_frees_the_pane(self):
        self.due()
        lr = self.daemon.leadreset
        lr.limit, lr.cleanup_limit = 0.3, 0.3
        self.fake.hang_methods = {"pane.send_keys"}                  # Enter and Backspace never answer
        started = time.monotonic()
        self.run_at()
        self.assertLess(time.monotonic() - started, 5)
        self.assertFalse(self.daemon._resetting)
        self.assertFalse(self.daemon.pane_lock(LEAD).locked())
        self.fake.hang_methods = set()
        self.assertEqual(self.client.portal.call(self.daemon.act_key, LEAD, "esc")["ok"], True)
        self.client.portal.call(self.daemon.work_tick)                # the next work-mode tick runs
        self.assertEqual(self.marker()["sessionId"], SID)             # and this session never gets a second /clear
        self.run_at(300)
        self.assertEqual(self.fake.submitted, [])


class Locks(RunBase):                                                                          # R2
    def test_every_ccd_write_into_a_pane_goes_through_the_pane_send(self):
        pat = re.compile(r"herdr\.prompt\(|send_answer\(|pane\.send_keys|pane\.send_text|herdr\.call\(\"pane")
        for path in sorted(CCD.glob("*.py")):
            if path.name in ("herdr.py", "leadreset.py"):
                continue
            lines = path.read_text().splitlines()
            for i, line in enumerate(lines):
                if pat.search(line) and not line.lstrip().startswith(("#", '"""')):
                    near = "\n".join(lines[max(0, i - 3):i + 1])
                    self.assertIn("_pane_send(", near, f"{path.name}:{i + 1} writes into a pane outside _pane_send")

    def jay_presses(self):
        d = self.daemon
        self.fake.set_status(LEAD, "blocked")
        self.sync()
        ticket = self.tickets.create("samvision", "ticket", number=9, status="IN_PROGRESS")[0]["key"]
        return [("key esc", lambda: d.act_key(LEAD, "esc")), ("key enter", lambda: d.act_key(LEAD, "enter")),
                ("answer", lambda: d.act_answer(LEAD, "yes")), ("prompt", lambda: d.act_prompt(LEAD, "hello")),
                ("task room", lambda: d.act_task_room_ask("samvision", ticket)),
                ("coordinator", lambda: d._to_coordinator("samvision", "task-check", "text", {})),
                ("dispatch", lambda: d.act_dispatch("samvision", ticket, "continue", "go"))]

    def test_jay_presses_get_409_at_once_with_no_event_no_broker_row_no_keystroke(self):
        presses = self.jay_presses()
        self.fake.set_status(LEAD, "idle")
        self.sync()
        self.fake.set_status(LEAD, "blocked")
        self.sync()
        self.daemon._resetting.add(LEAD)
        events, rows, calls = self.store.last_seq(), len(self.daemon.broker.recent(500)), len(self.writes())
        for name, press in presses:
            with self.subTest(name):
                self.daemon._last_action.clear()
                if name not in ("answer",):
                    self.fake.set_status(LEAD, "idle")
                    self.sync()
                else:
                    self.fake.set_status(LEAD, "blocked")
                    self.sync()
                with self.assertRaises(ActionError) as cm:
                    self.client.portal.call(press)
                self.assertEqual((cm.exception.status, str(cm.exception)), (409, "lead reset in progress"))
        self.assertEqual([e for e in self.store.since(events) if e["kind"].startswith("action.")], [])
        self.assertEqual(len(self.daemon.broker.recent(500)), rows)
        self.assertEqual(len(self.writes()), calls)

    def test_a_press_in_the_middle_of_a_real_reset_is_refused_and_the_reset_goes_on(self):
        self.due()
        seen = []

        async def press():
            try:
                await self.daemon.act_key(LEAD, "esc")
            except ActionError as e:
                seen.append((e.status, str(e)))
        self.spy_read(press)
        self.run_at()
        self.assertEqual(seen, [(409, "lead reset in progress")])
        self.assertNotIn(["esc"], self.keys())
        self.assertEqual(self.fake.submitted[0], (LEAD, CLEAR))
        self.daemon._last_action.clear()
        self.assertTrue(self.client.portal.call(self.daemon.act_key, LEAD, "esc")["ok"])  # free again afterwards

    def test_automatic_senders_skip_uncounted_and_end_night_still_ends(self):
        from ccd import workmode
        self.fake.boxes[LEAD]["text"] = ""
        self.daemon._resetting.add(LEAD)
        with tempfile.TemporaryDirectory() as root:
            night = self.daemon.night = nightshift.NightShift(root)
            self.addCleanup(setattr, self.daemon, "night", None)
            night.start("samvision")
            night.state["samvision"]["idleSince"] = time.time() - 3600
            self.client.portal.call(self.daemon.night_tick)
            self.assertEqual(night.get("samvision")["nudges"], 0)
            self.assertEqual(self.writes(), [])
            r = self.client.portal.call(self.daemon.act_night_end, "samvision", "jay", True)
            self.assertEqual((r["ok"], r["told"]), (True, False))
            self.assertFalse(night.active("samvision"))
            # Review finding: with no ticket that can move, work_tick stopped at decide() and never reached the
            # reset skip, and WorkMode has no "nudges" key, so the old check passed whatever the skip did. An INBOX
            # ticket and an idle lead with an empty box carry the tick past the input-line check to the skip.
            self.tickets.create("samvision", "movable", number=9, status="INBOX")
            self.fake.set_status(LEAD, "idle")
            self.sync()
            work = self.daemon.work = workmode.WorkMode(root + "/work.json")
            work.set("samvision", True)
            work.state["samvision"]["idleSince"] = time.time() - 3600

            def reminder_rows():
                return [r for r in self.daemon.broker.recent(500) if r["verb"] == "pane.input"
                        and "work-mode reminder" in r["target"]]
            self.client.portal.call(self.daemon.work_tick)
            self.assertEqual(work.public("samvision")["remindersToday"], 0)
            self.assertEqual(self.writes(), [])
            # _pane_send would also skip the send; the skip before it is what keeps a broker row from saying a
            # reminder went to a pane the reset holds.
            self.assertEqual(reminder_rows(), [])
            # The control: the same tick with the reset no longer holding the pane types the reminder and counts it,
            # so the empty result above came from the skip and not from an earlier stop.
            self.daemon._resetting.discard(LEAD)
            self.client.portal.call(self.daemon.work_tick)
            self.assertEqual([p["target"] for m, p in self.writes() if m == "agent.prompt"], [LEAD])
            self.assertEqual(work.public("samvision")["remindersToday"], 1)
            self.assertEqual(len(reminder_rows()), 1)

    def test_a_messages_nudge_waits_a_tick_while_a_reset_holds_the_pane(self):
        self.daemon._resetting.add(LEAD)
        r = self.client.post("/api/chat/samvision/messages", content=json.dumps({"text": "hello"}),
                             headers=JSON)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["delivery"], "queued")
        self.assertEqual(self.writes(), [])
        self.daemon._resetting.discard(LEAD)

    def test_the_pane_lock_serialises_senders_and_the_lock_order_holds_under_gather(self):
        self.due()
        d = self.daemon
        order = []

        async def slow():
            order.append("start")
            await asyncio.sleep(0.05)
            order.append("end")

        async def go():
            jay = asyncio.ensure_future(d._pane_send(LEAD, slow, jay=True))
            await asyncio.sleep(0)
            await asyncio.gather(d.reset_tick(self.t0 + 200), jay)
        self.client.portal.call(go)
        self.assertEqual(order, ["start", "end"])
        self.assertEqual(self.fake.submitted, [])       # the reset skipped the tick instead of waiting inside Jay's send
        self.assertFalse(d._resetting)

    def test_a_reset_never_waits_for_a_busy_pane_it_skips_the_tick(self):
        self.due()
        d = self.daemon

        async def go():
            async with d.pane_lock(LEAD):
                await d.reset_tick(self.t0 + 200)
        self.client.portal.call(go)
        self.assertEqual(self.writes(), [])
        self.run_at(300)
        self.assertEqual(self.fake.submitted[:1], [(LEAD, CLEAR)])


class Steps(RunBase):                                                                          # R10
    def stop_at(self, n):
        """Make the dynamic guards (flags, pause, night shift, Messages waiting) fail from the nth check on."""
        self.due()
        calls = []
        real = self.daemon.leadreset._flags_ok

        def flags(proj):
            calls.append(1)
            return len(calls) < n and real(proj)
        self.daemon.leadreset._flags_ok = flags
        self.run_at()

    def test_before_slash_clear(self):
        self.stop_at(1)
        self.assertEqual(self.writes(), [])

    def test_before_enter_removes_the_slash_clear_it_typed(self):
        self.stop_at(2)
        self.assertEqual(self.fake.submitted, [])
        self.assertEqual(self.box(), "")
        self.assertEqual(self.kinds(), ["backspaced"])

    def test_before_the_opener_sends_none(self):
        self.stop_at(3)
        self.assertEqual(self.fake.submitted, [(LEAD, CLEAR)])
        self.assertEqual(self.texts(), [CLEAR])

    def test_before_the_openers_enter_removes_the_opener(self):
        self.stop_at(4)
        self.assertEqual(self.fake.submitted, [(LEAD, CLEAR)])
        self.assertEqual(self.box(), "")

    def test_paused_and_night_shift_stop_it(self):
        self.due()
        with mock.patch("ccd.registry.paused", return_value="paused by Jay"):
            self.run_at()
        self.assertEqual(self.writes(), [])

    def test_start_and_restart_commands_and_the_method_list_are_unchanged(self):
        proj = self.daemon._project("samvision")
        self.assertEqual(coordinators.restart_command(proj),
                         "claude -c -n samvision --rc samvision --model " + proj.get("model", "opus") +
                         (f" --effort {proj['effort']}" if proj.get("effort") else ""))
        self.assertEqual(herdr_mod.ALLOWED_METHODS, frozenset({
            "ping", "session.snapshot", "events.subscribe", "agent.read", "agent.focus", "agent.prompt",
            "pane.send_text", "pane.send_keys", "workspace.focus", "tab.focus"}))
        self.assertIn("claude -c", coordinators.start_command(proj))

    def test_every_other_read_keeps_the_stripped_text(self):
        self.due()
        self.run_at()
        self.assertTrue(self.fake.reads)
        self.assertTrue(all(strip is not None for _p, strip in self.fake.reads))
        self.assertIn((LEAD, False), self.fake.reads)
        self.assertIn(inspect.signature(herdr_mod.Herdr.read_tail).parameters["strip_ansi"].default, (True,))


class NeedsText(RunBase):
    def test_auto_on_says_ccd_clears_it_and_off_keeps_the_cc_077_text(self):
        self.daemon.cfg["lead_auto_reset"] = False
        self.baseline()
        self.done(1)
        self.tick(self.t0 + 100)
        self.assertIn("type /clear in its pane while it is idle with an empty input line", self.needs()[0]["text"])
        self.daemon.cfg["lead_auto_reset"] = True
        self.assertIn("ccd clears it when it is idle with an empty input line", self.needs()[0]["text"])

    def test_a_leftover_or_unconfirmed_item_says_ccd_will_not_type_again_and_jay_types_clear(self):
        # CC-070 review 6: the item must not leave Jay guessing whether ccd will retry.
        for phase, what in (("leftover", "left text in its input box"),
                            ("unconfirmed", "was sent /clear but no new session appeared")):
            with self.subTest(phase=phase):
                self.store.put("leadreset:sent:samvision", {"sessionId": SID, "paneId": LEAD, "phase": phase,
                                                            "boxSession": SID, "at": time.time()})
                items = self.needs_attention()
                self.assertEqual(len(items), 1)
                self.assertIn(what, items[0]["text"])
                self.assertIn("ccd could not confirm the clear and will not type again for this session; "
                              "type /clear in its pane yourself", items[0]["text"])
                self.assertNotIn("Check its pane", items[0]["text"])

    def test_an_opener_leftover_in_a_new_session_says_the_lead_was_cleared(self):
        # CC-070 review 8: boxSession != sessionId means the clear was confirmed; only the opener is left in the box.
        self.store.put("leadreset:sent:samvision", {"sessionId": SID, "paneId": LEAD, "phase": "leftover",
                                                    "boxSession": NEW_SID, "at": time.time()})
        items = self.needs_attention()
        self.assertEqual(len(items), 1)
        self.assertIn("was cleared, and the opener text is left in its input box", items[0]["text"])
        self.assertIn("nothing needs a second /clear", items[0]["text"])
        self.assertNotIn("could not confirm", items[0]["text"])
        self.assertNotIn("type /clear in its pane yourself", items[0]["text"])

    def test_a_leftover_marker_gives_one_item_and_a_new_session_closes_it(self):
        self.store.put("leadreset:sent:samvision", {"sessionId": SID, "paneId": LEAD, "phase": "leftover",
                                                    "boxSession": SID, "at": time.time()})
        self.assertEqual(len(self.needs_attention()), 1)
        self.baseline()
        self.assertEqual(len(self.needs_attention()), 1)
        self.fake.agent(LEAD)["agent_session"]["value"] = NEW_SID
        self.fake.pane(LEAD)["agent_session"]["value"] = NEW_SID
        self.sync()
        self.tick(self.t0 + 100)
        self.assertEqual(self.needs_attention(), [])


if __name__ == "__main__":
    unittest.main()
