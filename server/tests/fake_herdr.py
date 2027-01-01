"""A herdr server that speaks the real 0.9.3 wire protocol, for tests.

It serves a snapshot you control, keeps subscriptions open, pushes events on
demand, records every call, and can drop every connection or go away entirely
— which is how the reconnect and resync paths are proven without touching the
real herdr.
"""
import asyncio
import copy
import json
import os
import tempfile
import threading
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"


def load_snapshot(name="snapshot_named.json"):
    return json.loads((FIXTURES / name).read_text())["result"]["snapshot"]


class FakeHerdr:
    def __init__(self, snapshot=None, protocol=22):
        self.snapshot = copy.deepcopy(snapshot if snapshot is not None else load_snapshot())
        self.protocol = protocol
        self.calls = []
        self.subscriptions = []        # list of (subscription list, writer)
        self.tails = {}                # pane_id -> text
        self.fail_methods = {}         # method -> (code, message)
        # CC-070: an input-box model for the lead auto reset. A pane id in `boxes` has a Claude input box:
        # send_text types into it, Backspace removes the last character, Enter submits it and agent.read draws it with
        # its slash menu (strip_ansi true or false). `cursor` is None (after the text) or an index into it. A pane
        # that is not in `boxes` keeps the fixed tail, so every older test is unchanged.
        self.boxes = {}                # pane_id -> {"text": str, "cursor": int | None}
        self.submitted = []            # (pane_id, text) for every Enter on a modelled box
        self.clear_to = None           # a session id: submitting /clear moves the pane's agent to it
        self.menu_selected = None      # the slash-menu row to highlight instead of the first match
        self.hang_methods = set()      # methods that never answer (a hung herdr)
        self.reads = []                # (pane_id, strip_ansi) for every agent.read
        self.dir = tempfile.mkdtemp(prefix="fake-herdr-")
        self.path = os.path.join(self.dir, "herdr.sock")
        self.loop = None
        self.server = None
        self._thread = None

    # ---------- lifecycle ----------

    async def start(self):
        self.loop = asyncio.get_running_loop()
        self.server = await asyncio.start_unix_server(self._client, path=self.path)

    async def stop(self):
        await self.drop_subscriptions()
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    def start_in_thread(self):
        """Run on its own loop in a thread (for Starlette's TestClient, which owns another loop)."""
        ready = threading.Event()

        def run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self.start())
            ready.set()
            loop.run_forever()

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        ready.wait(5)
        return self

    def run(self, coro_fn, *args):
        """Call an async method of this fake from another thread and wait for it."""
        return asyncio.run_coroutine_threadsafe(coro_fn(*args), self.loop).result(5)

    def stop_thread(self):
        if self.loop and self._thread:
            self.run(self.stop)
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(5)

    # ---------- controls ----------

    def agent(self, pane_id):
        return next(a for a in self.snapshot["agents"] if a["pane_id"] == pane_id)

    def pane(self, pane_id):
        return next(p for p in self.snapshot["panes"] if p["pane_id"] == pane_id)

    def set_status(self, pane_id, status):
        self.agent(pane_id)["agent_status"] = status
        self.pane(pane_id)["agent_status"] = status

    def bump_seq(self, pane_id):
        """herdr moves state_change_seq whenever the pane's state changes (CC-077 reads it as "not quiet")."""
        for row in (self.agent(pane_id), self.pane(pane_id)):
            row["state_change_seq"] = row.get("state_change_seq", 0) + 1

    def add_agent(self, pane_id, cwd, name=None, status="idle", workspace_id="wE"):
        pane = {"pane_id": pane_id, "workspace_id": workspace_id, "tab_id": f"{workspace_id}:t1",
                "agent_status": status, "cwd": cwd, "foreground_cwd": cwd, "terminal_title_stripped": "x",
                "state_change_seq": 1}
        agent = dict(pane, agent="claude",
                     agent_session={"agent": "claude", "kind": "id", "source": "herdr:claude", "value": f"s-{pane_id}"})
        if name:
            agent["name"] = name
        self.snapshot["panes"].append(pane)
        self.snapshot["agents"].append(agent)

    def remove_agent(self, pane_id):
        self.snapshot["agents"] = [a for a in self.snapshot["agents"] if a["pane_id"] != pane_id]
        self.snapshot["panes"] = [p for p in self.snapshot["panes"] if p["pane_id"] != pane_id]

    async def push(self, event, data):
        """Send one event line to every open subscription."""
        line = (json.dumps({"event": event, "data": dict(data, type=event)}) + "\n").encode()
        for _, w in list(self.subscriptions):
            try:
                w.write(line)
                await w.drain()
            except (ConnectionError, OSError):
                pass

    async def push_status(self, pane_id, status):
        """Exactly what herdr 0.9.3 sends: a DOTTED name, unlike structural events."""
        self.set_status(pane_id, status)
        line = (json.dumps({"data": {"agent": "claude", "agent_status": status, "pane_id": pane_id,
                                     "workspace_id": "wE"}, "event": "pane.agent_status_changed"}) + "\n").encode()
        for _, w in list(self.subscriptions):
            try:
                w.write(line)
                await w.drain()
            except (ConnectionError, OSError):
                pass

    async def drop_subscriptions(self):
        for _, w in list(self.subscriptions):
            w.close()
        self.subscriptions.clear()

    def watched_panes(self):
        """pane_ids the latest subscription asked status changes for."""
        if not self.subscriptions:
            return set()
        subs = self.subscriptions[-1][0]
        return {s["pane_id"] for s in subs if s.get("type") == "pane.agent_status_changed"}

    # ---------- the modelled input box (CC-070) ----------

    COMMANDS = (("/clear", "Clear conversation history and free up context"),
                ("/compact", "Clear history but keep a summary in context"),
                ("/config", "Open config panel"), ("/context", "Show current context usage"))

    def render_box(self, pane_id, strip):
        """What a real Claude pane shows: the assistant's last line, the framed box and, for a typed slash command,
        the menu below it with the first match highlighted (dim rows for the others). Styled unless `strip`."""
        box = self.boxes[pane_id]
        text, cur = box["text"], box.get("cursor")
        cur = len(text) if cur is None else cur
        rev = (lambda s: s) if strip else (lambda s: f"\x1b[7m{s}\x1b[27m")
        rows = text.split("\n")
        width = 44
        out = ["assistant text", "╭" + "─" * width + "╮"]
        pos = 0
        for i, row in enumerate(rows):
            lead = "> " if i == 0 else "  "
            end = pos + len(row)
            if pos <= cur <= end and (i == len(rows) - 1 or cur < end + 1):
                before, at, after = row[:cur - pos], row[cur - pos:cur - pos + 1] or " ", row[cur - pos + 1:]
                body = before + rev(at) + after
                shown = len(before) + 1 + len(after)
            else:
                body, shown = row, len(row)
            out.append("│ " + lead + body + " " * max(0, width - 3 - len(lead) + 1 - shown) + "│")
            pos = end + 1
        out.append("╰" + "─" * width + "╯")
        if text.startswith("/") and "\n" not in text:
            # A forced selection shows the whole list, as a fuzzy menu would with the highlight on another row.
            match = [c for c in self.COMMANDS if c[0].startswith(text) or self.menu_selected]
            sel = self.menu_selected or (match[0][0] if match else None)
            for cmd, desc in match:
                row = f"  {cmd:<12}{desc}"
                if strip:
                    out.append(row)
                elif cmd == sel:
                    out.append(f"\x1b[38;5;105m{row}\x1b[39m")
                else:
                    out.append(f"\x1b[2m{row}\x1b[22m")
        return "\n".join(out)

    def type_into(self, pane_id, text):
        box = self.boxes[pane_id]
        cur = box.get("cursor")
        if cur is None:
            box["text"] += text
        else:
            box["text"] = box["text"][:cur] + text + box["text"][cur:]
            box["cursor"] = cur + len(text)

    def press(self, pane_id, key):
        box = self.boxes[pane_id]
        if key == "Backspace":
            cur = len(box["text"]) if box.get("cursor") is None else box["cursor"]
            if cur:
                box["text"] = box["text"][:cur - 1] + box["text"][cur:]
                box["cursor"] = None if box.get("cursor") is None else cur - 1
        elif key == "Enter":
            text, box["text"], box["cursor"] = box["text"], "", None
            self.submitted.append((pane_id, text))
            if text == "/clear" and self.clear_to:
                self.agent(pane_id)["agent_session"]["value"] = self.clear_to
                self.pane(pane_id)["agent_session"]["value"] = self.clear_to

    # ---------- protocol ----------

    async def _client(self, reader, writer):
        keep = False
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                req = json.loads(line)
                method, params, rid = req.get("method"), req.get("params") or {}, req.get("id")
                self.calls.append((method, params))
                if method in self.hang_methods:
                    await asyncio.sleep(2.5)       # past ccd's own call timeout, short enough that stop() is not held
                if method in self.fail_methods:
                    code, msg = self.fail_methods[method]
                    reply = {"id": rid, "error": {"code": code, "message": msg}}
                elif method == "ping":
                    reply = {"id": rid, "result": {"type": "pong", "version": "0.9.3", "protocol": self.protocol}}
                elif method == "session.snapshot":
                    reply = {"id": rid, "result": {"type": "session_snapshot", "snapshot": copy.deepcopy(self.snapshot)}}
                elif method == "events.subscribe":
                    self.subscriptions.append((params.get("subscriptions") or [], writer))
                    reply = {"id": rid, "result": {"type": "subscription_started"}}
                    keep = True
                elif method == "agent.read":
                    target = params.get("target")
                    a = next((x for x in self.snapshot["agents"] if target in (x["pane_id"], x.get("name"))), None)
                    if a is None:
                        reply = {"id": rid, "error": {"code": "agent_not_found", "message": f"agent target {target} not found"}}
                    else:
                        self.reads.append((a["pane_id"], params.get("strip_ansi")))
                        text = self.tails.get(a["pane_id"], "line one\nline two")
                        if a["pane_id"] in self.boxes:
                            text = self.render_box(a["pane_id"], bool(params.get("strip_ansi")))
                        reply = {"id": rid, "result": {"type": "agent_read", "read": {
                            "pane_id": a["pane_id"], "workspace_id": "wE", "tab_id": "wE:t1", "source": "recent",
                            "format": "text", "text": text, "revision": 1, "truncated": False}}}
                elif method in ("agent.focus", "agent.prompt", "pane.send_text", "pane.send_keys", "workspace.focus", "tab.focus"):
                    pid = params.get("pane_id")
                    if pid in self.boxes and method == "pane.send_text":
                        self.type_into(pid, params.get("text") or "")
                    elif pid in self.boxes and method == "pane.send_keys":
                        for k in params.get("keys") or []:
                            self.press(pid, k)
                    reply = {"id": rid, "result": {"type": "ok"}}
                else:
                    reply = {"id": rid, "error": {"code": "unknown_method", "message": method}}
                writer.write((json.dumps(reply) + "\n").encode())
                await writer.drain()
                if keep:
                    # A subscription holds the connection until it is dropped.
                    while not writer.is_closing():
                        if await reader.read(1) == b"":
                            break
                    break
        except (ConnectionError, OSError, json.JSONDecodeError):
            pass
        finally:
            self.subscriptions = [(s, w) for s, w in self.subscriptions if w is not writer]
            if not writer.is_closing():
                writer.close()
