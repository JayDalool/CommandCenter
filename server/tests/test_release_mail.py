"""Release email (CC-078, ccd/releasemail.py): one digest per live app, 24 h before its window, never twice, over
verified TLS, from a mail.env that only Jay's user can read. Synthetic data only: a fake SMTP, fake tickets, a
made-up address on a reserved domain. Nothing here opens a socket."""
import asyncio
import datetime
import json
import os
import re
import ssl
import smtplib
import tempfile
import threading
import unittest
import unittest.mock
import zoneinfo
from pathlib import Path
from unittest import mock

from ccd import notify, release, releasemail
from ccd.pipeline import Pipeline
from ccd.release import Release
from ccd.store import Store
from ccd.tasks import TaskStore

WPG = zoneinfo.ZoneInfo("America/Winnipeg")
ADDR = "jay-test@example.invalid"
PASSWORD = "pw-synthetic-0451"
ENV = {"MAIL_HOST": "smtp.example.invalid", "MAIL_PORT": "465", "MAIL_USER": "ccd-test", "MAIL_PASSWORD": PASSWORD,
       "MAIL_FROM": "ccd-test@example.invalid", "MAIL_TO": ADDR}
PROJECTS = [{"key": "samvision", "name": "SamVision", "prefix": "SV"}, {"key": "gyst", "name": "GYST", "prefix": "GYST"}]


def at(d, hh=0, mm=0, month=11, tz=WPG):
    return datetime.datetime(2026, month, d, hh, mm, tzinfo=tz).timestamp()


# 2026-11-18 is a Wednesday: the default window is Wed 22:00, so the digest is due Tue 11-17 22:00.
WED = at(18, 22)
DUE = at(17, 22)


def run(coro):
    return asyncio.run(coro)


class Dirty:
    def set(self):
        pass


class FakeDaemon:
    def __init__(self, store, ts, pipeline, releases):
        self.store, self.ts, self.pipeline, self.releases = store, ts, pipeline, releases
        self.events = []
        self._stopping = False
        self._dirty = Dirty()
        self.tasks = None

    def _event(self, source, kind, text="", **kw):
        self.events.append((kind, text, kw))

    def _projects(self):
        return [{"key": p["key"]} for p in PROJECTS]

    def state(self):
        return {"needs": [], "blocked": [], "projects": []}


class Server:
    """What the fake SMTP records, and where it fails."""

    def __init__(self):
        self.sent = []          # raw messages accepted
        self.calls = []         # (step, detail)
        self.fail = None        # connect | tls | login | rcpt | data | cert
        self.starttls = True
        self.threads = []
        self.on_mail = None
        self.ctor = []


def fake_smtp_for(server):
    class Fake:
        def __init__(self, host, port, timeout=None, context=None):
            if server.fail == "connect":
                raise OSError(f"cannot reach {host}")
            if server.fail == "cert":
                raise ssl.SSLCertVerificationError("certificate verify failed")
            server.ctor.append({"host": host, "port": port, "timeout": timeout, "context": context})
            server.threads.append(threading.current_thread())

        def ehlo(self):
            server.calls.append(("ehlo", None))

        def has_extn(self, name):
            return server.starttls

        def starttls(self, context=None):
            server.calls.append(("starttls", context))

        def login(self, user, password):
            if server.fail == "login":
                raise smtplib.SMTPAuthenticationError(535, b"authentication failed for " + ADDR.encode())
            server.calls.append(("login", user))

        def mail(self, frm):
            server.calls.append(("mail", frm))
            if server.on_mail:
                server.on_mail()
            return 250, b"ok"

        def rcpt(self, to):
            server.calls.append(("rcpt", to))
            if server.fail == "rcpt":
                return 550, b"no such user " + to.encode()
            return 250, b"ok"

        def data(self, msg):
            server.calls.append(("data", None))
            if server.fail == "data":
                raise smtplib.SMTPServerDisconnected("connection lost during DATA")
            server.sent.append(msg)
            return 250, b"queued"

        def quit(self):
            server.calls.append(("quit", None))
    return Fake


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ccd-mail-")
        self.t = [DUE]
        self.server = Server()
        fake = fake_smtp_for(self.server)
        for name in ("SMTP_SSL", "SMTP"):
            p = mock.patch.object(releasemail.smtplib, name, fake)
            p.start()
            self.addCleanup(p.stop)
        self.env_path = os.path.join(self.tmp, "mail.env")
        self.write_env()
        self.store = Store(os.path.join(self.tmp, "ccd.db"))
        self.ts = TaskStore(":memory:", PROJECTS)
        self.pipe = Pipeline(self.ts)
        self.rel = Release(os.path.join(self.tmp, "release.json"))
        self.pipe.releases = self.rel
        self.rel.set_live("samvision", True)
        self.d = FakeDaemon(self.store, self.ts, self.pipe, self.rel)
        self.slack_posts = []
        self.pushes = []
        self.n = self.notifier()
        self.n.update_settings({"releaseMail": True})

    def notifier(self, conf=None):
        slack = mock.Mock()
        slack.post.side_effect = lambda *a, **k: self.slack_posts.append(a) or {"ok": True, "ts": "1.0"}
        slack.scopes = None
        return notify.Notifier(self.d, {"notify": {"slack": dict({"jay_member_id": "U0JAY0001"}, **(conf or {}))}},
                               slack=slack, ntfy=lambda *a, **k: self.pushes.append(a), clock=lambda: self.t[0],
                               env_path=os.path.join(self.tmp, "none.env"), mail_env_path=self.env_path)

    def write_env(self, **over):
        env = dict(ENV, **over)
        with open(self.env_path, "w") as f:
            f.write("".join(f"{k}={v}\n" for k, v in env.items() if v is not None))
        os.chmod(self.env_path, 0o600)

    def tick(self, when=None):
        if when is not None:
            self.t[0] = when
        run(self.n.tick())

    def ticket(self, project, title, status="VERIFYING", merge_at=None, deploy=None):
        t, _ = self.ts.create(project, title)
        self.ts.db.execute("UPDATE tickets SET status=? WHERE key=?", (status, t["key"]))
        self.ts.db.execute("INSERT INTO ticket_work(ticket_id, merge, deploy, updated_at) VALUES (?,?,?,0)",
                           (t["id"], json.dumps({"at": merge_at}) if merge_at else None,
                            json.dumps(deploy) if deploy else None))
        return t["key"]

    def rows(self, project="samvision"):
        return self.n.mail.ledger(project)

    def body(self, i=-1):
        import email
        m = email.message_from_bytes(self.server.sent[i])
        return m["Subject"], m.get_payload(decode=True).decode()

    def wipe_notifier(self):
        """A restart: a new Notifier on the same stores."""
        self.n = self.notifier()
        return self.n


class DueTime(Base):
    def test_one_email_at_the_due_time_even_inside_quiet_hours(self):
        self.tick(DUE - 60)
        self.assertEqual(self.server.sent, [])
        self.assertTrue(notify.in_quiet(self.n.settings, DUE))      # 22:00 is quiet hours: the mail still goes
        self.tick(DUE)
        self.assertEqual(len(self.server.sent), 1)
        self.assertEqual([c for c in self.server.calls if c[0] in ("mail", "rcpt")],
                         [("mail", ENV["MAIL_FROM"]), ("rcpt", ADDR)])
        self.tick(DUE + 600)
        self.tick(WED - 1)
        self.assertEqual(len(self.server.sent), 1)
        self.assertEqual(self.rows()[0]["state"], "delivered")

    def test_a_project_that_is_not_live_gets_none(self):
        self.rel.set_live("samvision", False)
        self.tick(DUE)
        self.assertEqual(self.server.sent, [])
        self.assertEqual(self.rows(), [])

    def test_release_email_off_sends_nothing(self):
        self.n.update_settings({"releaseMail": False})
        self.tick(DUE)
        self.assertEqual(self.server.sent, [])

    def test_a_sunday_window_across_the_clock_change_is_due_the_evening_before_on_the_wall_clock(self):
        chi = zoneinfo.ZoneInfo("America/Chicago")
        w = dict(release.DEFAULT_WINDOW, weekday=0, tz="America/Chicago")
        after = at(1, 22, month=11, tz=chi)                    # Sunday 22:00, after the 2026-11-01 change
        before = at(31, 22, month=10, tz=chi)                   # Saturday 22:00, still daylight time
        self.assertNotEqual(datetime.datetime.fromtimestamp(before, chi).utcoffset(),
                            datetime.datetime.fromtimestamp(after, chi).utcoffset())
        W, due, _ = releasemail.ReleaseMail.due_window(w, before - 3600)
        self.assertEqual((W, due), (after, before))
        self.assertNotEqual(after - before, 24 * 3600)          # 25 h of real time, 24 h on the clock

    def test_catch_up_after_a_missed_due_time_sends_one_late_digest(self):
        self.tick(at(18, 10))                                   # ccd was down at the due time
        self.assertEqual(len(self.server.sent), 1)
        self.tick(at(18, 21))
        self.assertEqual(len(self.server.sent), 1)

    def test_a_started_window_is_never_mailed(self):
        self.tick(WED + 60)
        self.assertEqual(self.server.sent, [])

    def test_switched_on_inside_the_24_hours_sends_one(self):
        self.n.update_settings({"releaseMail": False})
        self.tick(at(18, 8))
        self.n.update_settings({"releaseMail": True})
        self.tick(at(18, 20))
        self.assertEqual(len(self.server.sent), 1)

    def test_live_switched_on_inside_the_24_hours_sends_one(self):
        self.rel.set_live("samvision", False)
        self.tick(at(18, 8))
        self.rel.set_live("samvision", True)
        self.tick(at(18, 20))
        self.assertEqual(len(self.server.sent), 1)


class Content(Base):
    def test_three_headings_in_order_with_none_for_an_empty_one(self):
        self.tick(DUE)
        subject, body = self.body()
        self.assertEqual(subject, "SamVision release Wed 2026-11-18 22:00 EST: 0 scheduled")
        heads = [body.index(h) for h in releasemail.SECTIONS]
        self.assertEqual(heads, sorted(heads))
        self.assertEqual(body.count("None"), 3)

    def test_tickets_land_in_the_right_section_and_every_line_starts_with_its_key(self):
        merged_before = self.ticket("samvision", "Merged Tuesday morning", merge_at=at(17, 9))
        merged_after_cutoff = self.ticket("samvision", "Merged Wednesday afternoon", merge_at=at(18, 13))
        urgent = self.ticket("samvision", "Urgent one", merge_at=at(17, 9),
                             deploy={"env": "live", "requestedAt": at(17, 9), "urgent": True})
        requested = self.ticket("samvision", "Deploy asked for", merge_at=at(17, 8),
                                deploy={"env": "live", "requestedAt": at(17, 9), "approvedAt": None})
        later = self.ticket("samvision", "Merged too late, deploy asked", merge_at=at(18, 13),
                            deploy={"env": "live", "requestedAt": at(18, 13)})
        done = self.ticket("samvision", "Verified and closed", status="DONE", merge_at=at(10, 9),
                           deploy={"env": "live", "requestedAt": at(10, 9), "result": "pass", "deployedAt": at(15, 22)})
        old = self.ticket("samvision", "Verified long ago", status="DONE", merge_at=at(1, 9),
                          deploy={"env": "live", "requestedAt": at(1, 9), "result": "pass", "deployedAt": at(3, 22)})
        self.tick(DUE)
        subject, body = self.body()
        parts = re.split(r"^(?=Scheduled this|Verified in|Held)", body, flags=re.M)
        scheduled, verified, held = parts[1], parts[2], parts[3]
        for k in (merged_before, requested):
            self.assertIn(k, scheduled)
        for k in (merged_after_cutoff, urgent, later, done, old):
            self.assertNotIn(k, scheduled)
        self.assertIn(done, verified)
        self.assertNotIn(old, verified)         # before the first digest's one-week look-back
        self.assertIn(later, held)
        self.assertIn("2 scheduled", subject)
        for line in body.splitlines():
            if line.startswith("  ") and "None" not in line:
                self.assertRegex(line.strip(), r"^(SV|GYST)-\d+")
        self.assertEqual(self.rows()[0]["listed"]["scheduled"], sorted([merged_before, requested],
                         key=lambda k: int(k.split("-")[1])))

    def test_verified_since_the_last_digest_reads_closed_tickets_and_starts_at_the_last_delivery(self):
        self.tick(DUE)                                      # first digest, delivered at DUE
        sent_at = self.rows()[0]["sentAt"]
        before = self.ticket("samvision", "Verified before the last digest", status="DONE", merge_at=at(10, 9),
                             deploy={"env": "live", "requestedAt": at(10), "result": "pass", "deployedAt": sent_at - 3600})
        after = self.ticket("samvision", "Verified after it", status="DONE", merge_at=at(10, 9),
                            deploy={"env": "live", "requestedAt": at(10), "result": "pass", "deployedAt": sent_at + 3600})
        self.tick(at(24, 22))
        _, body = self.body()
        self.assertIn(after, body)
        self.assertNotIn(before, body)

    def test_the_footer_takes_the_cutoff_from_the_window_not_from_noon(self):
        self.rel.set_window(3, "10:00")                     # a morning window opens before noon: its start is the cutoff
        self.tick(at(17, 10))
        _, body = self.body()
        self.assertIn("Changes merged before Wed 2026-11-18 10:00 EST also join this release", body)
        self.assertNotIn("12:00", body)
        self.assertIn("Go Live lists them", body)

    def test_a_client_project_shows_keys_only(self):
        self.rel.set_live("gyst", True)
        self.n = self.notifier({"client_projects": ["gyst"]})
        self.n.update_settings({"releaseMail": True})
        key = self.ticket("gyst", "Quarterly tax filing helper", merge_at=at(17, 9))
        self.tick(DUE)
        self.assertEqual(len(self.server.sent), 2)
        for raw in self.server.sent:
            import email
            m = email.message_from_bytes(raw)
            text = m["Subject"] + m.get_payload(decode=True).decode()
            if "GYST" in m["Subject"]:
                self.assertIn(key, text)
                self.assertNotIn("Quarterly", text)
                self.assertNotIn("tax", text)


class NeverTwice(Base):
    def test_a_restart_and_later_ticks_send_nothing_more(self):
        self.tick(DUE)
        self.wipe_notifier().update_settings({"releaseMail": True})
        self.tick(DUE + 3600)
        self.tick(WED - 1)
        self.assertEqual(len(self.server.sent), 1)

    def test_a_window_moved_within_the_release_or_earlier_sends_nothing(self):
        self.tick(DUE)
        self.rel.set_window(3, "22:30")
        self.tick(DUE + 60)
        self.rel.set_window(3, "20:00")
        self.tick(DUE + 120)
        self.rel.set_window(2, "22:00")                     # Tuesday, earlier than the mailed window
        self.tick(DUE + 180)
        self.assertEqual(len(self.server.sent), 1)

    def test_moved_to_a_later_weekday_before_the_sent_window_ends_gets_one_digest_for_the_new_window(self):
        self.tick(DUE)
        self.rel.set_window(4, "22:00")                     # Thursday
        self.tick(DUE + 60)                                 # the Thursday digest is not due until Wednesday 22:00
        self.assertEqual(len(self.server.sent), 1)
        self.tick(at(18, 22))
        self.assertEqual(len(self.server.sent), 2)
        self.assertEqual(self.rows()[0]["window"], at(19, 22))
        self.tick(at(18, 23))
        self.wipe_notifier().update_settings({"releaseMail": True})
        self.tick(at(19, 8))
        self.assertEqual(len(self.server.sent), 2)

    def test_the_next_week_gets_its_own_digest(self):
        self.tick(DUE)
        self.tick(at(19, 1))                                # the window has ended
        self.assertEqual(len(self.server.sent), 1)
        self.tick(at(24, 22))
        self.assertEqual(len(self.server.sent), 2)
        self.assertEqual([r["window"] for r in self.rows()], [at(25, 22), WED])


class Failures(Base):
    def test_a_definite_failure_is_retried_once_after_300_s_and_the_alert_clears(self):
        self.server.fail = "rcpt"
        self.tick(DUE)
        r = self.rows()[0]
        self.assertEqual((r["state"], r["attempts"], r["uncertain"]), ("failed", 1, False))
        self.assertEqual([a["text"] for a in self.n.mail.alerts()], ["SamVision release email failed, retrying once"])
        self.assertTrue(any(k == "notify.failed" for k, _, _ in self.d.events))
        self.assertEqual(self.n.public()["mail"]["last"]["state"], "failed")
        self.tick(DUE + 299)
        self.assertEqual(len(self.server.calls) and self.rows()[0]["attempts"], 1)
        self.server.fail = None
        self.tick(DUE + 300)
        self.assertEqual((self.rows()[0]["state"], self.rows()[0]["attempts"]), ("delivered", 2))
        self.assertEqual(self.n.mail.alerts(), [])
        self.assertEqual(len(self.server.sent), 1)
        self.assertEqual(self.rows()[0]["messageId"], f"<release-samvision-{int(WED)}@commandcenter>")

    def test_a_second_refusal_is_final_with_no_third_try(self):
        self.server.fail = "rcpt"
        self.tick(DUE)
        self.tick(DUE + 300)
        self.assertEqual(self.rows()[0]["attempts"], 2)
        self.assertEqual([a["text"] for a in self.n.mail.alerts()], ["SamVision release email failed twice, not sent"])
        self.tick(DUE + 900)
        self.tick(DUE + 3600)
        self.assertEqual(self.rows()[0]["attempts"], 2)
        self.assertEqual(self.server.sent, [])

    def test_no_retry_at_or_after_the_window_start(self):
        self.server.fail = "rcpt"
        self.tick(DUE)
        self.server.fail = None
        self.tick(WED)
        self.tick(WED + 600)
        self.assertEqual((self.rows()[0]["attempts"], self.server.sent), (1, []))

    def test_a_connection_lost_during_data_is_uncertain_and_never_resent(self):
        self.server.fail = "data"
        self.tick(DUE)
        r = self.rows()[0]
        self.assertEqual((r["state"], r["uncertain"]), ("failed", True))
        self.assertEqual([a["text"] for a in self.n.mail.alerts()],
                         ["SamVision release email may not have been sent, not retried"])
        self.server.fail = None
        self.tick(DUE + 300)
        self.tick(DUE + 3600)
        self.wipe_notifier().update_settings({"releaseMail": True})
        self.tick(DUE + 7200)
        self.assertEqual((self.server.sent, self.rows()[0]["attempts"]), ([], 1))

    def test_a_row_left_in_sending_becomes_uncertain_at_start_and_is_never_resent(self):
        self.store.put("release_mail:samvision", [{
            "window": WED, "due": DUE, "state": "sending", "uncertain": False, "attempts": 1, "at": DUE,
            "sentAt": None, "messageId": "<x@y>", "error": None, "listed": {}}])
        n = self.wipe_notifier()
        n.update_settings({"releaseMail": True})
        r = n.mail.ledger("samvision")[0]
        self.assertEqual((r["state"], r["uncertain"]), ("failed", True))
        self.assertEqual(len(n.mail.alerts()), 1)
        self.tick(DUE + 600)
        self.assertEqual(self.server.sent, [])

    def test_the_ledger_row_is_in_the_database_as_sending_before_mail_from(self):
        seen = []

        def check():
            rows, _ = self.store.get("release_mail:samvision")
            seen.append(rows[0]["state"])
        self.server.on_mail = check
        self.tick(DUE)
        self.assertEqual(seen, ["sending"])
        self.assertEqual(self.store.get("release_mail:samvision")[0][0]["state"], "delivered")

    def test_a_certificate_error_and_a_refused_login_are_definite_failures(self):
        for fail in ("cert", "login", "connect"):
            with self.subTest(fail=fail):
                self.rows().clear()
                self.n.mail._save("samvision")
                self.server.fail = fail
                self.tick(DUE)
                r = self.rows()[0]
                self.assertEqual((r["state"], r["uncertain"]), ("failed", False))

    def test_the_address_and_password_appear_nowhere_after_a_refusal_that_names_them(self):
        self.server.fail = "rcpt"
        with self.assertLogs("ccd.notify", level="WARNING") as logs:
            self.tick(DUE)
            self.tick(DUE + 300)
        kv = json.dumps(self.store.db.execute("SELECT key, value FROM kv").fetchall())
        events = json.dumps(self.d.events, default=str)
        alerts = json.dumps(self.n.mail.alerts())
        public = json.dumps(self.n.public())
        for where in (kv, events, alerts, public, "\n".join(logs.output)):
            self.assertNotIn(ADDR, where)
            self.assertNotIn(PASSWORD, where)
            self.assertNotIn("jay-test", where)

    def test_a_mail_step_that_raises_does_not_stop_the_needs_and_a_slack_failure_does_not_stop_the_mail(self):
        self.n.update_settings({"slack": True})
        self.d.needs_list = []
        called = []

        async def boom():
            raise RuntimeError("smtp exploded")

        async def needs():
            called.append("needs")

        async def summaries():
            called.append("summaries")
        self.n.mail.run, real = boom, self.n.mail.run
        self.n.check_needs = needs
        self.n.summaries = summaries
        self.tick(DUE)
        self.assertEqual(called, ["needs", "summaries"])
        self.assertTrue(any("release mail" in str(e) for e in self.d.events))
        self.n.mail.run = real
        self.assertIn("summaries", called)

        async def slack_down():
            raise RuntimeError("slack down")
        self.n.check_needs = slack_down
        self.tick(DUE + 10)
        self.assertEqual(len(self.server.sent), 1)


class Transport(Base):
    def test_port_465_uses_implicit_tls_with_a_verifying_context_a_timeout_and_a_worker_thread(self):
        self.tick(DUE)
        (c,) = self.server.ctor
        self.assertEqual((c["host"], c["port"], c["timeout"]), (ENV["MAIL_HOST"], 465, 30))
        self.assertTrue(c["context"].check_hostname)
        self.assertEqual(c["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertNotIn("starttls", [s for s, _ in self.server.calls])
        self.assertTrue(all(t is not threading.main_thread() for t in self.server.threads))

    def test_port_587_must_offer_starttls_and_then_uses_a_verifying_context(self):
        self.write_env(MAIL_PORT="587")
        self.server.starttls = False
        self.tick(DUE)
        self.assertEqual((self.server.sent, self.rows()[0]["state"]), ([], "failed"))
        self.assertNotIn("login", [s for s, _ in self.server.calls])      # the password never went in clear
        self.server.starttls = True
        self.tick(DUE + 300)
        self.assertEqual(len(self.server.sent), 1)
        ctx = [c for s, c in self.server.calls if s == "starttls"][0]
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)

    def test_any_other_port_is_a_config_error_and_nothing_is_opened(self):
        self.write_env(MAIL_PORT="25")
        self.tick(DUE)
        self.assertEqual((self.server.ctor, self.server.sent), ([], []))
        self.assertIn("465 or 587", self.n.public()["mail"]["error"])

    def test_a_group_readable_mail_env_is_refused(self):
        os.chmod(self.env_path, 0o640)
        self.tick(DUE)
        self.assertEqual((self.server.ctor, self.server.sent), ([], []))
        self.assertIn("chmod 600", self.n.public()["mail"]["error"])
        os.chmod(self.env_path, 0o600)
        self.tick(DUE + 60)                                  # fixed in time: it still goes, before the window
        self.assertEqual(len(self.server.sent), 1)

    def test_a_mail_env_owned_by_another_user_is_refused(self):
        with mock.patch.object(notify.os, "getuid", return_value=os.getuid() + 1):
            self.tick(DUE)
            error = self.n.public()["mail"]["error"]
        self.assertEqual(self.server.sent, [])
        self.assertIn("belong to the user", error)

    def test_a_mail_env_that_is_a_link_is_refused(self):
        real = os.path.join(self.tmp, "real.env")
        os.rename(self.env_path, real)
        os.symlink(real, self.env_path)
        self.tick(DUE)
        self.assertEqual(self.server.sent, [])

    def test_two_recipients_are_refused(self):
        for to in (f"{ADDR},other@example.invalid", f"{ADDR} other@example.invalid", f"{ADDR};x@example.invalid"):
            self.write_env(MAIL_TO=to)
            self.tick(DUE)
            self.assertEqual(self.server.sent, [], to)
            self.assertEqual(self.n.public()["mail"]["error"], "MAIL_TO must be exactly one address")

    def test_no_mail_env_means_not_configured_and_nothing_sent(self):
        os.unlink(self.env_path)
        self.tick(DUE)
        m = self.n.public()["mail"]
        self.assertEqual((m["configured"], self.server.sent), (False, []))
        self.assertEqual(m["error"], "No mail settings on jay-server (mail.env)")
        self.assertEqual(len(self.n.mail.alerts()), 1)       # Jay sees that a due digest could not go

    def test_a_test_email_reports_true_or_false_and_leaves_no_ledger_row(self):
        r = run(self.n.send_test())
        self.assertEqual((r["mail"], r["slack"], r["ntfy"]), (True, False, False))
        self.assertEqual(self.rows(), [])
        self.server.fail = "login"
        self.assertFalse(run(self.n.send_test())["mail"])
        self.n.update_settings({"releaseMail": False})
        self.assertFalse(run(self.n.send_test())["mail"])


class Codex1(Base):
    """Codex review round 1 of CC-078."""

    def two_apps(self):
        self.rel.set_live("gyst", True)

    def test_switching_release_email_off_during_one_send_stops_the_next_app(self):
        self.two_apps()
        self.server.on_mail = lambda: self.n.update_settings({"releaseMail": False})
        self.tick(DUE)
        self.assertEqual(len(self.server.sent), 1)

    def test_an_app_is_re_checked_against_the_clock_so_nothing_goes_at_the_window_start(self):
        self.two_apps()
        self.server.on_mail = lambda: self.t.__setitem__(0, WED)      # a slow send carries the batch to the start
        self.tick(WED - 1)
        self.assertEqual(len(self.server.sent), 1)

    def test_only_a_regular_owner_only_file_is_read_and_every_other_kind_is_a_sanitized_error(self):
        os.unlink(self.env_path)
        os.mkdir(self.env_path, 0o700)
        self.assertIn("regular file", self.n.public()["mail"]["error"])
        os.rmdir(self.env_path)
        os.mkfifo(self.env_path, 0o600)                                 # opening it would block the event loop
        self.assertIn("regular file", self.n.public()["mail"]["error"])
        os.unlink(self.env_path)
        self.write_env()
        os.chmod(self.env_path, 0o000)
        self.assertIn("could not be read", self.n.public()["mail"]["error"])
        os.chmod(self.env_path, 0o600)
        with open(self.env_path, "wb") as f:
            f.write(b"\xff\xfe=\x80\n")
        os.chmod(self.env_path, 0o600)
        self.assertIn("could not be read", self.n.public()["mail"]["error"])
        self.tick(DUE)
        self.assertEqual(self.server.sent, [])

    def test_mail_env_symlink_0644_and_a_swapped_file_are_refused_on_the_open_file(self):
        # CC-091: the mail.env caller goes through the same single-open reader.
        os.unlink(self.env_path)
        real = os.path.join(self.tmp, "real.env")
        with open(real, "w") as f:
            f.write("MAIL_HOST=h\n")
        os.chmod(real, 0o600)
        os.symlink(real, self.env_path)
        self.assertIn("not a link", self.n.public()["mail"]["error"])
        os.unlink(self.env_path)
        self.write_env()
        os.chmod(self.env_path, 0o644)
        self.assertIn("chmod 600", self.n.public()["mail"]["error"])
        real_open = os.open

        def swap_after_open(path, *a, **kw):
            fd = real_open(path, *a, **kw)
            os.unlink(self.env_path)
            with open(self.env_path, "w") as f:
                f.write("MAIL_HOST=h\n")
            os.chmod(self.env_path, 0o600)       # a clean file swapped in must not rescue the 0644 one
            return fd
        with mock.patch.object(os, "open", swap_after_open):
            conf, error = self.n.mail.config()
        self.assertIsNone(conf)
        self.assertIn("chmod 600", error)

    def test_the_runbooks_mail_env_example_is_accepted_as_written(self):
        text = (Path(__file__).resolve().parents[2] / "docs" / "runbooks" / "slack-and-ntfy.md").read_text()
        block = re.search(r"```\n(MAIL_HOST=.*?)```", re.sub(r"(?m)^   ", "", text), re.S).group(1)
        with open(self.env_path, "w") as f:
            f.write(block.replace("MAIL_USER=...", "MAIL_USER=u").replace("MAIL_PASSWORD=...", "MAIL_PASSWORD=p"))
        os.chmod(self.env_path, 0o600)
        conf, error = self.n.mail.config()
        self.assertIsNone(error)
        self.assertEqual((conf["port"], conf["to"], conf["password"]), (465, "you@example.com", "p"))


class Switch(Base):
    def test_off_by_default_and_validated(self):
        self.assertFalse(notify.SETTINGS_DEFAULTS["releaseMail"])
        with self.assertRaises(ValueError):
            self.n.update_settings({"releaseMail": "yes"})

    def test_only_release_email_on_runs_the_mail_step_and_calls_neither_slack_nor_ntfy(self):
        self.assertEqual((self.n.settings["slack"], self.n.settings["ntfy"]), (False, False))
        self.tick(DUE)
        self.assertEqual((len(self.server.sent), self.slack_posts, self.pushes), (1, [], []))


class ReadOnly(Base):
    def test_a_digest_changes_no_ticket_state_and_the_source_names_no_deploy_step(self):
        self.ticket("samvision", "Merged", merge_at=at(17, 9))
        self.ticket("samvision", "Asked", merge_at=at(17, 9), deploy={"env": "live", "requestedAt": at(17, 9)})

        def dump():
            return self.ts.db.execute("SELECT * FROM ticket_work ORDER BY ticket_id").fetchall(), \
                self.ts.db.execute("SELECT key, status FROM tickets ORDER BY id").fetchall(), \
                self.ts.db.execute("SELECT COUNT(*) FROM ticket_events").fetchone()
        from ccd.daemon import Daemon
        from .helpers import cfg
        real = Daemon(cfg(meter={"enabled": False}), Store(os.path.join(self.tmp, "real.db")), None, tasks=self.ts)
        gated = self.ticket("samvision", "Waiting for Go Live", merge_at=at(17, 9),
                            deploy={"env": "live", "requestedAt": at(17, 9)})
        self.ts.db.execute("UPDATE ticket_work SET gate='deploy' WHERE ticket_id=(SELECT id FROM tickets WHERE key=?)",
                           (gated,))
        review = real.go_live_review("samvision")
        self.assertEqual([a["key"] for a in review["approves"]], [gated])
        before = dump()
        self.tick(DUE)
        self.assertEqual(real.go_live_review("samvision"), review)
        self.assertEqual(len(self.server.sent), 1)
        self.assertEqual(dump(), before)
        src = Path(releasemail.__file__).read_text()
        for word in ("confirm", "deploy_go", "deployed", "deploy_request", "act_go_live"):
            self.assertNotIn(word, src)



# ----- CC-088: pull a digest item by Slack reply -----

JAY = "U0JAY0001"
TEAM = "T0TEAM001"
MORNING = at(18, 7)          # quiet hours end on Wed 11-18: the Slack list for the Tue 22:00 digest goes now
GN = "GYST / LifeOps"        # the registry's name for gyst


class FakeSlack:
    """A Slack that records every post; ts are distinct so each post is its own thread."""

    def __init__(self, posts):
        self.posts, self.n, self.scopes = posts, 0, None

    def post(self, channel, text, thread_ts=None, as_=None, broadcast=False):
        self.n += 1
        self.posts.append({"channel": channel, "text": text, "thread": thread_ts, "ts": f"{self.n}.0"})
        return {"ok": True, "ts": f"{self.n}.0"}

    def dm(self, user):
        return "DJAY"

    def channels(self):
        return {"cto": "CCTO", "samvision": "CSV", "gyst": "CGY"}


class Night:
    def __init__(self):
        self.state = {}

    def get(self, project):
        return dict(self.state.get(project) or {})

    def went_live(self, project, keys=(), now=None):
        self.state.setdefault(project, {}).update(goLiveAt=now, goLiveKeys=list(keys))


class PullBase(Base):
    def setUp(self):
        super().setUp()
        self.d.night = Night()
        self.rel.set_live("gyst", True)
        self.n.update_settings({"slack": True})
        self.g12 = self.ticket_n("gyst", 12, "Export to CSV", merge_at=at(17, 9))
        self.g13 = self.ticket_n("gyst", 13, "Budget view", merge_at=at(17, 10))
        self.g14 = self.ticket_n("gyst", 14, "Held for later", merge_at=at(18, 13),       # after the noon cutoff
                                 deploy={"env": "live", "requestedAt": at(18, 13)})
        self.g15 = self.ticket_n("gyst", 15, "Shipped last week", status="DONE", merge_at=at(10, 9),
                                 deploy={"env": "live", "requestedAt": at(10, 9), "result": "pass",
                                         "deployedAt": at(16)})
        self.mid = {}

    def notifier(self, conf=None):
        slack_conf = dict({"jay_member_id": JAY, "team_id": TEAM}, **(conf or {}))
        n = notify.Notifier(self.d, {"notify": {"slack": slack_conf}},
                            slack=FakeSlack(self.slack_posts), ntfy=lambda *a, **k: self.pushes.append(a),
                            clock=lambda: self.t[0], env_path=os.path.join(self.tmp, "none.env"),
                            mail_env_path=self.env_path)
        n.summaries = mock.AsyncMock()          # the morning channel summaries are not what these tests are about
        return n

    def ticket_n(self, project, number, title, merge_at=None, deploy=None, status="VERIFYING"):
        t, _ = self.ts.create(project, title, number=number)
        self.ts.db.execute("UPDATE tickets SET status=? WHERE key=?", (status, t["key"]))
        self.ts.db.execute("INSERT INTO ticket_work(ticket_id, merge, deploy, updated_at) VALUES (?,?,?,0)",
                           (t["id"], json.dumps({"at": merge_at}) if merge_at else None,
                            json.dumps(deploy) if deploy else None))
        return t["key"]

    def listed(self):
        """Digest at its due time, then the Slack list when quiet hours end. Returns the GYST list's post."""
        self.tick(DUE)
        self.tick(MORNING)
        return next(p for p in self.slack_posts if p["text"].startswith(f"*{GN} release"))

    def say(self, text, thread=None, user=JAY, team=TEAM, channel="DJAY", **extra):
        self.say_n = getattr(self, "say_n", 100) + 1
        ev = dict({"type": "message", "user": user, "text": text, "channel": channel, "ts": f"{self.say_n}.0",
                   "team": team}, **extra)
        if thread:
            ev["thread_ts"] = thread
        return run(self.n.on_slack({"team_id": team, "event_id": f"Ev{self.say_n}", "event": ev}))

    def gyst(self):
        return self.rows("gyst")[0]

    def mails(self):
        import email
        return [email.message_from_bytes(raw) for raw in self.server.sent]

    def corrections(self):
        return [m for m in self.mails() if m["Subject"].startswith("Correction")]

    def work_dump(self):
        return self.ts.db.execute("SELECT * FROM ticket_work ORDER BY ticket_id").fetchall(), \
            self.ts.db.execute("SELECT key, status FROM tickets ORDER BY id").fetchall()

    def thread_replies(self, ts):
        return [p["text"] for p in self.slack_posts if p["thread"] == ts]


class SlackList(PullBase):
    def test_c5_one_dm_per_live_app_after_quiet_hours_with_the_listed_keys(self):
        self.tick(DUE)
        self.assertEqual(len(self.server.sent), 2)
        self.tick(DUE + 60)
        self.tick(MORNING - 60)                                     # Tue 22:00 digest: quiet until 07:00
        self.assertEqual(self.slack_posts, [])
        self.tick(MORNING)
        self.assertEqual(len(self.slack_posts), 2)
        post = next(p for p in self.slack_posts if p["text"].startswith(f"*{GN} release"))
        self.assertEqual(post["channel"], "DJAY")
        self.assertIsNone(post["thread"])
        self.assertEqual(self.gyst()["listed"]["scheduled"], [self.g12, self.g13])
        for key in self.gyst()["listed"]["scheduled"]:
            self.assertIn(key, post["text"])
        self.assertIn("Export to CSV", post["text"])
        self.assertNotIn(self.g14, post["text"])
        self.assertEqual(self.gyst()["slack"], {"state": "posted", "attempts": 1, "at": MORNING, "channel": "DJAY",
                                                "ts": post["ts"], "uncertain": False, "shown": [self.g12, self.g13]})
        self.tick(MORNING + 600)
        self.wipe_notifier()
        self.tick(MORNING + 1200)
        self.assertEqual(len(self.slack_posts), 2)                  # once, restart included

    def test_the_digest_footer_points_to_slack_only_when_slack_is_on(self):
        self.tick(DUE)
        self.assertIn("reply with its ticket ID in the Slack message", self.body()[1])
        self.n.update_settings({"slack": False})
        self.tick(at(24, 22))
        self.assertNotIn("Slack", self.body()[1])

    def test_never_after_the_window_ends_or_after_go_live_was_sent(self):
        self.tick(DUE)
        self.d.night.went_live("gyst", [], now=DUE + 60)
        self.tick(MORNING)
        self.assertEqual([p["text"][:14] for p in self.slack_posts], ["*SamVision rel"])
        self.d.night.state = {}
        self.n.update_settings({"slack": False})
        self.tick(MORNING + 60)
        self.n.update_settings({"slack": True})
        self.tick(WED + release.WINDOW_HOURS * 3600)
        self.assertEqual(len(self.slack_posts), 1)

    def test_a_failed_post_is_retried_once_then_raises_the_alert(self):
        self.tick(DUE)
        self.n._slack.post = mock.Mock(side_effect=notify.SlackError("channel_not_found"))
        self.tick(MORNING)
        self.assertEqual(self.gyst()["slack"]["state"], "failed")
        self.assertIn(f"{GN} release list not posted in Slack, retrying once",
                      [a["text"] for a in self.n.mail.alerts()])
        self.tick(MORNING + 299)
        self.assertEqual(self.gyst()["slack"]["attempts"], 1)
        self.tick(MORNING + 300)
        self.assertEqual(self.gyst()["slack"]["attempts"], 2)
        self.assertIn(f"{GN} release list not posted in Slack: pulls by Slack unavailable",
                      [a["text"] for a in self.n.mail.alerts()])
        self.tick(MORNING + 3600)
        self.assertEqual(self.gyst()["slack"]["attempts"], 2)

    def test_a_list_left_posting_at_a_restart_is_never_posted_again(self):
        self.tick(DUE)
        self.rows("gyst")[0]["slack"] = {"state": "posting", "attempts": 1, "at": MORNING, "channel": None, "ts": None,
                                         "uncertain": False}
        self.n.mail._save("gyst")
        self.wipe_notifier()
        self.assertEqual((self.gyst()["slack"]["state"], self.gyst()["slack"]["uncertain"]), ("failed", True))
        self.tick(MORNING + 600)
        self.assertFalse(any(p["text"].startswith(f"*{GN}") for p in self.slack_posts))

    def test_a_ledger_row_from_cc_078_loads_alerts_and_has_no_pulls(self):
        self.store.put("release_mail:gyst", [{"window": WED, "due": DUE, "state": "delivered", "uncertain": False,
                                              "attempts": 1, "at": DUE, "sentAt": DUE, "error": None,
                                              "messageId": f"<release-gyst-{int(WED)}@commandcenter>",
                                              "listed": {"scheduled": [self.g12], "verified": [], "held": []}}])
        self.wipe_notifier()
        self.assertEqual(self.n.mail.alerts(), [])
        self.assertEqual(releasemail.pulled(self.store, "gyst"), set())
        self.assertEqual(releasemail.pulled(self.store, "samvision"), set())
        self.assertEqual(self.n.mail.find_thread("DJAY", "1.0"), None)
        self.tick(MORNING)
        self.assertEqual(self.gyst()["slack"]["state"], "posted")


class Pull(PullBase):
    def test_c5_jays_reply_pulls_moves_it_to_held_and_one_correction_email_lists_it(self):
        post = self.listed()
        before = self.work_dump()
        self.assertEqual(self.g12, "GYST-012")
        r = self.say("GYST-12", thread=post["ts"])                 # as Jay types it, not as it is stored
        self.assertEqual(r["did"], "pulled")
        self.assertEqual(self.gyst()["pulls"], {self.g12: {"at": MORNING, "by": "jay:slack"}})
        reply = self.thread_replies(post["ts"])
        self.assertEqual(len(reply), 1)
        self.assertIn(f"Pulled {self.g12}: held for the next release", reply[0])
        self.assertIn("still ships with Go Live until reverted", reply[0])
        self.assertTrue(any(k == "release.pulled" and kw.get("ref") == self.g12 for k, _, kw in self.d.events))
        self.assertEqual(self.work_dump(), before)                  # ticket_work byte-identical: only withholds
        self.tick(MORNING + 20)
        [c] = self.corrections()
        digest = next(m for m in self.mails() if m["Subject"].startswith(f"{GN} release"))
        self.assertEqual((c["In-Reply-To"], c["References"]), (digest["Message-ID"], digest["Message-ID"]))
        self.assertEqual(c["Message-ID"], f"<release-gyst-{int(WED)}-c1@commandcenter>")
        self.assertEqual(c["Subject"], f"Correction: {GN} release Wed 2026-11-18 22:00 EST")
        body = c.get_payload(decode=True).decode()
        pulled, rest = body.split("Added (urgent", 1)
        self.assertIn(f"  {self.g12} Export to CSV", pulled)
        scheduled = rest.split("Scheduled this release (corrected)", 1)[1]
        self.assertIn(self.g13, scheduled)
        self.assertNotIn(self.g12, scheduled)
        self.assertEqual(self.work_dump(), before)
        items = self.pipe.release_items("gyst", WED, at(18, 12), DUE, MORNING, pulled={self.g12})
        self.assertEqual([r["key"] for r in items["scheduled"]], [self.g13])
        self.assertIn({"key": self.g12, "title": "Export to CSV", "pulled": True}, items["held"])
        self.assertEqual(self.pipe.release_items("gyst", WED, at(18, 12), DUE, MORNING),
                         {"scheduled": [{"key": self.g12, "title": "Export to CSV"},
                                        {"key": self.g13, "title": "Budget view"}], "verified": [],
                          "held": [{"key": self.g14, "title": "Held for later"}]})          # no "urgent", no mark

    def test_c5_the_thread_is_found_from_the_ledger_when_threads_was_pruned(self):
        post = self.listed()
        self.n.threads.clear()
        self.n.store.put("notify:threads", {})
        self.wipe_notifier()
        self.assertEqual(self.say(self.g12, thread=post["ts"])["did"], "pulled")

    def test_c2_unmatched_replies_change_nothing_and_each_gets_a_why(self):
        post = self.listed()
        ledger = json.dumps(self.gyst())
        self.assertEqual((self.gyst()["listed"]["held"], self.gyst()["listed"]["verified"]), ([self.g14], [self.g15]))
        cases = [("GYST-99", "GYST-99 is not in this release's list"),
                 (f"{self.g12} please", "ticket IDs only"),
                 (self.g14, f"{self.g14} is not in this release's list"),            # held
                 (self.g15, f"{self.g15} is not in this release's list"),            # verified
                 (f"{self.g12} GYST-99", "GYST-99 is not in this release's list"),
                 (" ".join(["GYST-000012"] * 18), "ticket IDs only"),                 # over 200 characters
                 (" ".join(f"GYST-{i}" for i in range(1, 22)), "at most 20 items")]
        for text, why in cases:
            r = self.say(text, thread=post["ts"])
            self.assertEqual(r["did"], "pull_refused", text)
            self.assertTrue(r["say"].startswith("Nothing pulled: "), text)
            self.assertIn(why, r["say"], text)
        self.assertEqual(len(self.thread_replies(post["ts"])), len(cases))
        self.assertEqual(json.dumps(self.gyst()), ledger)
        self.assertEqual(self.say(self.g12, thread=post["ts"])["did"], "pulled")
        r = self.say(self.g12, thread=post["ts"])
        self.assertIn("already pulled", r["say"])
        self.tick(MORNING + 20)
        self.assertEqual(len(self.corrections()), 1)

    def test_c2_all_or_nothing(self):
        post = self.listed()
        self.assertEqual(self.say(f"pull {self.g12}, GYST-99", thread=post["ts"])["did"], "pull_refused")
        self.assertNotIn("pulls", self.gyst())
        self.assertEqual(self.say("pull gyst-12, GYST-13.", thread=post["ts"])["did"], "pulled")   # as Jay types it
        self.assertEqual(set(self.gyst()["pulls"]), {self.g12, self.g13})

    def test_c2_a_top_level_message_goes_to_the_cto_as_today(self):
        self.listed()
        self.n.to_lead = mock.AsyncMock(return_value={"did": "to_lead", "project": "cto"})
        self.assertEqual(self.say(self.g12)["did"], "to_lead")
        self.n.to_lead.assert_awaited_once()
        self.assertEqual(self.n.to_lead.await_args.args[0], "cto")
        self.assertNotIn("pulls", self.gyst())

    def test_c2_a_fresh_top_level_message_is_a_request_candidate_and_never_a_pull(self):
        # CC-093 with CC-088: a top-level message from Jay reaches the lead flagged as a request candidate, and the
        # release-thread pull path is never taken for it (no thread, so nothing is withheld).
        from ccd import notify as notify_mod
        self.listed()
        seen = []

        async def to_lead(*a, **k):
            seen.append(notify_mod._TOP_LEVEL.get())
            return {"did": "to_lead", "project": "cto"}
        self.n.to_lead = to_lead
        before = self.work_dump()
        r = self.say(self.g12, ts=f"{self.n.clock():.6f}")
        self.assertEqual(r["did"], "to_lead")
        self.assertEqual(seen, [True])
        self.assertNotIn("pulls", self.gyst())
        self.assertEqual(self.work_dump(), before)

    def test_c2_after_the_window_ends_nothing_is_pulled(self):
        post = self.listed()
        self.t[0] = WED + release.WINDOW_HOURS * 3600
        r = self.say(self.g12, thread=post["ts"])
        self.assertIn("window has ended", r["say"])
        self.assertNotIn("pulls", self.gyst())

    def test_a3_after_go_live_was_sent_a_pull_is_refused_and_no_correction_goes(self):
        post = self.listed()
        self.d.night.went_live("gyst", [self.g13], now=MORNING + 5)
        self.t[0] = MORNING + 10
        r = self.say(self.g12, thread=post["ts"])
        self.assertIn("Go Live is being sent or was already sent", r["say"])
        self.assertNotIn("pulls", self.gyst())
        self.tick(MORNING + 60)
        self.assertEqual(self.corrections(), [])

    def test_a_ticket_whose_live_deploy_is_approved_cannot_be_pulled(self):
        self.ts.db.execute("UPDATE ticket_work SET deploy=? WHERE ticket_id=(SELECT id FROM tickets WHERE key=?)",
                           (json.dumps({"env": "live", "requestedAt": at(17, 9), "approvedAt": at(17, 23)}),
                            self.g13))
        post = self.listed()
        self.assertIn("already approved to go live", self.say(self.g13, thread=post["ts"])["say"])

    def test_a6_other_words_in_the_release_thread_do_nothing_but_get_a_why(self):
        post = self.listed()
        before = self.work_dump()
        self.n.to_lead = mock.AsyncMock()
        self.n.approve = mock.AsyncMock()
        self.n.deploy_go = mock.AsyncMock()
        self.n.unblock = mock.AsyncMock()
        for text in ("ok", "deploy", "merge", "approve", "add GYST-14", "go live", "fix: it"):
            r = self.say(text, thread=post["ts"])
            self.assertEqual(r["did"], "pull_refused", text)
        for m in (self.n.to_lead, self.n.approve, self.n.deploy_go, self.n.unblock):
            m.assert_not_awaited()
        self.assertEqual(len(self.thread_replies(post["ts"])), 7)
        self.assertEqual(self.work_dump(), before)
        self.assertNotIn("pulls", self.gyst())


class Identity(PullBase):
    """c2: only Notifier.from_jay proves a reply is Jay's; nothing else in a release thread changes anything."""

    def assert_nothing_changed(self, ledger):
        self.assertEqual(json.dumps(self.gyst()), ledger)
        self.tick(self.t[0] + 20)
        self.assertEqual(self.corrections(), [])

    def test_c2_not_jay_bot_edit_other_team_forward_and_file_change_nothing(self):
        post = self.listed()
        ledger = json.dumps(self.gyst())
        n0 = len(self.slack_posts)
        self.say(self.g12, thread=post["ts"], bot_id="B0BOT")
        self.say(self.g12, thread=post["ts"], subtype="message_changed")
        self.say(self.g12, thread=post["ts"], user=JAY, subtype="bot_message")
        self.assertEqual(len(self.slack_posts), n0)                 # a bot or an edit: dropped without a trace
        r1 = self.say(self.g12, thread=post["ts"], attachments=[{"text": "GYST-12"}])
        r2 = self.say(self.g12, thread=post["ts"], files=[{"id": "F1"}])
        self.assertEqual((r1["did"], r2["did"]), ("pull_refused", "pull_refused"))
        self.assertIn("forwarded or shared", r1["say"])
        self.assertEqual(len(self.thread_replies(post["ts"])), 2)   # Jay's own replies get the why in the thread
        self.assert_nothing_changed(ledger)

    def test_c2_a_message_that_is_not_jays_is_dropped_with_no_dm_no_event_and_no_trace(self):
        # CC-088 shrink (question 252): no "not from you" DM, no outbox. Jay alone is told why, and only for his own.
        post = self.listed()
        ledger = json.dumps(self.gyst())
        n0, events0 = len(self.slack_posts), len(self.d.events)
        self.assertIsNone(self.say(self.g12, thread=post["ts"], user="U0OTHER01"))
        self.assertIsNone(self.say(self.g12, thread=post["ts"], user="U0OTHER02"))
        self.assertIsNone(self.say(self.g12, thread=post["ts"], user=JAY, team="T0OTHER"))   # another team is not Jay
        self.assertIsNone(self.say(self.g12, thread=post["ts"], user="U0OTHER01", channel="CGY"))
        self.t[0] += 3600
        self.assertEqual(len(self.slack_posts), n0)
        self.assertEqual(self.thread_replies(post["ts"]), [])
        self.assertEqual(len(self.d.events), events0)
        self.assert_nothing_changed(ledger)

    def test_a5_no_sender_or_text_is_kept_and_jays_marks_survive(self):
        post = self.listed()
        self.n.to_lead = mock.AsyncMock(return_value={"did": "to_lead", "project": "cto"})
        self.assertEqual(self.say(self.g13, thread="999.0")["did"], "to_lead")       # Jay's own message: one mark
        mark = self.n.seen_events[-1]
        secret, text = "U0OTHERSECRET", "GYST-12 hunter2-synthetic"
        n0, events0 = len(self.slack_posts), len(self.d.events)
        with self.assertLogs("ccd", level="DEBUG") as logs:
            import logging
            logging.getLogger("ccd").debug("marker")
            for i in range(1100):
                self.say(text, thread=post["ts"], user=secret)
        self.assertIn(mark, self.n.seen_events)
        self.assertEqual(len(self.slack_posts), n0)
        dump = json.dumps([e for e in self.d.events[events0:]], default=str) + json.dumps(logs.output)
        dump += json.dumps(self.store.db.execute("SELECT key, value FROM kv").fetchall())
        dump += json.dumps(self.n.mail.alerts()) + json.dumps(self.n.status)
        for needle in (secret, "hunter2"):
            self.assertNotIn(needle, dump)
        self.assertEqual(self.d.events[events0:], [])

    def test_c2_a_non_jay_message_in_a_ticket_thread_or_a_channel_still_posts_nothing(self):
        self.listed()
        self.n.tickets["GYST-12"] = {"channel": "gyst", "ts": "77.0", "project": "gyst"}
        self.n._ids = {"gyst": "CGY", "cto": "CCTO"}
        n0 = len(self.slack_posts)
        self.say("GYST-12", thread="77.0", user="U0OTHER01", channel="CGY")
        self.say("GYST-12", user="U0OTHER01", channel="CGY")
        self.say("GYST-12", user="U0OTHER01")
        self.assertEqual(len(self.slack_posts), n0)


class Corrections(PullBase):
    def pull(self, key, post):
        self.assertEqual(self.say(key, thread=post["ts"])["did"], "pulled")

    def test_c3_two_pulls_send_two_corrections_each_with_only_its_new_key(self):
        post = self.listed()
        self.pull(self.g12, post)
        self.tick(MORNING + 20)
        self.tick(MORNING + 40)
        self.assertEqual(len(self.corrections()), 1)
        self.t[0] = MORNING + 3600
        self.pull(self.g13, post)
        self.tick(MORNING + 3620)
        first, second = self.corrections()
        self.assertEqual(second["Message-ID"], f"<release-gyst-{int(WED)}-c2@commandcenter>")
        pulled = second.get_payload(decode=True).decode().split("Added (urgent", 1)[0]
        self.assertIn(self.g13, pulled)
        self.assertNotIn(self.g12, pulled)
        self.assertEqual([c["keys"] for c in self.gyst()["corrections"]], [[self.g12], [self.g13]])
        self.wipe_notifier()
        self.tick(MORNING + 7200)
        self.assertEqual(len(self.corrections()), 2)                # a restart sends no repeat

    def test_c3_an_urgent_approval_after_the_digest_sends_one_correction(self):
        self.listed()
        urgent = self.ticket_n("gyst", 20, "Hotfix login", merge_at=at(18, 8),
                               deploy={"env": "live", "requestedAt": at(18, 8), "approvedAt": at(18, 8, 5),
                                       "urgent": True})
        self.tick(at(18, 8, 10))
        [c] = self.corrections()
        body = c.get_payload(decode=True).decode()
        added = body.split("Added (urgent, outside the release window)", 1)[1].split("Scheduled", 1)[0]
        self.assertIn(f"{urgent} Hotfix login", added)
        self.tick(at(18, 9))
        self.assertEqual(len(self.corrections()), 1)

    def test_c3_an_urgent_deploy_that_finishes_seconds_after_its_approval_still_gets_its_correction(self):
        # Codex pB on CC-088: approved 08:05, deployed ten seconds later, and no tick ever sent the correction,
        # because a finished deployment was dropped before urgent additions were collected.
        self.listed()
        urgent = self.ticket_n("gyst", 20, "Hotfix login", merge_at=at(18, 8),
                               deploy={"env": "live", "requestedAt": at(18, 8), "approvedAt": at(18, 8, 5),
                                       "urgent": True, "result": "pass", "deployedAt": at(18, 8, 5) + 10})
        self.tick(at(18, 8, 5) + 20)
        [c] = self.corrections()
        added = c.get_payload(decode=True).decode().split("Added (urgent, outside the release window)", 1)[1]
        self.assertIn(f"{urgent} Hotfix login", added.split("Scheduled", 1)[0])
        self.tick(at(18, 9))
        self.assertEqual(len(self.corrections()), 1)

    def test_c3_an_urgent_deploy_whose_ticket_was_closed_before_the_tick_still_gets_its_correction(self):
        # The approval is owed its correction whatever the ticket did next, a closed ticket included
        # (pipeline.release_items, CC-088 c3): a filter that drops closed tickets would send nothing.
        self.listed()
        urgent = self.ticket_n("gyst", 20, "Hotfix login", merge_at=at(18, 8), status="DONE",
                               deploy={"env": "live", "requestedAt": at(18, 8), "approvedAt": at(18, 8, 5),
                                       "urgent": True, "result": "pass", "deployedAt": at(18, 8, 5) + 10})
        self.tick(at(18, 8, 5) + 20)
        [c] = self.corrections()
        added = c.get_payload(decode=True).decode().split("Added (urgent, outside the release window)", 1)[1]
        self.assertIn(f"{urgent} Hotfix login", added.split("Scheduled", 1)[0])
        self.tick(at(18, 9))
        self.assertEqual(len(self.corrections()), 1)

    def test_c3_no_correction_without_an_outstanding_digest_or_with_release_email_off(self):
        self.ticket_n("gyst", 20, "Hotfix", deploy={"env": "live", "requestedAt": at(16), "approvedAt": at(16, 1),
                                                     "urgent": True})
        self.tick(at(17, 8))                                        # no digest yet
        self.assertEqual(self.server.sent, [])
        post = self.listed()
        self.n.update_settings({"releaseMail": False})
        self.assertEqual(self.say(self.g12, thread=post["ts"])["did"], "pulled")
        self.assertNotIn("correction email follows", self.thread_replies(post["ts"])[0])
        self.ticket_n("gyst", 21, "Hotfix 2", deploy={"env": "live", "requestedAt": at(18, 8),
                                                       "approvedAt": at(18, 8, 1), "urgent": True})
        self.tick(at(18, 9))
        self.assertEqual(self.corrections(), [])
        self.assertEqual(releasemail.pulled(self.store, "gyst"), {self.g12})   # the pull itself stands

    def test_c3_a_connection_lost_during_data_is_uncertain_never_resent_and_alerts(self):
        post = self.listed()
        self.pull(self.g12, post)
        self.server.fail = "data"
        self.tick(MORNING + 20)
        c = self.gyst()["corrections"][0]
        self.assertEqual((c["state"], c["uncertain"]), ("failed", True))
        self.assertIn(f"{GN} release correction email may not have been sent, not retried",
                      [a["text"] for a in self.n.mail.alerts()])
        self.server.fail = None
        self.tick(MORNING + 400)
        self.wipe_notifier()
        self.tick(MORNING + 800)
        self.assertEqual(self.corrections(), [])
        self.assertEqual(len(self.gyst()["corrections"]), 1)

    def test_c3_a_definite_failure_is_retried_once_after_300_s_and_a_second_alerts(self):
        post = self.listed()
        self.pull(self.g12, post)
        self.server.fail = "rcpt"
        self.tick(MORNING + 20)
        self.assertIn(f"{GN} release correction email failed, retrying once", [a["text"] for a in self.n.mail.alerts()])
        self.tick(MORNING + 319)
        self.assertEqual(self.gyst()["corrections"][0]["attempts"], 1)
        self.tick(MORNING + 320)
        self.assertEqual(self.gyst()["corrections"][0]["attempts"], 2)
        self.assertIn(f"{GN} release correction email failed twice, not sent",
                      [a["text"] for a in self.n.mail.alerts()])
        self.server.fail = None
        self.tick(MORNING + 1200)
        self.assertEqual(self.corrections(), [])

    def test_a_definite_failure_then_a_retry_that_goes(self):
        post = self.listed()
        self.pull(self.g12, post)
        self.server.fail = "rcpt"
        self.tick(MORNING + 20)
        self.server.fail = None
        self.tick(MORNING + 320)
        [c] = self.corrections()
        self.assertEqual(c["Message-ID"], f"<release-gyst-{int(WED)}-c1@commandcenter>")
        self.assertEqual(self.n.mail.alerts(), [])

    def test_a_sending_correction_at_a_restart_is_closed_uncertain(self):
        post = self.listed()
        self.pull(self.g12, post)
        row = self.gyst()
        row["corrections"] = [{"n": 1, "keys": [self.g12], "urgent": [], "state": "sending", "uncertain": False,
                               "attempts": 1, "at": MORNING, "sentAt": None, "error": None, "messageId": "<x>"}]
        self.n.mail._save("gyst")
        self.wipe_notifier()
        self.assertEqual((self.gyst()["corrections"][0]["state"], self.gyst()["corrections"][0]["uncertain"]),
                         ("failed", True))
        self.tick(MORNING + 600)
        self.assertEqual(self.corrections(), [])

    def test_a7_a_client_project_correction_has_ids_only_and_titles_are_cleaned(self):
        self.n = self.notifier({"client_projects": ["gyst"]})
        self.ts.db.execute("UPDATE tickets SET title=? WHERE key=?",
                           ("Export\x1b[31m to CSV token=ghp_" + "a" * 36, self.g13))
        post = self.listed()
        self.assertNotIn("Export", post["text"])
        self.pull(self.g12, post)
        self.tick(MORNING + 20)
        body = self.corrections()[0].get_payload(decode=True).decode()
        self.assertIn(self.g12, body)
        self.assertNotIn("Export", body)
        self.n = self.notifier()
        self.t[0] = MORNING + 3600
        self.pull(self.g13, post)
        self.tick(MORNING + 3620)
        body = self.corrections()[1].get_payload(decode=True).decode()
        self.assertIn(f"{self.g13} Export", body)
        self.assertNotIn("\x1b", body)
        self.assertNotIn("a" * 36, body)

    def test_the_slack_list_cleans_titles_too(self):
        self.ts.db.execute("UPDATE tickets SET title=? WHERE key=?", ("Budget\x07 view <!channel>", self.g13))
        post = self.listed()
        self.assertNotIn("\x07", post["text"])
        self.assertNotIn("<!channel>", post["text"])


class CodexRound1(PullBase):
    """Codex review round 1 of CC-088."""

    def test_1_jays_own_release_thread_reply_in_quiet_hours_pulls_but_posts_nothing(self):
        post = self.listed()
        self.t[0] = at(18, 23)                                      # Wed 23:00: quiet hours
        self.assertEqual(self.say("GYST-12", thread=post["ts"])["did"], "pulled")     # the pull itself is recorded
        self.assertEqual(self.say("ok", thread=post["ts"])["did"], "pull_refused")
        self.tick(at(19, 6, 59))
        self.tick(at(19, 7))
        self.tick(at(19, 8))
        self.assertEqual(self.thread_replies(post["ts"]), [])       # nothing posts in quiet hours, and nothing is held
        self.assertEqual(set(self.gyst()["pulls"]), {self.g12})

    def test_4_slack_errors_that_may_have_posted_are_uncertain(self):
        import io
        import socket
        import urllib.error

        def web(answer):
            def opener(req, timeout=None):
                if isinstance(answer, Exception):
                    raise answer

                class R(io.BytesIO):
                    headers = {}

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False
                return R(answer)
            return notify.SlackWeb("xoxb-test", opener=opener)
        cases = [(socket.timeout("timed out"), True), (b"{not json", True), (ConnectionResetError(), True),
                 (urllib.error.HTTPError("u", 502, "bad gateway", {}, None), True),
                 (urllib.error.HTTPError("u", 400, "bad request", {}, None), False),
                 (b'{"ok": false, "error": "channel_not_found"}', False),
                 (b'{"ok": false}', False),                       # explicit refusal with no error code is still definite
                 # Every other way out of post(), so no path decides "not posted" when Slack may have posted (CC-088):
                 (b'{"ok": true}', True),                          # ok, no message id
                 (b'{"ok": true, "ts": "not-a-ts"}', True),        # ok, malformed id
                 (b'{"ok": true, "ts": 1700000000.1}', True),      # ok, id not a string
                 (b'{"ok": true, "ts": null}', True),
                 (b'[]', True),                                    # body is not an object
                 (b'', True),                                      # empty 200 body is unreadable, so uncertain (not {})
                 (urllib.error.HTTPError("u", 503, "unavailable", {}, None), True),
                 (urllib.error.HTTPError("u", 429, "slow down", {}, None), False),   # retried, then Slack refused
                 # An answer whose ok is neither true nor false is not Slack refusing, and the post may have gone
                 # through: only an explicit ok:false is a definite failure (CC-088).
                 (b'{"ok": "true"}', True),
                 (b'{"ok": 1}', True),
                 (b'{"ok": null}', True),
                 (b'{}', True)]
        for answer, uncertain in cases:
            with unittest.mock.patch("ccd.notify.time.sleep"), self.assertRaises(notify.SlackError) as e:
                web(answer).post("DJAY", "x")
            self.assertEqual(e.exception.uncertain, uncertain, answer)
        # the one way out that is a success: ok with a well-formed id
        with unittest.mock.patch("ccd.notify.time.sleep"):
            self.assertEqual(web(b'{"ok": true, "ts": "1700000000.000100"}').post("DJAY", "x")["ts"],
                             "1700000000.000100")

    def test_4_a_list_slack_took_but_whose_answer_was_lost_is_never_posted_again(self):
        self.tick(DUE)
        posts = self.slack_posts

        def took_then_lost(channel, text, thread_ts=None, as_=None, broadcast=False):
            posts.append({"channel": channel, "text": text, "thread": thread_ts, "ts": "9.0"})
            raise notify.SlackError("chat.postMessage: TimeoutError", uncertain=True)
        self.n._slack.post = took_then_lost
        self.tick(MORNING)
        self.assertEqual((self.gyst()["slack"]["state"], self.gyst()["slack"]["uncertain"]), ("failed", True))
        self.assertIn(f"{GN} release list may not have been posted in Slack, not retried: pulls by Slack unavailable",
                      [a["text"] for a in self.n.mail.alerts()])
        self.n._slack = FakeSlack(posts)
        self.tick(MORNING + 600)
        self.tick(MORNING + 3600)
        self.assertEqual(len([p for p in posts if p["text"].startswith(f"*{GN} release")]), 1)

    def big(self, count):
        keys = [self.ticket_n("gyst", 100 + i, f"Item {i:02d} " + "x" * 90, merge_at=at(17, 9)) for i in range(count)]
        return keys

    def test_c5_a_list_whose_dm_lookup_ends_inside_quiet_hours_is_held_not_posted(self):
        # Codex pB on CC-088: the quiet-hours check ran before the DM lookup, so a list started at 23:29:59 was posted
        # at 23:30:01. The check is made again right before the post, and the list stays eligible for the next tick.
        self.n.update_settings({"quietStart": "23:30"})
        slack = self.n._slack

        def slow_dm(user):
            self.t[0] += 2
            return "DJAY"
        slack.dm = slow_dm
        self.tick(DUE)                                              # digest at 22:00, list not yet due to be held
        self.n._dm = None
        for p in self.slack_posts[:]:
            self.slack_posts.remove(p)
        self.gyst().pop("slack", None)
        self.n.mail._save("gyst")
        self.tick(at(17, 23, 29) + 59)
        self.assertTrue(notify.in_quiet(self.n.settings, self.t[0]))
        self.assertEqual([p for p in self.slack_posts if p["text"].startswith(f"*{GN} release")], [])
        self.assertNotIn(self.gyst().get("slack", {}).get("state"), ("posting", "posted", "failed"))
        self.tick(MORNING)
        self.assertEqual(len([p for p in self.slack_posts if p["text"].startswith(f"*{GN} release")]), 1)

    def test_c5_a_list_waits_while_a_go_live_press_is_being_sent_and_posts_after_a_failed_one(self):
        # CC-088: checked before and again after the DM lookup, so a press that starts during the lookup also holds it.
        self.tick(DUE)
        listed = lambda: [p for p in self.slack_posts if p["text"].startswith(f"*{GN} release")]
        self.d.going_live = 1
        self.tick(MORNING)
        self.assertEqual(listed(), [])
        self.assertNotIn(self.gyst().get("slack", {}).get("state"), ("posting", "posted", "failed"))
        self.d.going_live = 0                                       # the press failed: nothing was sent to production
        self.tick(MORNING + 60)
        self.assertEqual(len(listed()), 1)

    def test_c5_a_go_live_press_that_starts_during_the_dm_lookup_holds_the_list(self):
        self.tick(DUE)
        listed = lambda: [p for p in self.slack_posts if p["text"].startswith(f"*{GN} release")]

        def dm(user):
            self.d.going_live = 1
            return "DJAY"
        self.n._slack.dm = dm
        self.tick(MORNING)
        self.assertEqual(listed(), [])
        self.d.going_live = 0
        self.tick(MORNING + 60)
        self.assertEqual(len(listed()), 1)

    def test_c3_a_pull_made_during_a_correction_send_is_sent_by_the_next_tick_alone(self):
        # correct() reads its items before the SMTP await; a pull that lands meanwhile is not in that email, and the
        # next tick sends it with no other change (the keys each entry covers are what is compared).
        post = self.listed()
        self.assertEqual(self.say(self.g12, thread=post["ts"])["did"], "pulled")
        real = releasemail.deliver

        def deliver_and_pull(conf, msg):
            self.gyst()["pulls"][self.g13] = {"at": self.t[0], "by": "jay:slack"}
            return real(conf, msg)
        with mock.patch.object(releasemail, "deliver", deliver_and_pull):
            self.tick(MORNING + 20)
        self.assertEqual(len(self.corrections()), 1)
        self.tick(MORNING + 40)
        second = self.corrections()
        self.assertEqual(len(second), 2)
        self.assertIn(self.g13, second[1].get_payload(decode=True).decode().split("Added (urgent", 1)[0])
        self.assertNotIn(self.g12, second[1].get_payload(decode=True).decode().split("Added (urgent", 1)[0])
        self.tick(MORNING + 60)
        self.assertEqual(len(self.corrections()), 2)

    def send_with_urgent_landing(self, deploy):
        """A pull's correction email is being sent (MORNING + 20); during that send an urgent approval lands."""
        post = self.listed()
        self.assertEqual(self.say(self.g12, thread=post["ts"])["did"], "pulled")
        real = releasemail.deliver
        made = []

        def deliver_and_approve(conf, msg):
            if not made:
                made.append(self.ticket_n("gyst", 20, "Hotfix login", merge_at=at(18, 6),
                                          deploy=dict(deploy, env="live", requestedAt=at(18, 6), urgent=True,
                                                      approvedAt=MORNING + 21)))
            return real(conf, msg)
        with mock.patch.object(releasemail, "deliver", deliver_and_approve):
            self.tick(MORNING + 20)
        self.assertEqual(len(self.corrections()), 1)
        return made[0]

    def urgent_added(self):
        second = self.corrections()
        self.assertEqual(len(second), 2)
        body = second[1].get_payload(decode=True).decode()
        return body.split("Added (urgent, outside the release window)", 1)[1].split("Scheduled", 1)[0]

    def test_c3_an_urgent_approval_during_a_correction_send_is_listed_on_the_next_tick(self):
        # The send's items were read before the approval existed, so only the next tick can list it (CC-088).
        urgent = self.send_with_urgent_landing({})
        self.tick(MORNING + 40)
        self.assertIn(urgent, self.urgent_added())

    def test_c3_an_urgent_deploy_that_finishes_during_a_correction_send_is_still_listed(self):
        urgent = self.send_with_urgent_landing({"result": "pass", "deployedAt": MORNING + 25})
        self.tick(MORNING + 40)
        self.assertIn(urgent, self.urgent_added())

    def test_5_a_list_that_does_not_fit_one_message_says_use_hq_and_pulls_what_the_email_listed(self):
        keys = self.big(60)
        post = self.listed()
        self.assertEqual([p for p in self.slack_posts if p["thread"]], [])         # one message, no continuation
        self.assertIn("too many items to list here (62)", post["text"])
        self.assertIn("Command Center (HQ)", post["text"])
        self.assertIn("in the emailed digest", post["text"])
        self.assertNotIn(self.g12, post["text"])
        self.assertLess(len(post["text"]), releasemail.SLACK_CHUNK)
        self.assertEqual(self.gyst()["slack"]["shown"], [])
        # Changed with the rule (CC-088): what may be pulled is what the emailed digest listed, not what one Slack
        # message could show, so a long list no longer locks Jay out of pulling an item he read in the email.
        r = self.say(keys[-1], thread=post["ts"])
        self.assertEqual(r["did"], "pulled")
        self.assertEqual(list(self.gyst()["pulls"]), [keys[-1]])
        # A key that was in neither the email nor the list is still refused.
        r = self.say("GYST-9999", thread=post["ts"])
        self.assertEqual(r["did"], "pull_refused")
        self.assertIn("not in this release's list", r["say"])
        self.assertEqual(list(self.gyst()["pulls"]), [keys[-1]])

    def test_5_the_size_boundary_one_message_fits_and_one_character_more_is_too_many(self):
        post = self.listed()
        fits = len(post["text"])
        self.assertEqual(self.gyst()["slack"]["shown"], [self.g12, self.g13])
        for chunk, listed in ((fits - 1, False), (fits, True)):
            self.gyst().pop("slack")
            self.n.mail._save("gyst")
            n0 = len(self.slack_posts)
            with mock.patch.object(releasemail, "SLACK_CHUNK", chunk):
                self.tick(self.t[0] + 60)
            [new] = [p for p in self.slack_posts[n0:] if p["text"].startswith(f"*{GN} release")]
            self.assertEqual(self.g12 in new["text"], listed)
            self.assertEqual(self.gyst()["slack"]["shown"], [self.g12, self.g13] if listed else [])

    def test_7_a_typed_alias_in_another_apps_thread_cannot_pull_the_gyst_ticket(self):
        self.listed()
        sv = next(p for p in self.slack_posts if p["text"].startswith("*SamVision release"))
        r = self.say("GYST-12", thread=sv["ts"])
        self.assertEqual(r["did"], "pull_refused")
        self.assertIn("not in this release's list", r["say"])
        self.assertNotIn("pulls", self.gyst())
        self.assertNotIn("pulls", self.rows("samvision")[0])

    def test_8_security_md_says_a_pull_only_writes_the_ledger(self):
        text = " ".join((Path(__file__).resolve().parents[2] / "docs" / "SECURITY.md").read_text().split())
        self.assertIn("A Slack pull only writes the ledger", text)
        self.assertIn("It cannot approve, merge or deploy anything", text)


class GoLivePulls(PullBase):
    def setUp(self):
        super().setUp()
        from ccd.daemon import Daemon
        from .helpers import cfg
        self.real = Daemon(cfg(meter={"enabled": False}), self.store, None, tasks=self.ts)
        self.real._to_coordinator = mock.AsyncMock(return_value="gyst-lead")
        for key in (self.g12, self.g13):
            self.ts.db.execute("UPDATE ticket_work SET gate='deploy', deploy=? WHERE ticket_id=(SELECT id FROM tickets "
                               "WHERE key=?)", (json.dumps({"env": "live", "requestedAt": at(17, 11)}), key))

    def go_live(self, keys):
        return run(self.real.act_go_live("gyst", "jay", True, keys))

    def deploy(self, key):
        return self.real.pipeline.work(key).get("deploy") or {}

    def test_c4_a_pulled_item_leaves_approves_with_a_warning_and_go_live_skips_it(self):
        post = self.listed()
        self.pull_it(post)
        review = self.real.go_live_review("gyst")
        self.assertEqual([a["key"] for a in review["approves"]], [self.g13])
        # CC-154: the pulled ticket is VERIFYING and unverified, so its one row carries both reasons.
        self.assertEqual([w for w in review["warnings"] if w["key"] == self.g12],
                         [{"key": self.g12, "title": "Export to CSV",
                           "reason": releasemail.PULL_REASON + "; merged, not verified"}])
        self.assertEqual(releasemail.PULL_REASON, "pulled from this release: its code still ships until reverted")
        self.assertIsNone(self.real._go_live_blocked("gyst"))
        r = self.go_live([self.g12, self.g13])
        self.assertEqual(r["approved"], [self.g13])
        self.assertEqual(r["skipped"], [{"key": self.g12, "reason": releasemail.PULL_REASON}])
        self.assertIsNone(self.deploy(self.g12).get("approvedAt"))
        self.assertEqual(self.real.pipeline.work(self.g12)["gate"], "deploy")     # waits for the next window

    def pull_it(self, post):
        self.assertEqual(self.say(self.g12, thread=post["ts"])["did"], "pulled")

    def g12_rows(self):
        review = self.real.go_live_review("gyst")
        self.assertNotIn(self.g12, [a["key"] for a in review["approves"]])
        return [w for w in review["warnings"] if w["key"] == self.g12]

    def test_c4b_a_pulled_ticket_with_the_ui_review_open_gets_both_reasons(self):
        self.pull_it(self.listed())
        self.ts.db.execute("UPDATE ticket_work SET gate='ui' WHERE ticket_id=(SELECT id FROM tickets WHERE key=?)",
                           (self.g12,))
        [row] = self.g12_rows()
        self.assertEqual(row["reason"], releasemail.PULL_REASON + "; UI review still open")

    def test_c4c_a_pulled_ticket_that_passed_verification_shows_only_the_pull(self):
        self.pull_it(self.listed())
        self.ts.db.execute("UPDATE ticket_work SET verification=? WHERE ticket_id=(SELECT id FROM tickets "
                           "WHERE key=?)", (json.dumps({"result": "pass"}), self.g12))
        [row] = self.g12_rows()
        self.assertEqual(row["reason"], releasemail.PULL_REASON)

    def test_a1_a_pull_lasts_past_the_window_until_the_next_digest(self):
        post = self.listed()
        self.pull_it(post)
        self.t[0] = WED + 6 * 3600                                  # long after the window ended
        self.assertNotIn(self.g12, [a["key"] for a in self.real.go_live_review("gyst")["approves"]])
        self.assertEqual(self.go_live([self.g12])["skipped"], [{"key": self.g12, "reason": releasemail.PULL_REASON}])
        self.tick(at(24, 22))                                       # the next digest
        self.assertEqual(releasemail.pulled(self.store, "gyst"), set())
        self.assertIn(self.g12, self.gyst()["listed"]["scheduled"])
        self.assertIn(self.g12, [a["key"] for a in self.real.go_live_review("gyst")["approves"]])

    def test_a2_a_pull_applies_with_release_email_slack_or_the_notifier_off(self):
        post = self.listed()
        self.pull_it(post)
        self.n.update_settings({"releaseMail": False, "slack": False})
        self.assertNotIn(self.g12, [a["key"] for a in self.real.go_live_review("gyst")["approves"]])
        self.assertIsNone(self.real.notifier)
        self.assertEqual(self.go_live([self.g12])["approved"], [])

    def test_a4_a_pull_while_the_coordinator_message_is_sent_is_refused_so_the_message_stays_true(self):
        post = self.listed()
        test, sent = self, []

        async def meanwhile(project, what, text, data):
            sent.append(text)
            test.d.going_live = test.real.going_live        # the notifier's daemon is the real one in ccd
            r = await test.n.on_slack({"team_id": TEAM, "event_id": "EvA4", "event": {
                "type": "message", "user": JAY, "text": test.g12, "channel": "DJAY", "ts": "500.0",
                "thread_ts": post["ts"], "team": TEAM}})
            test.assertEqual(r["did"], "pull_refused")
            test.assertIn("Go Live is being sent", r["say"])
            return "gyst-lead"
        self.real._to_coordinator = meanwhile
        r = self.go_live([self.g12, self.g13])
        self.assertIn(f"approved the live-deploy gate on: {self.g12}, {self.g13}.", sent[0])
        self.assertEqual((r["approved"], r["skipped"]), ([self.g12, self.g13], []))    # as the message said
        self.assertTrue(self.deploy(self.g12).get("approvedAt"))
        self.assertNotIn("pulls", self.gyst())
        self.assertEqual(self.real.going_live, 0)
        self.assertEqual(self.say(self.g13, thread=post["ts"])["did"], "pull_refused")   # Go Live was sent

    def test_a4_an_overlapping_press_cannot_release_the_first_presses_hold(self):
        # Codex round 2: a second press for the app, even one that is refused, must not let a pull in during the first.
        post = self.listed()
        test, seen = self, []

        async def meanwhile(project, what, text, data):
            if not seen:
                seen.append(1)
                try:
                    await test.real.act_go_live("gyst", "jay", True, [test.g12])     # overlaps; may or may not run
                except Exception:  # noqa: BLE001 — either outcome is fine; only the hold matters
                    pass
                test.d.going_live = test.real.going_live
                r = await test.n.on_slack({"team_id": TEAM, "event_id": "EvA5", "event": {
                    "type": "message", "user": JAY, "text": test.g13, "channel": "DJAY", "ts": "501.0",
                    "thread_ts": post["ts"], "team": TEAM}})
                test.assertEqual(r["did"], "pull_refused")
                test.assertIn("Go Live is being sent", r["say"])
            return "gyst-lead"
        self.real._to_coordinator = meanwhile
        self.go_live([self.g12, self.g13])
        self.assertEqual(self.real.going_live, 0)
        self.assertNotIn("pulls", self.gyst())

    def test_a4_a_press_for_any_app_blocks_a_pull_in_every_app(self):
        post = self.listed()
        self.d.going_live = 1                                       # a SamVision press is being sent
        self.assertIn("Go Live is being sent", self.say(self.g12, thread=post["ts"])["say"])
        self.d.going_live = 0
        self.assertEqual(self.say(self.g12, thread=post["ts"])["did"], "pulled")

    def test_a4_a_pull_in_the_ledger_is_read_again_right_before_each_approval(self):
        self.listed()

        async def meanwhile(project, what, text, data):
            # Not reachable from Slack (pull refuses during Go Live): the re-read is defense in depth.
            self.gyst()["pulls"] = {self.g12: {"at": MORNING, "by": "jay:slack"}}
            self.n.mail._save("gyst")
            return "gyst-lead"
        self.real._to_coordinator = meanwhile
        r = self.go_live([self.g12, self.g13])
        self.assertEqual(r["approved"], [self.g13])
        self.assertEqual(r["skipped"], [{"key": self.g12, "reason": releasemail.PULL_REASON}])
        self.assertIsNone(self.deploy(self.g12).get("approvedAt"))

    def test_safety_a_pull_writes_no_ticket_state_and_releasemail_names_no_ship_step(self):
        post = self.listed()
        before = self.work_dump()
        self.pull_it(post)
        self.tick(MORNING + 20)
        self.assertEqual(len(self.corrections()), 1)
        self.assertEqual(self.work_dump(), before)
        src = Path(releasemail.__file__).read_text()
        for word in ("confirm", "deploy_go", "deployed", "deploy_request", "act_go_live"):
            self.assertNotIn(word, src)


class FailClosed(PullBase):
    """CC-159: a stored release mail record that is not a list of dicts is unreadable, and ccd never writes over it."""

    KEY = "release_mail:gyst"

    def failed_events(self):
        return [e for e in self.d.events if e[0] == "notify.failed"]

    def test_c5_a_non_list_record_is_never_overwritten_and_nothing_is_sent_for_that_app(self):
        for bad in ("garbage", {"a": 1}, None, 5):
            self.setUp()
            self.store.put(self.KEY, bad)
            self.wipe_notifier()                                   # a restart: the sweep must not write either
            self.tick(DUE)
            self.tick(MORNING)
            self.tick(MORNING + 600)
            self.assertEqual(self.store.get(self.KEY)[0], bad, bad)
            self.assertEqual([m["Subject"] for m in self.mails() if m["Subject"].startswith(GN)], [], bad)
            self.assertEqual([p for p in self.slack_posts if p["text"].startswith(f"*{GN}")], [], bad)
            self.assertEqual(self.corrections(), [], bad)
            with self.assertRaises(ValueError):
                self.n.mail.ledger("gyst")
            self.assertEqual(self.n.mail.rows.get("gyst"), None)   # the bad value is never cached
            self.assertTrue(self.rows("samvision"), bad)           # the other app is still mailed

    def test_c5_a_row_that_is_not_a_dict_counts_as_unreadable(self):
        for bad in ([None], ["x"], [{"window": 1, "state": "delivered"}, 3]):
            self.setUp()
            self.store.put(self.KEY, bad)
            self.wipe_notifier()
            self.tick(DUE)
            self.assertFalse(self.n.mail.readable("gyst"))
            self.assertEqual(self.store.get(self.KEY)[0], bad)
            self.assertEqual([m for m in self.mails() if m["Subject"].startswith(GN)], [])

    def test_c5_an_absent_record_is_empty_and_an_empty_list_is_readable(self):
        self.assertEqual(self.n.mail.ledger("gyst"), [])
        self.store.put(self.KEY, [])
        self.wipe_notifier()
        self.assertEqual(self.n.mail.ledger("gyst"), [])

    def test_c5_a_record_corrupted_while_a_good_copy_is_cached_is_not_overwritten(self):
        post = self.listed()
        self.assertEqual(self.say("GYST-12", thread=post["ts"])["did"], "pulled")   # a pull succeeded first
        good = self.store.get(self.KEY)[0]
        self.assertTrue(good and self.n.mail.rows["gyst"])           # the good copy is cached
        self.store.put(self.KEY, "garbage")
        with self.assertRaises(ValueError):
            self.n.mail._save("gyst")
        self.assertEqual(self.store.get(self.KEY)[0], "garbage")
        self.assertNotIn("gyst", self.n.mail.rows)                   # and the cached copy is dropped
        self.tick(MORNING + 600)                                     # the pending correction must not be sent
        self.assertEqual(self.store.get(self.KEY)[0], "garbage")
        self.assertEqual(self.corrections(), [])

    def test_c5_a_record_repaired_to_an_empty_list_resumes_mail_on_the_next_tick_without_a_restart(self):
        self.store.put(self.KEY, "garbage")
        self.tick(DUE)
        self.assertEqual([m for m in self.mails() if m["Subject"].startswith(GN)], [])
        self.store.put(self.KEY, [])                                 # repaired by hand, no restart
        self.tick(DUE + 60)
        self.assertEqual(len([m for m in self.mails() if m["Subject"].startswith(GN)]), 1)   # the digest is built again
        rows = self.store.get(self.KEY)[0]                           # and the store is written again
        self.assertEqual([r["state"] for r in rows], ["delivered"])

    def test_c6_with_release_email_on_the_daemon_alert_list_holds_the_unreadable_alert_once(self):
        import types
        from ccd import daemon
        self.store.put(self.KEY, "garbage")
        self.tick(DUE)
        stub = types.SimpleNamespace(
            policy=types.SimpleNamespace(problems=lambda: []), host={"data": {}, "oom24h": 0},
            cfg={"disk_warn_percent": 90, "swap_warn_percent": 90},
            herdr_state={"ok": True, "error": None}, gh={}, notifier=self.n)
        self.assertTrue(self.n.settings.get("releaseMail"))
        out = daemon.Daemon._compute_alerts(stub, {"blocked": [], "needs": []})
        self.assertEqual([a["text"] for a in out if a["project"] == "gyst"],
                         [f"{GN} release mail record unreadable"])

    def test_c6_one_alert_while_unreadable_no_failed_event_each_tick_and_the_notifier_starts(self):
        self.store.put(self.KEY, "garbage")
        n = self.wipe_notifier()                                     # Notifier() must not raise on a bad record
        self.assertIsNotNone(n.mail)
        for t in (DUE, DUE + 60, DUE + 120):
            self.tick(t)
        mine = [a for a in n.mail.alerts() if a["project"] == "gyst"]
        self.assertEqual([a["text"] for a in mine], [f"{GN} release mail record unreadable"])
        self.assertEqual(len({a["id"] for a in mine}), 1)
        self.assertEqual([e for e in self.failed_events() if e[2]["data"]["kind"] == "release mail"], [])
        self.assertEqual(n.public()["mail"]["last"]["project"], "samvision")   # status() still works
        self.store.put(self.KEY, [])                                 # repaired: the alert clears
        self.assertEqual([a for a in n.mail.alerts() if a["project"] == "gyst"], [])

    def test_c6_a_slack_pull_is_refused_with_no_event_and_no_write_while_unreadable(self):
        post = self.listed()
        self.store.put(self.KEY, "garbage")
        before = [e for e in self.d.events if e[0] == "release.pulled"]
        item = {"type": "release", "project": "gyst", "window": WED}
        r = run(self.n.mail.pull(item, "GYST-12", {}))
        self.assertEqual(r["did"], "pull_refused")
        self.assertIn("cannot be read", r["say"])
        self.assertIsNone(self.n.mail.find_thread("DJAY", post["ts"]))   # the thread no longer resolves to the app
        self.assertEqual([e for e in self.d.events if e[0] == "release.pulled"], before)
        self.assertEqual(self.store.get(self.KEY)[0], "garbage")


if __name__ == "__main__":
    unittest.main()
