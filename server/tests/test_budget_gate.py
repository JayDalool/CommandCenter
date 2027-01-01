"""CC-086 weekly budget holds, using synthetic usage and local fixtures."""
import datetime
import os
import shutil
import tempfile
import time
from unittest import mock

from ccd import budgets, chat as chat_mod, config, nightshift, security, workmode
from ccd.daemon import ActionError

from .test_api import ApiBase, JSON
from .test_budget_week import DEV, settings, use


class BudgetGate(ApiBase):
    def equip(self, daemon):
        daemon.budget_holds_on = True
        daemon.dev_gate = security.DeveloperGate(DEV)

    def dev(self):
        r = self.post("/api/developer/unlock", {"token": DEV})
        return dict(JSON, **{"x-ccd-developer": r.json()["session"]})

    def budget(self, usd, **kwargs):
        self.tickets.add_budget_change("jay", "hq", "settings", settings(**kwargs))
        use(self.tickets.db, time.time(), usd)

    def test_switch_defaults_off_and_skips_read(self):
        self.assertIs(config.DEFAULTS["budget_holds"], False)
        self.daemon.budget_holds_on = False
        with mock.patch.object(self.daemon, "budget_week_state") as read:
            self.daemon.budget_gate("create", "samvision", {}, "agent:coordinator")
        read.assert_not_called()

    def test_agent_create_and_escape_are_refused_before_writing(self):
        self.budget(40)
        ticket, _ = self.tickets.create("samvision", "Existing", priority="LOW")
        agent = dict(JSON, **{"x-ccd-actor": "agent:coordinator"})
        r = self.post("/api/tasks", {"project": "samvision", "title": "New", "type": "SECURITY"}, headers=agent)
        self.assertEqual(r.status_code, 409, r.text)
        for fields in ({"priority": "HIGH"}, {"type": "SECURITY"}, {"labels": ["live"]},
                       {"flags": {"needs_jay": True}}):
            r = self.client.patch(f"/api/tasks/{ticket['key']}", json=fields, headers=agent)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("Estimate", r.json()["error"])
        r = self.post("/api/tasks", {"project": "gyst", "title": "Other app"}, headers=agent)
        self.assertEqual(r.status_code, 201, r.text)

    def test_intake_assigns_initial_priority_to_security_and_live_tickets_under_hold(self):
        self.tickets.add_budget_change("jay", "hq", "settings", settings())
        now = time.time()
        agent = dict(JSON, **{"x-ccd-actor": "agent:coordinator"})
        # SamVision's $50 cap means the cumulative charges reach $40, $47.50, and $50.
        for level, additional_spend in ((80, 40), (95, 7.5), (100, 2.5)):
            use(self.tickets.db, now, additional_spend)
            for fields in ({"type": "SECURITY"}, {"labels": ["live"]}):
                with self.subTest(level=level, fields=fields):
                    self.assertEqual(self.daemon.budget_level("samvision"), level)
                    ticket, _ = self.tickets.create("samvision", "Incident", description="Investigate the issue", **fields)
                    self.assertEqual(ticket["priority"], "NO_PRIORITY")
                    response = self.post(f"/api/tasks/{ticket['key']}/work/intake",
                                         {"size": "standard", "priority": "HIGH", "criteria": ["Verify the fix"]}, agent)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["status"], "RESEARCHING")
                    self.assertEqual(self.tickets.get(ticket["key"])["priority"], "HIGH")

    def test_stale_meter_and_release_are_line_specific(self):
        self.budget(85)
        state = self.daemon.budget_week_state()
        self.assertTrue(state["stale"])
        self.assertEqual(self.daemon.budget_level("gyst"), 80)
        account = {"scope": "account", "key": "*", "week": state["weekKey"], "usd": 100}
        app = dict(account, scope="app", key="samvision")
        for body in (account, app):
            self.daemon.budget_release(body, developer=True)
        self.assertEqual(self.daemon.budget_level("samvision"), 0)
        lines = self.daemon.budget_week_state()["lines"]
        self.assertEqual([line["reached"] for line in lines if line["key"] in ("*", "samvision")], [80, 100])

    def test_level_matrix_and_urgent_exemptions(self):
        ticket = {"priority": "HIGH", "status": "IN_PROGRESS"}
        for level in (80, 95, 100):
            lines = [{"holdLevel": level, "name": "All apps"}]
            with mock.patch.object(self.daemon, "budget_lines", return_value=lines):
                for op in ("intake", "start", "role", "rework", "replan", "dispatch"):
                    with self.subTest(level=level, op=op):
                        self.daemon.budget_gate(op, "samvision", dict(ticket, labels=["incident"]), "agent:x")
                        if level < 100 and (level == 80 or op not in ("intake", "start")):
                            self.daemon.budget_gate(op, "samvision", ticket, "agent:x")
                        else:
                            with self.assertRaises(ActionError) as refused:
                                self.daemon.budget_gate(op, "samvision", ticket, "agent:x")
                            self.assertEqual(refused.exception.status, 409)

    def test_budget_model_and_priority_exceptions(self):
        self.budget(40)
        for priority in ("LOW", "MEDIUM", "NO_PRIORITY", "HIGH", "URGENT"):
            ticket, _ = self.tickets.create("samvision", priority, priority=priority, description="Work")
            for op in ("start", "intake", "role", "rework", "replan"):
                with self.subTest(priority=priority, op=op):
                    if priority in ("HIGH", "URGENT"):
                        self.daemon.budget_gate(op, "samvision", ticket, "agent:x")
                    else:
                        with self.assertRaisesRegex(ActionError, "Budget hold"):
                            self.daemon.budget_gate(op, "samvision", ticket, "agent:x")
        normal, _ = self.tickets.create("samvision", "Normal", priority="HIGH")
        needs_jay, _ = self.tickets.create("samvision", "Needs Jay", priority="HIGH", needs_jay=True)
        secure, _ = self.tickets.create("samvision", "Security", type="SECURITY")
        risky, _ = self.tickets.create("samvision", "Risky", priority="HIGH", description="Work")
        self.daemon.task_work_op(risky["key"], "intake", {"size": "risky", "criteria": ["Works"]})
        for ticket in (needs_jay, secure, risky):
            self.daemon.budget_gate("role", "samvision", ticket, "agent:x", model="opus-4")
        for model in ("fable-5", "opus-4"):
            with self.assertRaisesRegex(ActionError, "Budget hold"):
                self.daemon.budget_gate("role", "samvision", normal, "agent:x", model=model)

    def test_refused_start_and_priority_edits_have_no_side_effects(self):
        self.budget(100)
        ticket, _ = self.tickets.create("samvision", "Existing", description="Work", priority="LOW")
        actor = "agent:coordinator"
        with mock.patch.object(self.daemon, "_meter_report") as meter:
            with self.assertRaisesRegex(ActionError, "Budget hold"):
                self.daemon.task_work_op(ticket["key"], "start", {"usage": {}}, actor)
        meter.assert_not_called()
        for op in ("intake", "criteria"):
            with self.assertRaisesRegex(ActionError, "Budget hold"):
                self.daemon.task_work_op(ticket["key"], op, {"priority": "HIGH"}, actor)
        self.assertEqual(self.tickets.get(ticket["key"])["priority"], "LOW")
        self.daemon.task_work_op(ticket["key"], "criteria", {"priority": "HIGH"})

    def test_release_route_authorization_validation_replacement_and_expiry(self):
        self.budget(85)
        state = self.daemon.budget_week_state()
        dev = self.dev()
        route = "/api/budgets/release"
        body = {"scope": "app", "key": "samvision", "week": state["weekKey"], "usd": 1}
        self.assertEqual(self.post(route, body).status_code, 403)
        self.assertEqual(self.post(route, body, dict(dev, **{"x-ccd-actor": "agent:x"})).status_code, 403)
        for fields in ({"usd": "NaN"}, {"tokens": True}, {"week": "2020-01-01"}):
            self.assertEqual(self.post(route, dict(body, **fields), dev).status_code, 400)
        self.assertEqual(self.post(route, dict(body, key="gyst"), dev).status_code, 409)
        self.assertEqual(self.post(route, body, dev).status_code, 200)
        self.assertEqual(self.post(route, dict(body, usd=100), dev).status_code, 200)
        lines = {line["key"]: line for line in self.daemon.budget_week_state()["lines"]}
        self.assertEqual(lines["samvision"]["release"]["usd"], "100.00")
        self.assertEqual(self.daemon.budget_level("samvision"), 80)
        following = self.daemon.budget_week_state(state["weekEnd"] + 1)
        self.assertTrue(all(line["release"] is None for line in following["lines"]))

    def test_presses_ask_before_sending_and_copy_does_not(self):
        self.budget(40)
        dev = self.dev()
        for path in ("check", "night-shift", "ui-test"):
            route = f"/api/tasks/{path}"
            with self.subTest(path=route), mock.patch.object(self.daemon, "_to_coordinator", return_value="lead") as send:
                body = {"project": "samvision"}
                r = self.post(route, body, dev)
                self.assertEqual(r.status_code, 409, r.text)
                self.assertTrue(r.json()["needsApproval"])
                self.assertIn("night-shift reminders stay off", r.json()["error"])
                self.assertEqual(self.post(route, dict(body, copy=True), dev).status_code, 200)
                send.assert_not_awaited()
                self.assertEqual(self.post(route, dict(body, overBudgetOk=True), dev).status_code, 200)
                send.assert_awaited_once()
        body = {"project": "samvision", "taskId": "SV-056", "verb": "plan"}
        route = "/api/action/dispatch"
        self.assertTrue(self.post(route, body).json()["needsApproval"])
        r = self.post(route, dict(body, overBudgetOk=True), dict(JSON, **{"x-ccd-actor": "agent:x"}))
        self.assertIn("Budget hold", r.json()["error"])
        self.assertEqual(self.post(route, dict(body, overBudgetOk=True)).status_code, 200)
        events = [e for e in self.store.since(0) if e["kind"] == "budget.over_budget_press"]
        self.assertEqual(len(events), 4)

    def test_result_steps_do_not_read_the_100_percent_hold(self):
        self.budget(100)
        self.assertEqual(self.daemon.budget_level("samvision"), 100)
        ticket, _ = self.tickets.create("samvision", "Existing")
        with mock.patch.object(self.daemon, "budget_lines", side_effect=AssertionError("unexpected read")):
            self.daemon.task_work_op(ticket["key"], "finding", {"finding": {"summary": "Recorded"}}, "agent:reviewer")
            # CC-243: a fixed due date went past and the board refuses past dates; stay relative to today.
            due = (datetime.date.today() + datetime.timedelta(days=30)).isoformat()
            self.daemon.task_work_op(ticket["key"], "criteria", {"due": due}, "agent:coordinator")

    def test_merge_ready_and_go_live_reach_the_coordinator_at_100_percent(self):
        # c4: these two presses never read the budget (no budget_press call), so a full week must not stop them.
        self.budget(100)
        self.assertEqual(self.daemon.budget_level("samvision"), 100)
        dev = self.dev()
        head = "a" * 40
        key = self.tickets.create("samvision", "Existing")[0]["key"]
        ready = [{"key": key, "pr": "o/r#1", "head": head, "title": "Feature", "gate": None}]
        with mock.patch.object(self.daemon, "budget_lines", side_effect=AssertionError("press read the budget")), \
                mock.patch.object(self.daemon, "merge_batch", return_value=(ready, [])), \
                mock.patch.object(self.daemon, "_go_live_blocked", return_value=None), \
                mock.patch.object(self.daemon, "go_live_review", return_value={"approves": [{"key": key}]}), \
                mock.patch.object(self.daemon, "_broker"), \
                mock.patch.object(self.daemon, "_to_coordinator", return_value="lead") as send:
            r = self.post("/api/jay/merge", {"project": "samvision", "items": [{"key": key, "head": head}]}, dev)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn("needsApproval", r.json())
            self.assertEqual(send.await_args.args[:2], ("samvision", "merge"))
            send.reset_mock()
            r = self.post("/api/jay/go-live", {"project": "samvision", "keys": [key]}, dev)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn("needsApproval", r.json())
            self.assertEqual(send.await_args.args[:2], ("samvision", "go-live"))

    def test_usage_note_follows_the_budget_switch(self):
        self.assertIn("Weekly budget holds are on.", self.get("/api/usage").json()["note"])
        self.assertNotIn("not enforced", self.get("/api/usage").json()["note"])
        self.daemon.budget_holds_on = False
        note = self.get("/api/usage").json()["note"]
        self.assertIn("Budgets are shown, not enforced.", note)
        self.assertNotIn("holds are on", note)

    def test_budget_alert_keeps_the_base_cap_after_a_release(self):
        base = tempfile.mkdtemp(prefix="bgate-")
        self.addCleanup(shutil.rmtree, base)
        self.daemon.chat = chat_mod.Chat(os.path.join(base, "chat.db"), os.path.join(base, "files"), 1 << 20)
        self.addCleanup(self.daemon.chat.close)
        self.budget(60)                                        # samvision's cap is 50.00 (50% of 100.00)
        now = time.time()
        self.daemon.meter_read_at = now - 30
        state = self.daemon.budget_week_state(now)
        self.daemon.budget_release({"scope": "app", "key": "samvision", "week": state["weekKey"], "usd": 100},
                                   developer=True)
        held = {line["key"]: line for line in self.daemon.budget_week_state(now)["lines"]}["samvision"]
        self.assertEqual(held["holdLevel"], 0)                 # the release lowers the hold ...
        posted = self.daemon.budget_tick(now)
        app = [p for p in posted if p["conversation"] == "samvision"]
        self.assertEqual([p["level"] for p in app], [100])     # ... but not the alert level
        text = self.daemon.chat.history("samvision", limit=5)[-1]["text"]
        self.assertIn("$60.00 of $50.00", text)
        self.assertNotIn("$150.00", text)

    def test_confirmed_night_shift_starts_and_skips_reminders_until_the_hold_lifts(self):
        self.budget(40)
        with tempfile.TemporaryDirectory() as root:
            night = nightshift.NightShift(root)
            self.daemon.night = night
            r = self.post("/api/tasks/night-shift", {"project": "samvision", "overBudgetOk": True}, self.dev())
            self.assertEqual(r.status_code, 200, r.text)
            prompts = [params for method, params in self.fake.calls if method == "agent.prompt"]
            self.assertEqual(len(prompts), 1)
            self.fake.tails["wE:p2"] = "╭" + "─" * 20 + "╮\n│ > " + " " * 16 + "│\n╰" + "─" * 20 + "╯"
            for error in (OSError("budget unavailable"), None):
                night.state["samvision"]["idleSince"] = time.time() - 3600
                with mock.patch("ccd.budgets.week_report", side_effect=error,
                                wraps=budgets.week_report):
                    self.client.portal.call(self.daemon.night_tick)
                self.assertEqual(night.get("samvision")["nudges"], 0)
                self.assertEqual([params for method, params in self.fake.calls if method == "agent.prompt"], prompts)
            self.assertTrue(night.active("samvision"))
            self.daemon.night = None

    def test_held_ticks_and_refused_start_send_no_pane_input(self):
        self.budget(100)
        ticket, _ = self.tickets.create("samvision", "Ordinary work", status="READY_TO_IMPLEMENT", priority="HIGH")
        key = ticket["key"]
        agent = dict(JSON, **{"x-ccd-actor": "agent:coordinator"})
        self.fake.tails["wE:p2"] = "╭" + "─" * 20 + "╮\n│ > " + " " * 16 + "│\n╰" + "─" * 20 + "╯"
        pane_writes = {"agent.prompt", "pane.send_text", "pane.send_keys", "pane.close", "agent.interrupt"}
        with tempfile.TemporaryDirectory() as root:
            work = self.daemon.work = workmode.WorkMode(root + "/work.json")
            night = self.daemon.night = nightshift.NightShift(root)
            self.addCleanup(setattr, self.daemon, "night", None)
            work.set("samvision", True)
            work.state["samvision"]["idleSince"] = time.time() - 3600
            self.assertEqual([row["key"] for row in self.daemon.work_next("samvision")], [key])
            self.assertEqual(self.daemon.budget_level("samvision"), 100)
            before = len(self.fake.calls)

            self.client.portal.call(self.daemon.work_tick)
            self.assertEqual(work.get("samvision")["why"], "budget hold")
            night.start("samvision")
            night.state["samvision"]["idleSince"] = time.time() - 3600
            self.client.portal.call(self.daemon.night_tick)
            self.assertEqual(night.get("samvision")["lastSkip"], "budget hold")
            response = self.post(f"/api/tasks/{key}/work/start",
                                 {"branch": f"{key}-work", "worktree": f"/srv/w/{key}"}, agent)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn("Budget hold", response.json()["error"])
            self.assertEqual([method for method, _ in self.fake.calls[before:] if method in pane_writes], [])

    def test_patch_start_obeys_the_80_percent_priority_rule(self):
        self.budget(40)
        self.assertEqual(self.daemon.budget_level("samvision"), 80)
        agent = dict(JSON, **{"x-ccd-actor": "agent:coordinator"})
        # CC-183: IN_PROGRESS is refused on an untracked ticket whatever the budget, so the allowed cases
        # use IN_REVIEW (workmode.STARTED) and the budget-hold cases keep IN_PROGRESS.
        for priority, extra, expected in (
            ("LOW", {}, 409),
            ("MEDIUM", {}, 409),
            ("NO_PRIORITY", {}, 409),
            ("HIGH", {}, 200),
            ("LOW", {"type": "SECURITY"}, 200),
            ("LOW", {"labels": ["live"]}, 200),
        ):
            with self.subTest(priority=priority, fields=extra):
                ticket, _ = self.tickets.create("samvision", "Work", status="RESEARCHING", priority=priority, **extra)
                key = ticket["key"]
                target = "IN_PROGRESS" if expected == 409 else "IN_REVIEW"
                response = self.client.patch(f"/api/tasks/{key}", json={"status": target}, headers=agent)
                self.assertEqual(response.status_code, expected, response.text)
                stored = self.tickets.get(key)
                if expected == 409:
                    self.assertIn("Budget hold", response.json()["error"])
                    self.assertEqual((stored["status"], stored["startedAt"]), (ticket["status"], ticket["startedAt"]))
                else:
                    self.assertEqual(stored["status"], "IN_REVIEW")      # startedAt is IN_PROGRESS's, not IN_REVIEW's
                    # The same allowed ticket still cannot reach IN_PROGRESS: the CC-183 409, not a budget hold.
                    self.tickets.update(key, {"status": "RESEARCHING"}, "jay")
                    again = self.client.patch(f"/api/tasks/{key}", json={"status": "IN_PROGRESS"}, headers=agent)
                    self.assertEqual(again.status_code, 409, again.text)
                    self.assertIn("not tracked by the pipeline", again.json()["error"])
                    self.assertNotIn("Budget hold", again.json()["error"])

    def test_researching_urgent_ticket_cannot_open_an_agent_seat_at_95_percent(self):
        use(self.tickets.db, time.time(), 95, project="commandcenter")
        self.tickets.add_budget_change("jay", "hq", "settings", settings())
        self.assertEqual(self.daemon.budget_level("samvision"), 95)
        agent = dict(JSON, **{"x-ccd-actor": "agent:coordinator"})
        ticket, _ = self.tickets.create("samvision", "Urgent", status="RESEARCHING", priority="URGENT")
        route = f"/api/tasks/{ticket['key']}"
        self.assertFalse(self.daemon.pipeline.participating(ticket["key"]))
        for status in ("IN_PROGRESS", "IN_REVIEW", "READY_TO_MERGE", "VERIFYING"):
            with self.subTest(status=status):
                r = self.client.patch(route, json={"status": status}, headers=agent)
                self.assertEqual(r.status_code, 409, r.text)
                self.assertIn("Estimate", r.json()["error"])
        stored = self.tickets.get(ticket["key"])
        self.assertEqual((stored["status"], stored["startedAt"]), ("RESEARCHING", ticket["startedAt"]))
        for op, body in (("role", {"role": "implementer"}), ("rework", {"reason": "Fix"}),
                         ("replan", {"reason": "New finding"})):
            with self.subTest(op=op):
                r = self.post(f"{route}/work/{op}", body, agent)
                self.assertEqual(r.status_code, 409, r.text)
                self.assertIn("Estimate", r.json()["error"])
        self.assertEqual(self.client.patch(route, json={"status": "IN_PROGRESS"}, headers=self.dev()).status_code, 200)
        r = self.post(f"{route}/work/role", {"role": "implementer"}, dict(JSON, **{"x-ccd-actor": "agent:implementer"}))
        self.assertEqual(r.status_code, 200, r.text)      # CC-234: a seat's role step is written by that seat

    def test_stop_dispatch_is_a_safety_step_for_jay_and_agents_at_100_percent(self):
        self.budget(100)
        route = "/api/action/dispatch"
        agent = dict(JSON, **{"x-ccd-actor": "agent:coordinator"})
        with mock.patch.object(self.daemon, "budget_lines", side_effect=AssertionError("stop read the budget")):
            for headers in (JSON, agent):
                with mock.patch.object(self.daemon, "_throttle"):
                    r = self.post(route, {"project": "samvision", "taskId": "SV-056", "verb": "stop"}, headers)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertNotIn("needsApproval", r.json())
        prompts = [params["text"] for method, params in self.fake.calls if method == "agent.prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertTrue(all("stop SV-056" in text for text in prompts))
        self.assertFalse(any(e["kind"] == "budget.over_budget_press" for e in self.store.since(0)))

    def test_switch_off_allows_agent_starts_jay_presses_and_reminders_at_100_percent(self):
        self.daemon.budget_holds_on = False
        self.budget(100)
        self.daemon.cfg["budgets"] = {"company": {"monthly_usd": 0}}
        agent = dict(JSON, **{"x-ccd-actor": "agent:coordinator"})
        r = self.post("/api/tasks", {"project": "samvision", "title": "Low", "priority": "LOW"}, agent)
        self.assertEqual(r.status_code, 201, r.text)
        key = r.json()["key"]
        r = self.post(f"/api/tasks/{key}/work/role", {"role": "implementer", "model": "fable-5"},
                      dict(JSON, **{"x-ccd-actor": "agent:implementer"}))
        self.assertEqual(r.status_code, 200, r.text)
        self.tickets.create("samvision", "Other low", number=56, priority="LOW")
        dev = self.dev()
        with tempfile.TemporaryDirectory() as root:
            self.daemon.work = workmode.WorkMode(root + "/work.json")
            self.daemon.night = nightshift.NightShift(root)
            with mock.patch.object(self.daemon, "_to_coordinator", return_value="lead"):
                for path in ("check", "ui-test"):
                    r = self.post(f"/api/tasks/{path}", {"project": "samvision"}, dev)
                    self.assertEqual(r.status_code, 200, r.text)
                    self.assertNotIn("needsApproval", r.json())
            prompt = "╭" + "─" * 20 + "╮\n│ > " + " " * 16 + "│\n╰" + "─" * 20 + "╯"
            self.fake.tails["wE:p2"] = prompt
            self.assertEqual(self.client.put("/api/work-mode/projects/samvision", json={"on": True},
                                             headers=dev).status_code, 200)
            self.daemon.work.state["samvision"]["idleSince"] = time.time() - 3600
            self.client.portal.call(self.daemon.work_tick)
            r = self.post("/api/tasks/night-shift", {"project": "samvision"}, dev)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn("needsApproval", r.json())
            self.daemon.night.state["samvision"]["idleSince"] = time.time() - 3600
            self.client.portal.call(self.daemon.night_tick)
            r = self.post("/api/action/dispatch", {"project": "samvision", "taskId": "SV-056", "verb": "verify"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn("needsApproval", r.json())
            prompts = [params["text"] for method, params in self.fake.calls if method == "agent.prompt"]
            self.assertTrue(any("Work mode" in text and "SV-056" in text for text in prompts))
            self.assertTrue(any("Night shift continues" in text for text in prompts))
            self.daemon.night = None
