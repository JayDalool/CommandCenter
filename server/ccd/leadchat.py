"""Messages, ccd's side: who each conversation's lead is, delivery, the fixed nudge, and starting a stopped lead.

Mixed into Daemon (daemon.py). The store is chat.Chat (`self.chat`, set by __main__; None = Messages off).

Delivery (Jay's answer C2 b): a message is stored, and the lead gets ONE fixed nudge (NUDGE_TEXT: the conversation
id and the two commands, nothing Jay wrote) through herdr's agent.prompt, only when the lead is idle and its input
line is plainly empty, as the night-shift reminder does. A busy or blocked lead is nudged later by chat_tick; a lead
that never reads is reminded at most NUDGE_MAX times, NUDGE_EVERY apart. The lead reads the words with cc-inbox and
answers with cc-reply (scripts/, ccd/chat_cli.py).

Starting a lead (C7): only when Jay presses Start in Messages, only for a conversation's own lead, and only while
config.json sets "chat_start_leads": true. A start first checks the budgets (ccd/budgets.py, the same report as
Budgets): when the company's or the project's budget is at its hold, the start is refused with what it would exceed
until Jay confirms it (overBudgetOk), and that confirmation is recorded. The start uses herdr's own CLI: a new
workspace at the lead's root (`herdr workspace create --no-focus`), then `herdr agent start <name> --kind claude`
in that workspace's root pane. Nothing is split, moved or closed in Jay's existing layout, and nothing is ever
stopped. This is the one place ccd starts a Claude; README's rule names it.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time

from . import chat as chat_mod
from . import coordinators, registry, sources
from . import herdr as herdr_mod
from . import nightshift as nightshift_mod
from . import notify as notify_mod

log = logging.getLogger("ccd")

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "scripts")
NUDGE_TEXT = ("There is a new message for you in Command Center Messages (conversation: {conv}). Read it with "
              "`{bin}/cc-inbox {conv}` and answer with `{bin}/cc-reply {conv} \"your answer\"` (add --file PATH to "
              "send an image, PDF or Markdown file). Your usual rules, gates and approvals apply to anything it "
              "asks for.")
NUDGE_EVERY = 15 * 60
NUDGE_MAX = 3
CHAT_TICK = 20
# CC-176: Jay's messages left unread since before this ccd started, by more than this, get no tick nudge after a
# deploy (no burst for the 2026-12-07 backlog). They stay listed as unread. Counted from ccd's start, not from now, so
# a lead busy for hours is still nudged for a message sent after the start.
CHAT_BACKLOG_MAX_S = 3600
CTO_MODEL = "opus"
AGENT_RE = re.compile(r"^agent:[a-z0-9_:-]{1,64}$")
QUESTIONS_KV = "chat:questions"     # ccd.db kv: the question messages ccd wrote; no route writes it (CC-092)
QUESTIONS_KEEP = 200
TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9-]{0,20}-\d{1,6}\b")
JAY_PER_MINUTE = 30        # Jay's messages per conversation per minute (a stuck client cannot flood a lead's inbox)


class LeadChat:
    """Daemon mixin. Needs: cfg, panes, herdr, herdr_state, tasks, policy, meter_read_at, _projects, _project,
    _fresh_agent, resync, _event, _broker, _throttle."""

    chat = None
    chat_starter = None   # tests replace the herdr CLI runner: fn(argv) -> (code, stdout, stderr)

    # ---------- who ----------

    def chat_ids(self):
        return [chat_mod.CTO] + [p["key"] for p in self._projects()]

    def _need_chat(self, conv=None):
        from .daemon import ActionError
        if self.chat is None:
            raise ActionError(503, "Messages is not configured")
        if conv is not None and conv not in self.chat_ids():
            raise ActionError(404, "no such conversation")

    def _cto_root(self):
        root = self.cfg.get("chat_cto_root") or os.path.expanduser("~")
        return os.path.realpath(os.path.expanduser(str(root)))

    def chat_lead(self, conv):
        """{name, state: ready|offline|found|multiple|none|unknown, status, paneId, root, model, effort, paused}."""
        if conv == chat_mod.CTO:
            name, root, model, effort, paused = "cto", self._cto_root(), self.cfg.get("chat_cto_model") or CTO_MODEL, \
                "", ""
            pane = None
            if self.herdr_state.get("ok"):
                live = [p for p in sources.agent_panes(self.panes) if p.get("agent_name") == "cto"]
                pane = live[0] if len(live) == 1 else None
                state = "ready" if pane else ("multiple" if live else "none")
            else:
                state = "unknown"
        else:
            proj = self._project(conv)
            name, root = coordinators.canonical(proj), coordinators.root_of(proj)
            model, effort, paused = proj.get("model") or "opus", proj.get("effort") or "", registry.paused(conv) or ""
            pane = None
            if self.herdr_state.get("ok"):
                r = coordinators.resolution(proj, self.panes)
                state = r["state"]
                pane = coordinators.pane_for(proj, self.panes, r)
            else:
                state = "unknown"
        return {"name": name, "state": state, "status": (pane or {}).get("status") if pane else None,
                "paneId": (pane or {}).get("pane_id"), "root": root, "model": model, "effort": effort,
                "paused": paused}

    def _lead_public(self, lead):
        # Paths and models stay on the server; the UI needs who and whether it is running.
        running = lead["state"] == "ready"
        status = lead["status"] if running else None
        return {"name": lead["name"], "state": lead["state"], "status": status,
                "running": running, "idle": running and status in ("idle", "done"), "paused": bool(lead["paused"])}

    # ---------- reads ----------

    def chat_overview(self, actor="jay"):
        self._need_jay(actor)
        self._need_chat()
        summ = self.chat.summary()
        out = []
        for conv in self.chat_ids():
            lead = self.chat_lead(conv)
            name = "CTO" if conv == chat_mod.CTO else (self._project(conv) or {}).get("name") or conv
            s = summ.get(conv) or {"unread": 0, "waiting": 0, "last": None}
            out.append({"id": conv, "name": name, "kind": "cto" if conv == chat_mod.CTO else "project",
                        "lead": self._lead_public(lead), **s, "nudges": self.chat.nudge_state(conv)})
        return {"conversations": out, "canStart": bool(self.cfg.get("chat_start_leads")),
                "unread": sum(c["unread"] for c in out), "limits": {"text": chat_mod.TEXT_MAX,
                                                                   "fileBytes": self.chat.max_bytes,
                                                                   "filesPerMessage": chat_mod.FILES_PER_MESSAGE}}

    def chat_history(self, conv, before=None, limit=50, actor="jay"):
        self._need_jay(actor)
        self._need_chat(conv)
        return {"conversation": conv, "messages": self.chat.history(conv, before, limit),
                "lead": self._lead_public(self.chat_lead(conv))}

    def chat_unread_total(self):
        if self.chat is None:
            return 0
        try:
            return sum(self.chat.unread_for_jay().values())
        except Exception:  # noqa: BLE001 — state() must never fail on Messages
            return 0

    # ---------- Jay's side ----------

    @staticmethod
    def lead_actor(conv):
        """The one agent actor that speaks for a conversation's lead (what cc-inbox and cc-reply send)."""
        return "agent:cto" if conv == chat_mod.CTO else f"agent:lead-{conv}"

    def _side_of(self, actor, conv):
        """jay, or lead when actor is THIS conversation's lead. Any other agent is refused: a lead cannot read or
        write another lead's conversation."""
        from .daemon import ActionError
        if actor == "jay":
            return "jay"
        if isinstance(actor, str) and AGENT_RE.match(actor) and actor == self.lead_actor(conv):
            return "lead"
        raise ActionError(403, f"only Jay or {self.lead_actor(conv)} can use this conversation")

    def _need_jay(self, actor):
        from .daemon import ActionError
        if actor != "jay":
            raise ActionError(403, "only Jay reads Messages here; a lead uses cc-inbox")

    def _jay_rate(self, conv):
        from .daemon import ActionError
        now = time.monotonic()
        recent = getattr(self, "_chat_sent", None)
        if recent is None:
            recent = self._chat_sent = {}
        q = [t for t in recent.get(conv, ()) if now - t < 60]
        if len(q) >= JAY_PER_MINUTE:
            raise ActionError(429, f"at most {JAY_PER_MINUTE} messages a minute in one conversation; wait a moment")
        q.append(now)
        recent[conv] = q

    async def chat_send(self, conv, body, actor, *, verified_jay=False):
        """POST /api/chat/{conv}/messages. Jay: store and deliver. An agent: the lead's reply (cc-reply)."""
        from .daemon import ActionError
        self._need_chat(conv)
        side = self._side_of(actor, conv)
        files = body.get("files") or []
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            raise ActionError(400, "files must be a list of file ids")
        reply_to = body.get("replyTo")
        if side == "lead":
            self._throttle(f"chat-reply:{conv}", 1.0)
            msg = self._chat_add(conv, "lead", actor, body.get("text") or "", via="cli", reply_to=reply_to,
                                 file_ids=files)
            self._event("chat", "chat.reply", f"{msg['author']} replied in Messages ({conv})", project=self._proj_key(conv),
                        data={"conversation": conv, "messageId": msg["id"], "author": actor,
                              "files": len(msg["files"])})
            return {"ok": True, "message": msg}
        from .notify import BARE_APPROVE_RE
        self._jay_rate(conv)
        text = body.get("text") or ""
        if reply_to is not None:
            state, info = self._question_binding(conv, reply_to)
            if state == "bound":
                return await self._answer_from_messages(conv, body, text, files, reply_to, info,
                                                        proven=actor == "jay" and verified_jay)
        bare = not files and reply_to is None and isinstance(text, str) and BARE_APPROVE_RE.fullmatch(text)
        ref = chat_mod.REQUEST_SOURCE_REF if (
            verified_jay and reply_to is None and self._may_be_request(conv, text)) else None
        proven = actor == "jay" and verified_jay
        # CC-087: a share change binds to this row only when it is Jay's own message to the CTO under Developer Unlock.
        proof = "developer" if proven and conv == chat_mod.CTO else None
        msg = self._chat_add(conv, "jay", "jay", text, via="app", ref=ref, reply_to=reply_to, file_ids=files,
                             proven=proven, seen=bool(bare and proven), proof=proof)
        if bare and proven:
            notifier = self.notifier
            result = await notifier.match_bare_approve(text, conv, at=msg["at"], via="messages") if notifier else None
            self._chat_ccd_reply(conv, msg, result["say"] if result else "Open Needs You in CommandCenter to approve.")
            delivery = "handled"
        else:
            if bare:
                self._chat_ccd_reply(conv, msg, "Not an approval: unlock CommandCenter on this device to approve "
                                               "from Messages.")
            elif files and reply_to is None and isinstance(text, str) and BARE_APPROVE_RE.fullmatch(text):
                # CC-083 (Codex p7 1): a forwarded file never approves, keyed or bare; Jay types it himself.
                self._chat_ccd_reply(conv, msg, "Not approved: this message forwards a file. Type approve KEY yourself.")
            delivery = await self._chat_deliver(conv)
            if reply_to is not None and state == "unbound":
                self._chat_ccd_reply(conv, msg, f"Not recorded as an answer: reply to CommandCenter's question "
                                                f"message for {info}.", relay=False)
        self._event("chat", "chat.sent", f"Jay messaged {self.chat_lead(conv)['name']} ({delivery})",
                    project=self._proj_key(conv), data={"conversation": conv, "messageId": msg["id"],
                                                        "delivery": delivery, "files": len(msg["files"])})
        return {"ok": True, "message": msg, "delivery": delivery}

    def _chat_ccd_reply(self, conv, original, text, relay=True):
        # CC-083: callers cannot claim the system author, and a system reply never enters the lead's inbox.
        from .notify import approval_reply_parts
        text = chat_mod.SECRET_RE.sub("[redacted]", text)
        text = "".join(c for c in text if chat_mod.ok_text_char(c))
        for part in approval_reply_parts(text):
            msg = self._chat_add(conv, "lead", "ccd", part, reply_to=original["id"])
            if not relay:
                continue        # CC-092: the Slack DM already shows the questions; these notes stay in Messages
            self._event("chat", "chat.reply", f"CommandCenter replied in Messages ({conv})", project=self._proj_key(conv),
                        data={"conversation": conv, "messageId": msg["id"], "author": "ccd", "files": 0})

    # ---------- CC-092: answer a ticket's questions by replying to ccd's question message ----------

    def _questions_to_messages(self, ticket):
        """One lead-side message from ccd per batch of open questions in one of Jay's own projects, with its record
        in ccd.db kv. Never raises (it runs inside a pipeline step) and relays nothing to Slack: the DM shows them."""
        try:
            key, conv = ticket["key"], ticket["project"]
            if (self.chat is None or conv not in self.chat_ids() or conv == chat_mod.CTO
                    or registry.class_of(conv) != "own" or registry.paused(conv)):
                return
            qs = self._open_plain_questions(key)
            if not qs:
                return
            qids = [q["id"] for q in qs]
            records = self.store.get(QUESTIONS_KV, {})[0] or {}
            if any(r.get("key") == key and r.get("qids") == qids for r in records.values()):
                return
            cut = notify_mod._cut
            lines = [f"CommandCenter: {key} has {len(qs)} open question{'s' if len(qs) != 1 else ''}, written by an "
                     f"agent. Reply to this message to answer; Developer Unlock needed. An answer never approves a "
                     f"plan, merge or deploy."]
            for i, q in enumerate(qs, 1):
                lines.append(f"{i}. {cut(q['text'], 400)}" if len(qs) > 1 else cut(q["text"], 400))
                if q.get("kind") == "choice":
                    for j, o in enumerate(q.get("options") or []):
                        mark = f"{notify_mod.LETTERS[j]})" if len(qs) > 1 and j < len(notify_mod.LETTERS) else f"{j + 1}."
                        rec = "  (recommended)" if q.get("recommended") == j else ""
                        lines.append(f"   {mark} {cut(o, 200)}{rec}")
                elif q.get("kind") == "yesno":
                    lines.append("   yes or no")
            text = chat_mod.SECRET_RE.sub("[redacted]", "\n".join(lines))
            text = "".join(c for c in text if chat_mod.ok_text_char(c))[:chat_mod.TEXT_MAX]
            msg = self._chat_add(conv, "lead", "ccd", text, via="cli", ref=f"questions:{key}")
            records[str(msg["id"])] = {"key": key, "conversation": conv, "qids": qids, "digest": self._qdigest(qs),
                                       "at": msg["at"]}
            for old in sorted(records, key=int)[:-QUESTIONS_KEEP]:
                del records[old]
            self.store.put(QUESTIONS_KV, records)
        except Exception as e:  # noqa: BLE001
            log.warning("questions to Messages failed: %s", type(e).__name__)

    def _open_plain_questions(self, key):
        """The ticket's open questions that are not task-checks; None when they cannot be read."""
        try:
            qs = self.task_work(key).get("questions") or []
        except Exception:  # noqa: BLE001
            return None
        return [q for q in qs if q.get("answer") is None and not q.get("purpose")]

    def _still_matches(self, conv, rec):
        """(say, questions): say is why this recorded message may not be answered now, else None. CC-092: the row
        must still BE the ticket's open question set (same ids, same text digest), in this project, own and live;
        a replaced, answered, newer-batch or unreadable set records nothing."""
        key = rec["key"]
        if registry.class_of(conv) != "own" or registry.paused(conv):
            return "This project does not take answers from Messages; nothing recorded.", None
        try:
            mine = self.tasks.get(key)["project"] == conv
        except Exception:  # noqa: BLE001
            mine = False
        if not mine:
            return "That message is not for a ticket of this project; nothing recorded.", None
        now = self._open_plain_questions(key)
        if now is None:
            return "Could not read that ticket's questions; nothing recorded.", None
        by_id = {q["id"]: q for q in now}
        qs = [by_id.get(i) for i in rec["qids"]]
        if None in qs or self._qdigest(qs) != rec.get("digest"):
            return "These questions changed since this message; nothing recorded.", None
        if len(now) != len(qs):
            return f"A newer question message for {key} is open; reply to that one. Nothing recorded.", None
        return None, qs

    @staticmethod
    def _qdigest(qs):
        import hashlib
        return hashlib.sha256(json.dumps([[q["id"], q["text"], q.get("options")] for q in qs]).encode()).hexdigest()[:16]

    def _question_binding(self, conv, reply_to):
        """("bound", record) only for a message ccd wrote (chat row AND ccd's own kv record); ("unbound", key) for a
        message that looks like one (ccd's own question row without a record, or a lead message naming a ticket with
        open questions); else (None, None)."""
        try:
            row = self.chat.get(reply_to)
        except chat_mod.ChatError:
            return None, None
        if row["conversation"] != conv or row["side"] != "lead":
            return None, None
        ref = row.get("ref") or ""
        if row["author"] == "ccd":
            if not ref.startswith("questions:"):
                return None, None
            key = ref[len("questions:"):]
            rec = (self.store.get(QUESTIONS_KV, {})[0] or {}).get(str(row["id"]))
            if rec and rec.get("key") == key and rec.get("conversation") == conv:
                return "bound", rec
            return "unbound", key
        for key in dict.fromkeys(TICKET_RE.findall(row.get("text") or "")):
            try:
                mine = self.tasks.get(key)["project"] == conv
            except Exception:  # noqa: BLE001
                continue
            if mine and self._open_plain_questions(key):
                return "unbound", key
        return None, None

    async def _answer_from_messages(self, conv, body, text, files, reply_to, rec, proven):
        """Jay's reply to ccd's question message. Only a proven, still-valid, parseable reply records anything,
        and then only as an answer: never an approval (the bare-approve matcher is not called)."""
        key = rec["key"]
        answers, say, to_lead = None, None, False
        if not proven:
            say = "Not recorded: unlock CommandCenter on this device to answer from Messages."
        elif isinstance(text, str) and text.rstrip().endswith("?"):
            say, to_lead = "Sent to the lead as your question; nothing recorded.", True
        elif files:
            say = "An answer is text only; nothing recorded."
        else:
            say, qs = self._still_matches(conv, rec)
            if not say:
                answers, bad = notify_mod.parse_answers(qs, text)
                if bad:
                    say = bad["say"]
        msg = self._chat_add(conv, "jay", "jay", text, via="app", reply_to=reply_to, file_ids=files,
                             proven=proven, seen=not to_lead)
        delivery = "handled"
        if to_lead:
            delivery = await self._chat_deliver(conv)
        if answers:
            try:
                r = await self.task_answers(key, {"answers": answers}, actor="jay", developer=True, via="messages")
                say = notify_mod.answered_say(r)
            except Exception as e:  # noqa: BLE001
                why = notify_mod._cut(e.message, 200) if hasattr(e, "message") else notify_mod.error_line(e)
                say = f"Could not record that: {why}."
        self._chat_ccd_reply(conv, msg, say, relay=False)
        self._event("chat", "chat.sent", f"Jay answered in Messages ({conv})", project=self._proj_key(conv),
                    data={"conversation": conv, "messageId": msg["id"], "delivery": delivery, "files": len(msg["files"])})
        return {"ok": True, "message": msg, "delivery": delivery}

    def _may_be_request(self, conv, text):
        """CC-093: decided once, when the message arrives, and stored as the direct-jay ref. Refused when it is
        under four words or read as a pick or an approve by notify's parsers; when the project has an open
        question for Jay or the lead's last message asked one; or when it names the ticket key or PR of any open
        need in the project, in any letter case ("approve the plan for GYST-210"). Other open gates, tasks and
        actions do not block a request. If the state cannot be read, refuse."""
        from .notify import APPROVE_RE, looks_like_pick, named_answers

        text = str(text or "")
        # The parsers that decide what an answer is elsewhere, not a second list: "1, 2 and 3" is a pick however
        # many words it has.
        if len(text.split()) < 4 or APPROVE_RE.match(text) or looks_like_pick(text) or named_answers(text):
            return False
        try:
            # A question the lead typed in Messages is a chat row, not an open need: when the last message in the
            # conversation is the lead's and asks something, Jay's next message may be the answer.
            last = self.chat.history(conv, limit=1) if getattr(self, "chat", None) is not None else []
            if last and last[-1]["side"] == "lead" and "?" in (last[-1]["text"] or ""):
                return False
            needs = [n for n in self.state().get("needs") or [] if n.get("project") == conv]
            if any(n.get("kind") == "questions" for n in needs):
                return False
            for n in needs:
                ref = str(n.get("ref") or "")
                # Only a ticket key or a PR number is a name; refs like "actions" or "CI" are board labels, and
                # comparing them would refuse "add a filter to the actions page".
                if self._KEY_REF.fullmatch(ref):
                    # Leading zeros are optional ("GYST-1" names GYST-001), so the padded form cannot be dodged.
                    prefix, number = ref.rsplit("-", 1)
                    if re.search(rf"(?<![A-Za-z0-9-]){re.escape(prefix)}-0*{int(number)}(?![A-Za-z0-9])", text, re.I):
                        return False
                    numbers = self._linked_pr_numbers(ref)
                elif re.fullmatch(r"#\d{1,9}", ref):
                    numbers = [int(ref[1:])]
                else:
                    continue
                # Needs carry no PR field: a ticket's PR comes from its link. "#210", "PR 210" and the PR URL, as
                # whole numbers, so "#21" does not name PR 210.
                if any(re.search(rf"(?:#|\b(?:pr|pull\s+request)[\s:#-]*|/pull/){num}(?!\d)", text, re.I) for num in numbers):
                    return False
        except Exception:  # noqa: BLE001
            return False  # cannot tell what is open: treat it as an answer
        return True

    _KEY_REF = re.compile(r"[A-Z][A-Z0-9-]{0,20}-\d{1,6}")

    def _linked_pr_numbers(self, key):
        """PR numbers linked to a ticket; none when it has no PR or is not a task-store ticket."""
        if self.tasks is None or not self.tasks.exists(key):
            return []
        return [l["number"] for l in self.tasks.get(key)["links"] if l["kind"] == "pr" and l.get("number")]

    async def deliver_to_lead(self, conversation, text, *, via="slack", ref=None, author="jay", verified_jay=False,
                              top_level=False, slack_verified=False):
        """Jay's words for a lead from somewhere other than HQ (Slack). Stored and delivered like an HQ message;
        never starts a lead (that needs Jay's press and budget check in HQ). Returns {ok, message, delivery}."""
        from .daemon import ActionError
        self._need_chat(conversation)
        if author != "jay":
            raise ActionError(403, "only Jay's words are delivered to a lead")
        if via not in ("slack", "app"):
            raise ActionError(400, "via must be slack or app")
        self._jay_rate(conversation)
        # Preserve any ticket reference, while keeping ccd relays out of the direct-request filing path.
        # CC-093: a Slack message is a candidate only when it is top-level (thread_ts absent or its own ts); a thread
        # reply answers something and is stored without the mark, so no unmatched thread can slip through as a request.
        # CC-087: the transport, by itself, cannot distinguish Jay's words from a relay; the mark is decided on the
        # incoming ref, before the request mark below changes it.
        proof = "slack" if slack_verified and via == "slack" and ref is None and conversation == chat_mod.CTO else None
        if verified_jay and via == "slack" and top_level and self._may_be_request(conversation, text):
            ref = f"{chat_mod.REQUEST_SOURCE_REF}:{ref}" if ref else chat_mod.REQUEST_SOURCE_REF
        msg = self._chat_add(conversation, "jay", "jay", text, via=via, ref=ref, proof=proof)
        delivery = await self._chat_deliver(conversation)
        self._event("chat", "chat.sent", f"Jay messaged {self.chat_lead(conversation)['name']} from {via} ({delivery})",
                    project=self._proj_key(conversation), data={"conversation": conversation, "messageId": msg["id"],
                                                                "delivery": delivery, "via": via})
        return {"ok": True, "message": msg, "delivery": delivery}

    def chat_seen(self, conv, body, actor):
        from .daemon import ActionError
        self._need_chat(conv)
        if self._side_of(actor, conv) != "jay":
            raise ActionError(403, "agents read with cc-inbox")
        try:
            n = self.chat.mark_seen(conv, "lead", body.get("upTo"))
        except chat_mod.ChatError as e:
            raise ActionError(e.status, e.message)
        if n:
            self._event("chat", "chat.seen", f"Jay read {n} message(s) ({conv})", project=self._proj_key(conv),
                        data={"conversation": conv, "count": n})
        return {"ok": True, "seen": n}

    # ---------- the lead's side ----------

    def chat_inbox(self, conv, actor, peek=False):
        """GET /api/chat/{conv}/inbox, for cc-inbox: Jay's unread messages, oldest first, then marked read."""
        from .daemon import ActionError
        self._need_chat(conv)
        if actor == "jay":
            raise ActionError(403, "the inbox is the lead's; Jay reads the conversation")
        self._side_of(actor, conv)
        msgs = self.chat.unseen(conv, "jay")
        if msgs and not peek:
            self.chat.mark_seen(conv, "jay", msgs[-1]["id"])
            self._event("chat", "chat.read", f"{actor} read {len(msgs)} message(s) ({conv})",
                        project=self._proj_key(conv), data={"conversation": conv, "count": len(msgs), "author": actor})
        recent = self.chat.history(conv, limit=12)
        return {"conversation": conv, "messages": msgs, "recent": [m for m in recent if m["id"] not in
                                                                    {x["id"] for x in msgs}]}

    # ---------- shared ----------

    @staticmethod
    def _proj_key(conv):
        return None if conv == chat_mod.CTO else conv

    def _chat_add(self, conv, side, author, text, **kw):
        from .daemon import ActionError
        try:
            return self.chat.add(conv, side, author, text, **kw)
        except chat_mod.ChatError as e:
            raise ActionError(e.status, e.message)

    async def chat_upload(self, conv, name, chunks, actor, length=None):
        from .daemon import ActionError
        self._need_chat(conv)
        side = self._side_of(actor, conv)
        try:
            row = await self.chat.upload(conv, side, actor, name, chunks, length=length)
        except chat_mod.ChatError as e:
            raise ActionError(e.status, e.message)
        return row

    def chat_open_file(self, fid, actor="jay"):
        """A file's bytes. Jay opens any; a lead only files in its own conversation (others look missing)."""
        from .daemon import ActionError
        self._need_chat()
        if actor != "jay":
            row = self.chat.file(fid) if chat_mod.ID_RE.match(fid or "") else None
            if not row or actor != self.lead_actor(row["conversation"]):
                raise ActionError(404, "no such file")
        try:
            return self.chat.open(fid)
        except chat_mod.ChatError as e:
            raise ActionError(e.status, e.message)
        except FileNotFoundError:
            raise ActionError(404, "no such file")

    # ---------- delivery ----------

    def nudge_text(self, conv):
        return NUDGE_TEXT.format(conv=conv, bin=SCRIPTS)

    async def _chat_deliver(self, conv, reminder=False):
        """Nudge the lead now if it can take it. Returns nudged | queued | lead-offline | lead-paused."""
        lead = self.chat_lead(conv)
        if lead["paused"]:
            return "lead-paused"
        if lead["state"] != "ready":
            return "lead-offline"
        st = self.chat.nudge_state(conv)
        if not reminder and st["count"] and st["lastAt"] and time.time() - st["lastAt"] < NUDGE_EVERY:
            return "nudged"      # already told about unread messages; cc-inbox shows this one too
        try:
            agent = await self._fresh_agent(lead["paneId"])
        except Exception:  # noqa: BLE001 — ActionError (herdr down, gone): the message waits
            return "queued"
        if agent["status"] not in ("idle", "done"):
            return "queued"
        try:
            screen = await self.herdr.read_tail(agent["pane_id"], 40)
        except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError):
            return "queued"
        if nightshift_mod.input_is_empty(screen["text"], named_border=True) is not True:
            return "queued"      # never submit a half-typed draft of Jay's in that pane
        if agent["pane_id"] in self._resetting:      # CC-070: a lead reset holds the pane; the message waits a tick
            return "queued"
        self._broker("pane.input", self._proj_key(conv), f"messages nudge -> pane {agent['pane_id']}")
        try:
            sent = await self._pane_send(agent["pane_id"], lambda: self.herdr.prompt(
                agent["pane_id"], self.nudge_text(conv)), jay=False)
        except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
            log.warning(json.dumps({"msg": "messages nudge failed", "conversation": conv, "error": str(e)[:160]}))
            return "queued"
        if sent is self.PANE_SKIPPED:
            return "queued"
        self.chat.nudged(conv)
        self._event("action", "action.chat_nudge", f"messages {'reminder' if reminder else 'nudge'} → {lead['name']}",
                    project=self._proj_key(conv), agent_id=agent["pane_id"], data={"kind": "chat_nudge",
                                                                                   "conversation": conv})
        return "nudged"

    async def chat_loop(self):
        while not self._stopping:
            await asyncio.sleep(CHAT_TICK)
            try:
                await self.chat_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — Messages must never take ccd down
                log.warning(json.dumps({"msg": "messages tick failed", "error": repr(e)[:200]}))

    async def chat_tick(self, now=None):
        """Nudge each idle lead that has unread messages from Jay and has not been nudged for them yet; remind it
        NUDGE_EVERY later, at most NUDGE_MAX times in all, until it reads them."""
        if self.chat is None or not self.herdr_state.get("ok"):
            return
        now = time.time() if now is None else now
        for conv in self.chat.waiting_conversations():
            if conv not in self.chat_ids():
                continue
            newest = self.chat.newest_waiting_at(conv)
            if newest is not None and newest < self.started - CHAT_BACKLOG_MAX_S:
                continue
            st = self.chat.nudge_state(conv)
            if st["count"] >= NUDGE_MAX or (st["lastAt"] and now - st["lastAt"] < NUDGE_EVERY):
                continue
            await self._chat_deliver(conv, reminder=st["count"] > 0)
        try:
            self.chat.prune_pending()
        except Exception as e:  # noqa: BLE001
            log.warning(json.dumps({"msg": "messages prune failed", "error": repr(e)[:200]}))

    # ---------- starting a stopped lead (C7) ----------

    def chat_budget_check(self, conv):
        return self.budget_lines(self._proj_key(conv))

    def _herdr_cli(self, argv):
        if self.chat_starter is not None:
            return self.chat_starter(argv)
        herdr = os.path.abspath(shutil.which("herdr") or os.path.expanduser("~/.local/bin/herdr"))
        r = subprocess.run([herdr, *argv], capture_output=True, text=True, timeout=120, check=False)
        return r.returncode, r.stdout, r.stderr

    async def chat_start(self, conv, body, actor):
        """POST /api/chat/{conv}/start: Jay starts this conversation's lead (C7)."""
        from .daemon import ActionError
        self._need_chat(conv)
        if actor != "jay":
            raise ActionError(403, "only Jay starts a lead")
        if not self.cfg.get("chat_start_leads"):
            raise ActionError(409, "starting leads from Messages is switched off (config.json chat_start_leads)")
        lead = self.chat_lead(conv)
        if lead["paused"]:
            raise ActionError(409, f"{conv} is paused ({lead['paused']}); its lead is not started")
        if not self.herdr_state.get("ok"):
            raise ActionError(503, "herdr unreachable")
        await self.resync("action")
        lead = self.chat_lead(conv)
        if lead["state"] == "ready":
            delivery = await self._chat_deliver(conv)
            return {"ok": True, "started": False, "lead": self._lead_public(lead), "delivery": delivery}
        if lead["state"] in ("found", "multiple"):
            raise ActionError(409, f"a Claude is already running at {lead['name']}'s folder but is not identified as "
                                   f"its lead; adopt it in Workspace instead of starting another")
        if not os.path.isdir(lead["root"]):
            raise ActionError(409, f"{lead['name']}'s folder is not on this server")
        over = self.chat_budget_check(conv)
        approval = self.budget_press("lead start", self._proj_key(conv), body.get("overBudgetOk"), lines=over)
        if approval:
            return approval
        self._throttle(f"chat-start:{conv}", 30.0)
        label = f"lead {lead['name']}"
        code, out, err = await asyncio.to_thread(self._herdr_cli, ["workspace", "create", "--cwd", lead["root"],
                                                                   "--label", label, "--no-focus"])
        try:
            pane_id = ((json.loads(out or "{}").get("result") or {}).get("root_pane") or {}).get("pane_id")
        except ValueError:
            pane_id = None
        if code != 0 or not isinstance(pane_id, str) or not pane_id:
            self._event("action", "action.failed", f"starting {lead['name']} failed", severity="warn",
                        project=self._proj_key(conv), data={"kind": "chat_start", "error": (err or out)[:160]})
            raise ActionError(502, f"herdr could not create the lead's workspace: {(err or out).strip()[:160]}")
        args = ["-n", lead["name"], "--rc", lead["name"], "--model", lead["model"]]
        if lead["effort"]:
            args += ["--effort", lead["effort"]]
        self._broker("pane.input", self._proj_key(conv), f"messages start {lead['name']} in pane {pane_id}")
        code, out, err = await asyncio.to_thread(self._herdr_cli, ["agent", "start", lead["name"], "--kind", "claude",
                                                                   "--pane", pane_id, "--timeout", "90000", "--", *args])
        if code != 0:
            self._event("action", "action.failed", f"starting {lead['name']} failed", severity="warn",
                        project=self._proj_key(conv), data={"kind": "chat_start", "pane": pane_id,
                                                             "error": (err or out)[:160]})
            raise ActionError(502, f"herdr could not start {lead['name']} (workspace '{label}' is left open): "
                                   f"{(err or out).strip()[:160]}")
        self._event("action", "action.chat_start", f"Jay started {lead['name']} from Messages",
                    project=self._proj_key(conv), agent_id=pane_id,
                    data={"kind": "chat_start", "conversation": conv, "overBudget": bool(over)})
        await self.resync("action")
        delivery = "queued"
        if self.chat.unseen(conv, "jay"):
            delivery = await self._chat_deliver(conv)
        return {"ok": True, "started": True, "lead": self._lead_public(self.chat_lead(conv)), "delivery": delivery}
