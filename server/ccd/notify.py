"""Slack and ntfy: what needs Jay reaches his phone, and his Slack replies reach the project leads.

Off until Jay switches it on (Settings, PUT /api/notify, or `python -m ccd.notify_cli on both`; Jay with Developer Unlock). Both channels start off.

    Slack   one bot in a workspace of Jay's own. Socket Mode: ccd opens an OUTBOUND WebSocket to Slack, so nothing
            listens and the loopback-only rule stands. Tokens live in ~/.config/command-center/slack.env (0600):
            SLACK_BOT_TOKEN (xoxb-) and SLACK_APP_TOKEN (xapp-). They are never logged, served or stored elsewhere.
    ntfy    the topic URL that config.json already holds. Only "something needs you": a title and a link, never
            details, because anyone who knows the topic can read it.

What is sent where:

    DM to Jay        every new Needs You item (gate, questions, merge, task, CI, a blocked agent). A reply in its
                     thread is his answer (below).
    #<project>       that project's alerts (PR opened/closed, checks failing, merges, deploys) and each morning a
                     technical summary: PRs, checks, reviews, deploys.
    #cto             host and ccd alerts, and each morning the owner's summary: per project, what shipped, what
                     waits on Jay, and spend against budget.
    ntfy             the same Needs You items as the DM, as a title and a link.

Client projects (`client_projects`, GauzeMate today) carry only IDs and a risk summary: no titles, no reasons, no
question text, no technical summary. Their replies go to the lead as text and never answer or approve anything.

Files a lead sends with a message in Messages (cc-reply --file) go with its words (Jay, 2026-11-17, "Upload, chosen
projects only"): uploaded into the same Slack thread for the projects Jay switches on (`slackFiles`, Settings, off
for all by default), as each file's name and size everywhere else. Never uploaded: SamVision (its licensed WRREB
data never leaves the server), the CTO (it works across projects, SamVision's among them) and client projects
(NO_SLACK_FILES, fixed in code); those get a count of files only, not their names. A text file that redact() would
change stays here too. An upload needs the bot scope files:write; without it the file is listed instead.

Quiet hours (22:00 to 07:00 America/Winnipeg by default, changeable in Settings) hold the DM and ntfy; held items
are sent when quiet hours end. Channel posts still go out: Slack's own default only notifies a phone for direct
messages and mentions.

Jay's replies. Only messages from the one Slack member ID in config.json (`notify.slack.jay_member_id`), in his DM
with the bot or a channel the bot is in, are read; everything else is ignored. A reply in the thread of an item:

    questions   it answers them (one question: the whole reply; several: numbered lines "1. …"), exactly as the
                Answer button does, and the answers go to the task's own session (or, with none running, to the
                project's lead). A choice question's options are listed numbered (lettered when there are several
                questions) with the recommended one marked; a reply of just "2" (or "1. b") picks that option.
    gate        "approve" (or yes / ok / go / lgtm) closes only the gates in SLACK_GATES, each only as its DM showed
                it. A plan (PLAN_GATES): always (its summary, approach, risk and technical review are in the DM). The
                Low-risk gates (LOW_RISK_GATES): with `replyScope` "answers_low_risk" or "all". A merge or a live
                deploy (SHIP_GATES): only with "all", which Jay sets in CommandCenter with Developer Unlock (default
                "answers"). "merge" merges that one PR at the head the DM showed, as the Merge button does. A
                deploy takes two replies: "approve" (or "deploy") asks the agent to PREPARE; its plan comes back as
                a new DM (deploy_go), and only "deploy" there tells it to deploy.
                Top level, not in a thread (CC-083, Jay 2026-12-13): without a ticket key "approve" only asks which ticket;
                "approve KEY" records.
    release     (CC-088, a release list's thread in the DM) only ticket IDs from that list, which pulls them from
                the release (ReleaseMail.pull). Anything else there gets a why and does nothing.
    otherwise   the text goes to the project's lead (Daemon.deliver_to_lead, the in-app chat's store), and the
                lead's reply comes back in the same thread.

A message outside a thread goes to the lead of that channel's project; in #cto or the DM, to the CTO.
"""
import contextvars
import asyncio
import collections
import contextlib
import datetime
import errno
import hashlib
import json
import logging
import os
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

from . import github, registry
from .pipeline import plan_digest, unshown
from .releasemail import ReleaseMail
from .security import redact
from .tasks import KEY_RE

log = logging.getLogger("ccd.notify")
# CC-106: websockets logs 'parser failed' and 'keepalive ping failed' with their tracebacks, and at DEBUG the upgrade
# request line with the one-time ticket in it. This logger takes the socket's records and drops them (the NullHandler
# stops the standard library's last-resort handler printing them to stderr); socket_loop still records the failure.
QUIET_SOCKET_LOG = logging.getLogger("ccd.slack-socket")
QUIET_SOCKET_LOG.addHandler(logging.NullHandler())
QUIET_SOCKET_LOG.propagate = False

SLACK_ENV = Path(os.environ.get("CCD_SLACK_ENV", Path.home() / ".config" / "command-center" / "slack.env"))
SLACK_API = "https://slack.com/api/"
# Release email (CC-078): SMTP settings and Jay's address live only here, read at send time, never copied elsewhere.
MAIL_ENV = Path(os.environ.get("CCD_MAIL_ENV", Path.home() / ".config" / "command-center" / "mail.env"))

# The gates a Slack reply may close, fixed in code; replyScope (Jay's setting, changed only in CommandCenter with
# Developer Unlock) says which of them a reply closes now.
# failure = clear a blocker so the task resumes; ui = accept a UI review. Both are reversible and neither merges,
# deploys, changes a plan, a credential or a permission. They need replyScope "answers_low_risk" or "all".
LOW_RISK_GATES = frozenset({"failure", "ui"})
# plan = approve a plan Jay must approve (a risky one, after the technical review), whatever replyScope says: Jay's
# decision of 2026-11-16, so a risky ticket does not wait for him to open CommandCenter. Only the plan the DM
# showed. It starts implementation; the PR still needs its review and Jay's merge.
PLAN_GATES = frozenset({"plan"})
# merge = merge one reviewed, green PR at the head the DM showed (Daemon.slack_merge, the Merge button's path);
# deploy = approve a live deploy, which only asks for a plan, then confirm that plan with a second reply. Jay's
# decision of 2026-11-16 ("Slack should be able to do everything … only deploy if asked to"). Only with replyScope
# "all": a stolen Slack login alone cannot turn it on.
SHIP_GATES = frozenset({"merge", "deploy"})
SLACK_GATES = LOW_RISK_GATES | PLAN_GATES | SHIP_GATES
# Projects whose blockers Jay clears from Slack whatever replyScope says (Jay, 2026-11-26: "answer or fix any
# blockages from Slack itself without using the CommandCenter app" for CommandCenter and GYST). In a Blocked DM's
# thread: "approve" clears the blocker and resumes, "fix …" is Fix and continue (back to implementation with what to
# fix) and "replan: …" is Re-plan, the same three steps as the ticket's blocked card. None merges or deploys.
UNBLOCK_PROJECTS = frozenset({"commandcenter", "gyst"})
REPLY_SCOPES = ("answers", "answers_low_risk", "all")
_SLACK_PROOF = contextvars.ContextVar("cc_slack_proof", default=False)
_TOP_LEVEL = contextvars.ContextVar("cc_slack_top_level", default=False)
# CC-093: seen_events keeps only the last SEEN_EVENTS_MAX events, so Slack delivering an older message again gets a
# new chat id and could file a second ticket. Only a message that is fresh when it arrives may be a request.
REQUEST_MAX_AGE_S = 3600
REQUEST_MAX_FUTURE_S = 60
# CC-093: channel:ts of every request candidate, pruned by age (not count): 500 newer messages inside the hour push an
# event out of seen_events, and its replay would still look fresh and could become a second ticket.
CANDIDATES_KEY = "notify:candidates"


def _has_quote_block(blocks):
    if isinstance(blocks, dict):
        blocks = [blocks]
    for b in blocks if isinstance(blocks, list) else []:
        if isinstance(b, dict) and (b.get("type") == "rich_text_quote" or _has_quote_block(b.get("elements"))):
            return True
    return False


def quotes_others(ev):
    """CC-093: Jay's message quotes or forwards someone else's words (attachments, files, a quote block, or a line
    starting with > or &gt;), so it is not his own request. It is still delivered to the lead as a message."""
    if ev.get("attachments") or ev.get("files") or _has_quote_block(ev.get("blocks")):
        return True
    return any(line.lstrip().startswith((">", "&gt;")) for line in str(ev.get("text") or "").splitlines())
APPROVE_RE = re.compile(r"^\s*(approve|approved|yes|y|ok|okay|go|go ahead|lgtm|:\+1:|👍|✅)\s*[.!]*\s*$", re.I)
# Only these words merge or deploy: an "ok" or 👍 on a merge DM or a deploy plan does neither (handle_reply).
MERGE_RE = re.compile(r"^\s*(merge|merge it|merge now)\s*[.!]*\s*$", re.I)
DEPLOY_RE = re.compile(r"^\s*(deploy|deploy it|deploy now|go live|ship it)\s*[.!]*\s*$", re.I)
# On a Blocked DM: "fix", "fix and continue", "fix: the test needs a fixture" → Fix and continue (pipeline rework);
# "replan: the approach is wrong" → Re-plan. The words after it, if any, are what Claude is told to fix or why.
FIX_RE = re.compile(r"^\s*(?:fix(?:\s+and\s+continue)?|rework)\b[\s:,.!-]*(.*)$", re.I | re.S)
REPLAN_RE = re.compile(r"^\s*re-?plan\b[\s:,.!-]*(.*)$", re.I | re.S)
POST_LIMIT = 3900   # characters of one Slack post ccd sends; longer text is cut
# CC-083 c5: SamVision and MFE plans are approved only in CommandCenter, where Jay sees the full review; a Slack
# reply never confirms them.
NO_PLAN_REPLY = frozenset({"samvision", "mfe"})
# CC-083: the bare trigger is strict ("approve" or "approve KEY", nothing else) so a casual "ok" or a longer sentence
# never confirms a gate. Without a ticket key it never records anything; it only asks which ticket (match_bare_approve).
BARE_APPROVE_RE = re.compile(
    r"\s*approved?(?:\s+(" + KEY_RE.pattern[1:-1] + r"))?\s*[.!]?\s*", re.I | re.ASCII
)

# Projects whose Messages files are never uploaded to Slack, whatever slackFiles says (client projects too).
NO_SLACK_FILES = frozenset({"samvision", "cto"})
FILES_SCOPE = "files:write"     # the scope Slack needs before the bot may upload a file
SECRET_FILE = "this file looks like it holds a password, token or key"
UPLOAD_MAX = 50 * 1024 * 1024   # bytes of one uploaded file; Messages takes 20 MB by default (chat_file_max_mb)
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

SETTINGS_DEFAULTS = {
    "slack": False,                 # post to Slack and read Jay's replies
    "ntfy": False,                  # push Needs You items to the ntfy topic
    "releaseMail": False,           # one digest email per live app, 24 h before its release window (CC-078)
    "quietStart": "22:00",
    "quietEnd": "07:00",
    "summaryAt": "07:00",           # owner's and technical summaries, daily
    "timezone": "America/Winnipeg",
    # "answers": answers and plans (PLAN_GATES, Jay's 2026-11-16 decision); other approvals open CommandCenter.
    # "answers_low_risk" also clears a blocker or accepts a UI review. "all" also merges and deploys (SHIP_GATES).
    # Changed only in CommandCenter with Developer Unlock; never the default beyond "answers".
    "replyScope": "answers",
    # Projects whose leads' Messages files are uploaded to Slack (Jay, 2026-11-17). Never NO_SLACK_FILES or a client.
    "slackFiles": [],
}
CONFIG_DEFAULTS = {
    "jay_member_id": "",            # Jay's Slack member ID: the only author whose messages are read
    "team_id": "",                  # optional: the workspace; events from any other are ignored
    "cto_channel": "cto",
    "channels": {"commandcenter": "commandcenter", "samvision": "samvision", "gyst": "gyst", "mfe": "mfe"},
    "client_projects": ["gauzemate"],
    "link_base": "http://localhost:7777",   # where CommandCenter opens on Jay's devices (the SSH tunnel today)
}
HELD_MAX = 50
THREADS_MAX = 1000
SEEN_EVENTS_MAX = 500
IDS_REFRESH_S = 60              # at most one re-read of the channel list a minute per unknown channel
ALERT_KINDS = ("pr.opened", "pr.closed", "ci.main_changed", "pr.ci_changed", "task.pipeline")
PIPELINE_ALERTS = {"pipeline.merged": "merged", "pipeline.auto_merged": "auto-merged", "pipeline.deployed": "deployed",
                   "pipeline.done": "done", "pipeline.auto_merge_failed": "auto-merge failed",
                   "pipeline.base_changed": "base changed"}  # CC-110
MERGE_NOTICES = frozenset({"pipeline.merged", "pipeline.auto_merged", "pipeline.auto_merge_failed"})
# Who posts a ticket's steps in its Slack thread: the seat of the actor that recorded the step (pipeline_cli
# --role), with its icon. Anything else (Jay, ccd's own GitHub poll) posts as the app itself.
SEATS = {"agent:coordinator": ("Lead", ":compass:"), "agent:planner": ("Investigator", ":mag:"),
         "agent:tech-reviewer": ("Technical reviewer", ":triangular_ruler:"),
         "agent:implementer": ("Developer", ":hammer_and_wrench:"), "agent:user-reviewer": ("User reviewer", ":test_tube:"),
         "agent:design-reviewer": ("Design reviewer", ":art:"), "agent:reviewer": ("Code reviewer", ":eyes:"),
         "agent:verifier": ("Verifier", ":white_check_mark:")}
LEAD_ICON, CTO_ICON = ":compass:", ":office:"
# The steps a ticket's thread shows: each seat's result, the gates, and what happened to it. Not the many small
# records (criteria edits, evidence, findings one by one, writer checkpoints, stale marks).
TEAM_KINDS = frozenset({
    "pipeline.intake", "pipeline.role", "pipeline.plan", "pipeline.plan_reviewed", "pipeline.plan_accepted",
    "pipeline.replan", "pipeline.started", "pipeline.handoff", "pipeline.user_checked", "pipeline.review",
    "pipeline.rework", "pipeline.blocked", "pipeline.questions", "pipeline.answered", "pipeline.gate_opened",
    "pipeline.gate_confirmed", "pipeline.ready_to_merge", "pipeline.unreviewed_merge", "pipeline.verified",
    "pipeline.released", "pipeline.deploy_requested", "pipeline.deploy_approved", "pipeline.closed_note",
    "pipeline.deploy_prepared", "pipeline.deploy_confirmed",
    *PIPELINE_ALERTS})
CUSTOMIZE = "chat:write.customize"     # the scope Slack needs before a bot may post under another name and icon
TICKETS_MAX = 500
NEED_LABEL = {"plan": "Plan needs approval", "merge": "Ready to merge", "ui": "UI review", "deploy": "Deploy approval",
              "failure": "Blocked", "questions": "Questions", "task": "Your task", "ci": "Main checks failing",
              "blocked": "Agent waiting", "flag": "Needs you",
              "reset": "Lead reset due", "reset_blocked": "Lead reset blocked"}


class ChannelList(dict):
    """Channel name -> id, plus whether reading the list stopped early (a page and cursor seen before)."""
    stopped = False


class SlackError(Exception):
    """A failure of a Slack call, worded only by ccd (method, HTTP code, class name or a fixed code), never by what
    the remote side or a lower library said: CC-106. `uncertain` (CC-088): the request may have reached Slack and been
    carried out (a timeout, a lost or garbled response, a 5xx), so a post must not be sent again on the strength of it."""

    def __init__(self, what="", uncertain=False):
        super().__init__(what)
        self.uncertain = uncertain


# CC-106: Slack's own error code is shown only when it is one of these. A pattern would also admit a connection value
# or a message word that happens to look like a code, so anything else is "unknown error". The first group is the
# codes file_list and the runbook read; the rest are the documented Web API codes this app can meet.
SLACK_CODES = frozenset("""
    missing_scope not_allowed_token_type invalid_auth not_authed account_inactive token_revoked token_expired
    no_permission access_denied restricted_action team_access_not_granted org_login_required
    channel_not_found not_in_channel is_archived cannot_post_to_channel_type thread_locked message_not_found
    user_not_found users_not_found cannot_dm_bot user_disabled
    invalid_arguments invalid_arg_name invalid_array_arg invalid_charset invalid_cursor invalid_form_data
    invalid_limit invalid_post_type invalid_types missing_post_type no_text msg_too_long too_many_attachments
    file_not_found file_deleted invalid_file_id invalid_name_specials
    ratelimited rate_limited fatal_error internal_error service_unavailable request_timeout
    method_deprecated deprecated_endpoint team_added_to_org
""".split())
UNKNOWN_CODE = "unknown error"
# Shapes of the fields ccd uses from an otherwise valid answer. A malformed timestamp, dm id, file id or upload URL is the
# same SlackError as a wrong-shape answer, so it never reports success; a malformed channel entry is skipped (CC-106,
# condition C). An id is ASCII letters, digits, "_" and "-" only: it becomes a thread key, a request body field and a
# stored value, so text that carries more (a URL, a token) must never pass for one.
TS_RE = re.compile(r"[0-9]{1,16}\.[0-9]{1,9}")      # [0-9], not \d: \d also matches digits of other scripts
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Said when a channel is not found AND the list stopped early on a page or cursor it had already seen. A fixed line with
# no channel name: the stop is Slack's list misbehaving, not proof that the bot is missing from the channel (CC-106).
CHANNEL_LIST_STOPPED = "conversations.list: the channel list repeated a page, so reading stopped early"


def clean_id(value):
    """A Slack id (channel, dm or file) ccd may keep: ASCII text of the id shape that the secret filter would also
    leave alone, so a token-shaped value is not an id either (CC-106). Ids reach the request body sent back to Slack and
    the thread keys in the notifier's store, never the status, API, events or log."""
    return type(value) is str and bool(ID_RE.fullmatch(value)) and not redact(value)[1]
RETRY_AFTER_MAX = 30


def slack_code(value):
    """Slack's `error` field as a line that ccd chose: the code when it is in SLACK_CODES, 'failed' when Slack sent
    none, else 'unknown error' (a string of any other shape, or not a string at all)."""
    if value is None:
        return "failed"
    return value if isinstance(value, str) and value in SLACK_CODES else UNKNOWN_CODE


def retry_wait(err):
    """Seconds to wait on a 429: Retry-After when it is a whole number, held to 0..30; 1 when missing or not a number
    (CC-106: a bad header used to raise out of the except block with Slack's text in it). Takes the HTTPError itself,
    so no caller handles the header's text."""
    try:
        raw = str((getattr(err, "headers", None) or {}).get("Retry-After")).strip()
        # ASCII digits only: int() would also read digits of other scripts and "1_0"
        return max(0, min(RETRY_AFTER_MAX, int(raw))) if re.fullmatch(r"-?[0-9]{1,9}", raw) else 1
    except Exception:  # noqa: BLE001 — any odd header is just "1 second"
        return 1


def _small_int(value, low, high):
    return value if type(value) is int and low <= value <= high else None


def http_code(err):
    """An HTTPError's status as an int in range, else 0."""
    try:
        return _small_int(err.code, 100, 599) or 0
    except Exception:  # noqa: BLE001
        return 0


UNEXPECTED = "unexpected error"
_KNOWN = []


def _known_classes():
    """The exception classes this notifier can meet from Slack, websockets, urllib/http, ssl, sockets and json, each
    with the name ccd itself writes for it. Built on first use (websockets is imported late, as elsewhere)."""
    if not _KNOWN:
        import http.client as hc
        import socket
        import ssl
        pairs = [
            (urllib.error.HTTPError, "HTTPError"), (urllib.error.ContentTooShortError, "ContentTooShortError"),
            (urllib.error.URLError, "URLError"),
            (hc.BadStatusLine, "BadStatusLine"), (hc.IncompleteRead, "IncompleteRead"), (hc.InvalidURL, "InvalidURL"),
            (hc.RemoteDisconnected, "RemoteDisconnected"), (hc.LineTooLong, "LineTooLong"),
            (hc.ResponseNotReady, "ResponseNotReady"), (hc.CannotSendRequest, "CannotSendRequest"),
            (hc.HTTPException, "HTTPException"),
            (ssl.SSLCertVerificationError, "SSLCertVerificationError"), (ssl.SSLError, "SSLError"),
            (socket.gaierror, "gaierror"), (socket.herror, "herror"),
            (ConnectionRefusedError, "ConnectionRefusedError"), (ConnectionResetError, "ConnectionResetError"),
            (ConnectionAbortedError, "ConnectionAbortedError"), (BrokenPipeError, "BrokenPipeError"),
            (ConnectionError, "ConnectionError"), (TimeoutError, "TimeoutError"),
            (FileNotFoundError, "FileNotFoundError"), (PermissionError, "PermissionError"), (OSError, "OSError"),
            (json.JSONDecodeError, "JSONDecodeError"), (UnicodeEncodeError, "UnicodeEncodeError"),
            (UnicodeDecodeError, "UnicodeDecodeError"), (ValueError, "ValueError"), (EOFError, "EOFError"),
        ]
        try:
            from websockets import exceptions as w
            pairs += [(w.InvalidURI, "InvalidURI"), (w.InvalidProxy, "InvalidProxy"), (w.InvalidStatus, "InvalidStatus"),
                      (w.SecurityError, "SecurityError"), (w.InvalidHandshake, "InvalidHandshake"),
                      (w.ConnectionClosedOK, "ConnectionClosedOK"), (w.ConnectionClosedError, "ConnectionClosedError"),
                      (w.ConnectionClosed, "ConnectionClosed"), (w.PayloadTooBig, "PayloadTooBig"),
                      (w.ProtocolError, "ProtocolError"), (w.WebSocketException, "WebSocketException")]
        except ImportError:      # pragma: no cover — websockets is pinned in requirements.txt
            pass
        _KNOWN.extend(pairs)
    return _KNOWN


def class_name(e):
    """The fixed name for an exception: the most specific class of _known_classes() it is an instance of, else
    'unexpected error'. Never the exception's own class name (CC-106): a class name is code, but code can be a library
    that builds one from remote text, so the written name comes from this table only."""
    try:
        best = None
        for cls, name in _known_classes():
            if issubclass(type(e), cls) and (best is None or len(cls.__mro__) > len(best[0].__mro__)):
                best = (cls, name)
        return best[1] if best else UNEXPECTED
    except Exception:  # noqa: BLE001
        return UNEXPECTED


def error_line(e):
    """What may be recorded for an exception (CC-106): a SlackError's own line, which only ccd words; for anything
    else a name from a closed table (class_name) and, when there is one, a number from a fixed place: the HTTP status
    of a refused WebSocket upgrade, the close code, or errno. Never str(), repr() or args: a connection error can carry
    Slack's one-time ticket URL, a file path or message words."""
    if issubclass(type(e), SlackError):        # by the real type: an object that only CLAIMS to be one is not trusted
        # The text ccd put in it (args[0], a plain str), never str(e): a subclass could override __str__.
        text = e.args[0] if e.args else ""
        return text if type(text) is str else UNEXPECTED
    try:
        from .daemon import ActionError
    except Exception:  # noqa: BLE001 — daemon is always loaded in the running process; without it no ActionError exists
        ActionError = ()
    if ActionError and issubclass(type(e), ActionError):
        # CC-120: a daemon ActionError's message can carry herdr or OS text ("herdr refused: ..."), and the Slack thread
        # replies that quote this line go out to Slack, so only its HTTP status is written.
        code = _small_int(getattr(e, "status", None), 100, 599)
        return f"refused, HTTP {code}" if code is not None else UNEXPECTED
    name = class_name(e)
    if name == UNEXPECTED:
        return name
    number = None
    try:
        if issubclass(type(e), OSError):
            number = _small_int(e.errno, 1, 4095)
        else:
            try:
                from websockets.exceptions import ConnectionClosed, InvalidStatus
            except ImportError:      # pragma: no cover — websockets is pinned in requirements.txt
                ConnectionClosed = InvalidStatus = ()
            if issubclass(type(e), InvalidStatus):
                number = _small_int(e.response.status_code, 100, 599)
            elif issubclass(type(e), ConnectionClosed):
                number = _small_int(e.rcvd.code, 1000, 4999)
    except Exception:  # noqa: BLE001 — an attribute that is missing or raises is simply left out
        number = None
    return f"{name} {number}" if number is not None else name


# ---------- settings ----------

def clean_settings(raw, base=None):
    """Validated settings: base (defaults) overlaid with the known keys of raw. Raises ValueError on a bad value."""
    out = dict(base or SETTINGS_DEFAULTS)
    if not isinstance(raw, dict):
        raise ValueError("settings must be an object")
    for k, v in raw.items():
        if k not in SETTINGS_DEFAULTS:
            raise ValueError(f"unknown setting {k}")
        if k in ("slack", "ntfy", "releaseMail"):
            if not isinstance(v, bool):
                raise ValueError(f"{k} must be true or false")
        elif k in ("quietStart", "quietEnd", "summaryAt"):
            if not isinstance(v, str) or not TIME_RE.match(v):
                raise ValueError(f"{k} must be HH:MM (24-hour)")
        elif k == "timezone":
            try:
                ZoneInfo(str(v))
            except Exception:  # noqa: BLE001
                raise ValueError("unknown time zone") from None
        elif k == "replyScope" and v not in REPLY_SCOPES:
            raise ValueError(f"replyScope must be one of {', '.join(REPLY_SCOPES)}")
        elif k == "slackFiles":
            if not isinstance(v, list) or len(v) > 20 or not all(isinstance(x, str) and x for x in v):
                raise ValueError("slackFiles must be a list of project keys")
            never = sorted(set(v) & NO_SLACK_FILES)
            if never:
                raise ValueError(f"files from {', '.join(registry.name_of(x) if x != 'cto' else 'the CTO' for x in never)}"
                                 " are never uploaded to Slack")
            v = sorted(set(v))
        out[k] = v
    return out


def _minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def in_quiet(settings, now=None):
    """True inside quiet hours. A window that crosses midnight (22:00 to 07:00) is handled; equal ends mean none."""
    tz = ZoneInfo(settings["timezone"])
    t = datetime.datetime.fromtimestamp(now if now is not None else time.time(), tz)
    m = t.hour * 60 + t.minute
    a, b = _minutes(settings["quietStart"]), _minutes(settings["quietEnd"])
    if a == b:
        return False
    return a <= m < b if a < b else (m >= a or m < b)


def local_time(settings, ts):
    """A unix time as Jay reads it: his timezone, to the minute."""
    return datetime.datetime.fromtimestamp(ts, ZoneInfo(settings["timezone"])).strftime("%a %Y-%m-%d %H:%M %Z")


def local_day(settings, now):
    return datetime.datetime.fromtimestamp(now, ZoneInfo(settings["timezone"])).strftime("%Y-%m-%d")


def due(settings, hhmm, last_day, now):
    """Whether a daily job at hhmm (local) is due now and has not run today."""
    t = datetime.datetime.fromtimestamp(now, ZoneInfo(settings["timezone"]))
    return t.hour * 60 + t.minute >= _minutes(hhmm) and last_day != t.strftime("%Y-%m-%d")


def read_env(path):
    """KEY=VALUE lines from slack.env or mail.env. Refused unless the file is the owner's only (0600 or stricter)."""
    p = Path(path)
    # CC-091: the file is opened once and every check runs on that open descriptor. Checking the path and then
    # reading it let a file swapped in between be read. O_NOFOLLOW refuses a symlink; O_NONBLOCK keeps a FIFO from
    # blocking the event loop on open.
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return {}
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise SlackError(f"{p.name} must be a plain file, not a link") from None
        raise SlackError(f"{p.name} could not be read as text") from None
    try:
        st = os.fstat(fd)
        # A FIFO would block and a directory fails to read; only a regular file is read (CC-078).
        if not stat.S_ISREG(st.st_mode):
            raise SlackError(f"{p.name} must be a regular file")
        if st.st_uid != os.getuid():
            raise SlackError(f"{p.name} must belong to the user ccd runs as")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise SlackError(f"{p.name} must be readable by its owner only (chmod 600)")
        try:
            with os.fdopen(fd, "r") as f:
                fd = None
                text = f.read()
        except (OSError, UnicodeDecodeError):
            raise SlackError(f"{p.name} could not be read as text") from None
    finally:
        if fd is not None:
            os.close(fd)
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


# ---------- clients ----------

class SlackWeb:
    """The few Web API calls ccd makes, over urllib. `call` is synchronous; the notifier runs it in a thread.

    Slack reads a JSON body only on its write methods. A read method such as conversations.list ignores it and runs
    with its defaults (public channels only), so reads send their arguments as a form (`form=True`)."""

    def __init__(self, bot_token, app_token=None, opener=None):
        self.bot = bot_token
        self.app = app_token
        self.open = opener or urllib.request.urlopen
        self.scopes = None      # the bot token's scopes, from the last response's x-oauth-scopes header

    def call(self, method, body=None, token=None, retries=2, form=False):
        try:
            if form:
                data = urllib.parse.urlencode({k: str(v).lower() if isinstance(v, bool) else v
                                               for k, v in (body or {}).items()}).encode()
                kind = "application/x-www-form-urlencoded"
            else:
                data, kind = json.dumps(body or {}).encode(), "application/json; charset=utf-8"
            req = urllib.request.Request(SLACK_API + method, data=data, method="POST", headers={
                "Authorization": f"Bearer {token or self.bot}", "Content-Type": kind})
        except Exception as e:  # noqa: BLE001 — an unencodable value carries the text itself (CC-106)
            raise SlackError(f"{method}: {class_name(e)}") from None
        for attempt in range(retries + 1):
            try:
                with self.open(req, timeout=15) as r:
                    # An empty 200 is an unreadable answer, not "{}": the request was sent and done (CC-088).
                    out = json.loads(r.read())
                    granted = (getattr(r, "headers", None) or {}).get("x-oauth-scopes")
                    if granted is not None and (token or self.bot) == self.bot:
                        self.scopes = {x.strip() for x in granted.split(",") if x.strip()}
            except urllib.error.HTTPError as e:
                if http_code(e) == 429 and attempt < retries:
                    time.sleep(retry_wait(e))
                    continue
                raise SlackError(f"{method}: HTTP {http_code(e)}", uncertain=http_code(e) >= 500) from None
            except Exception as e:  # noqa: BLE001 — http.client's and the JSON reader's errors carry remote text
                # The request may have been sent and done, with only the answer lost or unreadable (CC-088).
                raise SlackError(f"{method}: {class_name(e)}", uncertain=True) from None
            if not isinstance(out, dict):
                raise SlackError(f"{method}: unreadable answer", uncertain=True)
            if out.get("ok") is not True:          # exactly true: "true", 1, [] or a missing ok are failures
                # Only an explicit ok:false is Slack refusing. Any other shape of a 200 (missing ok, "true", 1) is a
                # reply we cannot trust, so the request may have been done: uncertain, never retried (CC-088).
                raise SlackError(f"{method}: {slack_code(out.get('error'))}", uncertain=out.get("ok") is not False)
            return out
        raise SlackError(f"{method}: rate limited")

    def post(self, channel, text, thread_ts=None, as_=None, broadcast=False):
        """as_: (name, icon emoji) to post under, which needs CUSTOMIZE. broadcast: a thread reply also shown in
        the channel."""
        body = {"channel": channel, "text": text, "unfurl_links": False, "unfurl_media": False}
        if thread_ts:
            body["thread_ts"] = thread_ts
            if broadcast:
                body["reply_broadcast"] = True
        if as_:
            body["username"], body["icon_emoji"] = as_
        r = self.call("chat.postMessage", body)
        ts = r.get("ts")
        if not (type(ts) is str and TS_RE.fullmatch(ts)):
            # Slack said ok, so the message is posted; only its id is unusable. Not a definite failure: a retry
            # would post a second copy (CC-088).
            raise SlackError("chat.postMessage: unexpected answer", uncertain=True)
        return r

    def upload(self, channel, thread_ts, name, data):
        """Upload one file into a thread (needs files:write): Slack's external upload, the only one it still
        offers. Ask for an upload URL, send the bytes there (no token: the URL is signed), then share the file."""
        r = self.call("files.getUploadURLExternal", {"filename": name, "length": len(data)}, form=True)
        url, fid = r.get("upload_url"), r.get("file_id")
        if not clean_id(fid):
            raise SlackError("files.getUploadURLExternal: unexpected answer")
        try:
            parts = urllib.parse.urlsplit(url)
            valid = (isinstance(url, str) and parts.scheme == "https"
                     and (parts.hostname or "").endswith(".slack.com"))
        except Exception:  # noqa: BLE001 — urlsplit's error quotes the URL (CC-106)
            valid = False
        if not valid:
            raise SlackError("files.getUploadURLExternal: no Slack upload URL")
        try:
            req = urllib.request.Request(url, data=data, method="POST",
                                         headers={"Content-Type": "application/octet-stream"})
            with self.open(req, timeout=120) as resp:
                resp.read()
        except urllib.error.HTTPError as e:
            raise SlackError(f"file upload: HTTP {http_code(e)}") from None
        except Exception as e:  # noqa: BLE001 — http.client errors and a bad URL quote the signed path (CC-106)
            raise SlackError(f"file upload: {class_name(e)}") from None
        body = {"files": json.dumps([{"id": fid, "title": name}]), "channel_id": channel}
        if thread_ts:
            body["thread_ts"] = thread_ts
        return self.call("files.completeUploadExternal", body, form=True)

    def channels(self):
        """Channel name -> id. An entry that is not an object, or whose name or id is not usable text, is skipped: one
        channel ccd does not need must never cost the list (main raised a bare TypeError or KeyError on such an entry
        and lost it). There is no page limit (a workspace may have many channels); the only stop is a page seen
        before under the same cursor, so a list that repeats itself does not loop. It returns what was read with `stopped` set, so a channel not
        found is reported as that and never as "the bot is not in it"."""
        out, cursor, seen = ChannelList(), None, set()
        while True:
            body = {"types": "private_channel,public_channel", "exclude_archived": True, "limit": 200}
            if cursor:
                body["cursor"] = cursor
            r = self.call("conversations.list", body, form=True)     # as JSON, Slack lists public channels only
            # Missing or null is "none", as on main. `or` here would also turn false, 0, "" and {} (as channels) and []
            # (as response_metadata) into "none" and pass them as valid: those are the wrong shape (CC-106).
            listed = [] if r.get("channels") is None else r.get("channels")
            meta = {} if r.get("response_metadata") is None else r.get("response_metadata")
            if not isinstance(listed, list) or not isinstance(meta, dict):
                raise SlackError("conversations.list: unexpected answer")
            cursor = meta.get("next_cursor")
            if not (cursor is None or isinstance(cursor, str)):
                raise SlackError("conversations.list: unexpected answer")
            page = []
            for c in listed:
                name, cid = (c.get("name"), c.get("id")) if isinstance(c, dict) else (None, None)
                # The name only keys the private _ids dict and is looked up by the configured name, so a name of any
                # form is kept as on main; it is never written anywhere (CC-106).
                if type(name) is str and clean_id(cid):
                    page.append((name, cid))
                    out[name] = cid
            if not cursor:
                return out
            # Stop only when this very page AND its cursor were read before: that is a loop. Distinct cursors whose
            # pages merely overlap go on (the next page may hold a channel main would find), and a list of ever-new
            # pages has no end by design (answer 272 removed the page limit) (CC-106).
            sig = (tuple(page), cursor)
            if sig in seen:
                out.stopped = True
                return out
            seen.add(sig)

    def dm(self, user):
        r = self.call("conversations.open", {"users": user})
        try:
            cid = r["channel"]["id"]
            if not clean_id(cid):
                raise ValueError
            return cid
        except Exception:  # noqa: BLE001
            raise SlackError("conversations.open: unexpected answer") from None

    def socket_url(self):
        url = self.call("apps.connections.open", token=self.app).get("url")
        if type(url) is not str or not url:
            raise SlackError("apps.connections.open: unexpected answer")
        return url


def ntfy_send(url, title, link=None, priority="default", opener=None):
    """One push. The body is the title again: ntfy shows it, and nothing more is ever sent."""
    headers = {"Title": title[:120].encode("ascii", "replace").decode(), "Priority": priority, "Tags": "bell"}
    if link:
        headers["Click"] = link
    req = urllib.request.Request(url, data=title[:200].encode(), method="POST", headers=headers)
    with (opener or urllib.request.urlopen)(req, timeout=15) as r:
        r.read()


# ---------- formatting ----------

def plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def cut(text, n):
    return text if len(text) <= n else text[:n - 1] + "…"


def size_text(n):
    """A file size as people read it: 820 bytes, 14 KB, 3.2 MB."""
    n = n if isinstance(n, int) and n >= 0 else 0
    if n < 1024:
        return f"{n} bytes"
    if n < 1024 * 1024:
        return f"{round(n / 1024)} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def esc(text):
    """Untrusted text (agent-set reasons, question text, lead replies, PR titles) as plain Slack text: no
    <!channel>, no mentions, no links that look like ccd's own."""
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def one_line(text):
    # CC-119: the verifier found that Slack escaping leaves control characters in merge notices.
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()


def merge_notice_text(kind, text):
    line = one_line(text)
    if kind == "pipeline.auto_merge_failed":
        # Keep the merge head without publishing gh stderr, which can name client paths.
        summary = re.match(r"auto-merge failed at [0-9a-f]{7}(?=:|$)", line)
        line = summary[0] if summary else "auto-merge failed"
    return esc(line)


def _digest(text):
    return hashlib.sha256(str(text or "").encode()).hexdigest()[:16]


def item_key(n):
    """One DM per item. A new batch of questions (other open ids) or a gate with another reason is a new item."""
    extra = ""
    if n.get("kind") == "questions":
        extra = ",".join(str(i) for i in n.get("qids") or [])
    elif n.get("kind") == "gate":
        extra = _digest(n.get("text"))
    return f"{n.get('project')}:{n.get('kind')}:{n.get('ref')}:{n.get('gate') or ''}:{extra}"


LETTERS = "abcdefgh"


def option_lines(q, letters=False):
    """A choice question's options for the DM: numbered (one question) or lettered (several), the recommended one
    marked with why."""
    if q.get("kind") != "choice" or not q.get("options"):
        return []
    out = []
    for j, o in enumerate(q["options"]):
        mark = LETTERS[j] if letters else str(j + 1)
        rec = q.get("recommended") == j
        line = f"      *{mark}*  {esc(str(o)[:200])}"
        if rec:
            line += "  ⭐ _recommended_" + (f": {esc(str(q.get('why') or '')[:300])}" if q.get("why") else "")
        out.append(line)
    return out


def pick_option(q, text):
    """A reply of just an option's number or letter ("2", "b", "2.") answers with that option's text, and several
    ("1, 3", "a and c") with those options' texts. Anything else is Jay's own answer, as written."""
    opts = q.get("options") or []
    if any(str(o).strip().lower() == (text or "").strip().lower() for o in opts):
        return text            # the option's own text ("2" when the options are 2 / 4 / 8)
    if q.get("kind") != "choice" or not opts:
        return text
    marks = _marks(text)
    if not marks or any(not 0 <= j < len(opts) for j in marks):
        return text
    picked = []
    for j in marks:
        if opts[j] not in picked:
            picked.append(opts[j])
    return "; ".join(picked)


def _marks(text):
    """The option indexes a reply made only of option numbers or letters names ("2", "b.", "1, 3", "a and c"), or
    None for anything else. A number past 8 or a letter past h still counts, so a wrong pick can be refused."""
    if not re.fullmatch(r"\s*(\d{1,2}|[a-zA-Z])[.)]?(?:\s*(?:,|&|\band\b|\s)\s*(\d{1,2}|[a-zA-Z])[.)]?)*\s*",
                        text or ""):
        return None
    out = []
    for t in re.findall(r"(?<![A-Za-z0-9])(\d{1,2}|[a-zA-Z])(?![A-Za-z0-9])", re.sub(r"\band\b", " ", text)):
        t = t.lower()
        out.append(int(t) - 1 if t.isdigit() else ord(t) - ord("a"))
    return out


def bad_pick(q, text):
    """A reply that only picks options of a choice question and names one it does not have ("4" of three, "1, 9").
    Not when an option's own text is a number: then "5" may be Jay's own value ("2 / 4 / 8 replicas")."""
    opts = q.get("options") or []
    if q.get("kind") != "choice" or not opts or any(re.fullmatch(r"\s*\d+\s*", str(o)) for o in opts):
        return False
    if any(str(o).strip().lower() == (text or "").strip().lower() for o in opts):
        return False
    marks = _marks(text)
    return bool(marks) and any(not 0 <= j < len(opts) for j in marks)


# Jay types "Answer: recommended", "recomended", "1" (Slack, 2026-11-30). The "answer:" word is dropped before a
# reply is read as a pick, and "recommended" (any spelling Jay used) takes the question's recommended option.
ANSWER_WORD_RE = re.compile(r"^\s*(?:answer|pick|choose|option)\b\s*[:=\-]?\s*(?=\S)", re.I)
RECOMMENDED_RE = re.compile(r"^\s*(?:the\s+|go\s+with\s+(?:the\s+)?)?(?:rec|rec+om+e?n+d+e?d?)"
                            r"(?:\s+(?:one|option|choice))?\s*[.!]*\s*$|^\s*(?:⭐|:star:)\s*$", re.I)
# "305 1", "Q305: recommended", "#305 · 2": a question named by its number (the numbers HQ and the lead show), then the
# pick. "CC-104 1" names the ticket instead. One per line for several.
NAMED_QID_RE = re.compile(r"^\s*(?:q|question|#)?\s*(\d{1,7})\s*(?:[:.)·=\-]\s*|\s+)(.+?)\s*$", re.I)
NAMED_KEY_RE = re.compile(r"^\s*([A-Z][A-Z0-9-]{0,20}-\d{1,6})\s*(?:[:.)·=\-]\s*|\s+)(.+?)\s*$", re.I)
SHOW_RE = re.compile(r"^\s*(?:(?:please\s+)?(?:show|see|list|repost|what\s+are)\s+(?:me\s+)?(?:the\s+|all\s+|my\s+|open\s+)*"
                     r"questions?(?:\s+(?:here|again|of\s+this\s+(?:task|ticket)|for\s+this\s+(?:task|ticket)))?"
                     r"|(?:open\s+)?questions)\s*[?.!]*\s*$", re.I)
LIST_MAX = 8      # questions one Slack list shows; the rest are in CommandCenter


def answer_text(text):
    """The reply without a leading "Answer:" word."""
    return ANSWER_WORD_RE.sub("", text or "", count=1).strip()


def is_recommended(text):
    return bool(RECOMMENDED_RE.match(answer_text(text)))


def looks_like_pick(text):
    """A reply that can only be a pick: option numbers or letters, "recommended", yes or no. Never a sentence."""
    t = answer_text(text)
    return bool(t) and (_marks(t) is not None or is_recommended(t) or t.strip(" .!").lower() in ("yes", "no"))


def named_answers(text):
    """[(question number or ticket key, pick)] when every line of the reply names a question or ticket and picks
    for it; None otherwise. A line that is only picks ("1 3") is not a name: it is two picks."""
    out = []
    for line in [x for x in (text or "").splitlines() if x.strip()]:
        line = answer_text(line)
        if _marks(line) is not None:
            return None
        m = NAMED_KEY_RE.match(line)
        if m and is_ticket(m.group(1).upper()):
            ref = m.group(1).upper()
        else:
            m = NAMED_QID_RE.match(line)
            if not m:
                return None
            ref = int(m.group(1))
        pick = m.group(2)
        if not looks_like_pick(pick):
            return None
        out.append((ref, pick))
    return out or None


def resolve_answer(q, a, which="This question", letters=False):
    """(the answer to record, None), or (None, what to tell Jay) for a pick the question does not have."""
    a = (a or "").strip()
    t = answer_text(a)
    if is_recommended(t):
        rec = q.get("recommended")
        if q.get("kind") != "choice" or not isinstance(rec, int) or not 0 <= rec < len(q.get("options") or []):
            return None, f"{which} has no recommended option, so nothing was recorded. Reply with your pick."
        return str(q["options"][rec]).strip(), None
    if looks_like_pick(t):
        a = t
    if bad_pick(q, a):
        n = len(q["options"])
        return None, (f"{which} has options " + (f"a–{LETTERS[n - 1]}" if letters else f"1–{n}")
                      + ". Reply with those, or start with Other: for your own answer.")
    a = pick_option(q, a)
    if q.get("kind") == "yesno" and a.strip().lower() not in ("yes", "no") and not a.lower().startswith("other:"):
        return None, f"“{esc(q['text'][:120])}” is yes or no (or Other: …)."
    return a.strip(), None


def parse_answers(qs, text):
    """Jay's reply text against the questions a message showed, in that order: (answers, None) or (None, {did, say}).
    One function for Slack and for Messages (CC-092) so both accept exactly the same words."""
    if len(qs) == 1:
        parts = [text]
    elif is_recommended(text):
        parts = [text] * len(qs)       # "recommended" on a message of several: each one's recommended option
    else:
        found = dict(re.findall(r"(?m)^\s*(\d{1,2})[.):]\s*(.+?)\s*$", text))
        parts = [found.get(str(i)) for i in range(1, len(qs) + 1)]
        if not all(parts):
            return None, {"did": "answer_incomplete",
                          "say": f"There are {len(qs)} questions. Reply with numbered lines (1. …, 2. …), one per question."}
    answers = []
    for i, (q, a) in enumerate(zip(qs, parts), 1):
        got, why = resolve_answer(q, a, f"Question {i}" if len(qs) > 1 else "This question", letters=len(qs) > 1)
        if why:
            return None, {"did": "answer_invalid", "say": why}
        answers.append({"id": q["id"], "answer": got})
    return answers, None


def answered_say(r):
    """The line Jay gets after task_answers recorded his answers; the same words in Slack and in Messages."""
    if r.get("complete") is False:
        return "Answered. Another question on this task is still open in CommandCenter."
    to = r.get("deliveredTo")
    if r.get("delivered"):
        return "Answered." + (" Sent to the project's lead (no task session is running)." if to == "lead"
                              else " Sent to the task's session.")
    if to == "lead":
        return "Answered. Saved for the project's lead in Messages; it reads it when it runs."
    # CC-120: the reason is not written (see ask_back); a fixed line.
    return "Answered. Not delivered yet: no session was reached."


def _cut(text, n):
    """Agent text on ONE line of the DM: line breaks collapsed, so it cannot pass a line of its own off as ccd's
    (a "Technical review" or "Reply approve" line); cut at n characters, marked with "…"."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def _items(values, n):
    return _cut("; ".join(str(v) for v in values or []), n)


def plan_lines(plan, review):
    """A plan waiting for Jay, short enough for one DM: what it does, how, what it touches, its risk, and what the
    technical reviewer said."""
    out = [f"*Plan:* {esc(_cut(plan.get('summary'), 500))}"]
    if plan.get("approach"):
        out.append(f"*Approach:* {esc(_cut(plan['approach'], 700))}")
    if plan.get("requirements"):
        out.append(f"*Requirements ({len(plan['requirements'])}):* " + esc(_items(plan["requirements"], 400)))
    if plan.get("affected"):
        out.append("*Touches:* " + esc(_cut(", ".join(str(a) for a in plan["affected"]), 300)))
    if plan.get("risk"):
        out.append(f"*Risk:* {esc(_cut(plan['risk'], 300))}")
    if plan.get("tests"):
        out.append(f"*Tests ({len(plan['tests'])}):* " + esc(_items(plan["tests"], 400)))
    if review:
        out.append(f"*Technical review:* {esc(_cut(review.get('verdict'), 20))}: {esc(_cut(review.get('note'), 300))}")
        if review.get("blast"):
            out.append(f"*Blast radius:* {esc(_cut(review['blast'], 300))}")
    else:
        out.append("*Technical review:* none on this route")
    more = [f"{len(plan[k])} {k if len(plan[k]) != 1 else k[:-1]}" for k in ("questions", "findings") if plan.get(k)]
    if more:
        out.append(f"*Also in the plan:* {' and '.join(more)}, in CommandCenter")
    if any(line.endswith("…") for line in out):
        out.append("_Some of it is cut short here; the full plan is in CommandCenter._")
    return out


def plan_unshown(value):
    """Whether any text anywhere in a plan (every field, shown in the DM or not) has a character Slack would not
    show (pipeline.unshown). An approval covers the whole plan, so such a plan is approved in CommandCenter only."""
    if isinstance(value, str):
        return unshown(value) is not None
    if isinstance(value, dict):
        return any(plan_unshown(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(plan_unshown(v) for v in value)
    return False


def need_label(n):
    return NEED_LABEL.get(n.get("gate") or n.get("kind"), "Needs you")


def approval_reply_parts(text):
    part = []
    length = 0
    for line in text.splitlines():
        if part and length + len(line) + 1 > 2800:
            yield "\n".join(part)
            part, length = [], 0
        part.append(line)
        length += len(line) + 1
    if part:
        yield "\n".join(part)


def is_ticket(ref):
    return bool(re.match(r"^[A-Z][A-Z0-9-]{0,20}-\d{1,6}$", str(ref or "")))


class Notifier:
    """Owned by the daemon. `loops()` are added to the daemon's loops; every send is best effort and a failure is
    an event, never an exception that reaches the daemon."""

    TICK = 20

    def __init__(self, daemon, cfg, *, slack=None, ntfy=None, clock=time.time, env_path=None,
                 mail_env_path=None):
        self.d = daemon
        self.store = daemon.store
        ncfg = (cfg.get("notify") or {}) if isinstance(cfg, dict) else {}
        self.conf = dict(CONFIG_DEFAULTS, **{k: v for k, v in (ncfg.get("slack") or {}).items() if k in CONFIG_DEFAULTS})
        self.conf["channels"] = dict(CONFIG_DEFAULTS["channels"], **((ncfg.get("slack") or {}).get("channels") or {}))
        self.ntfy_url = (cfg.get("ntfy_url") or "") if isinstance(cfg, dict) else ""
        self.clock = clock
        self.env_path = env_path or SLACK_ENV
        self.mail_env_path = mail_env_path or MAIL_ENV
        self._slack = slack            # a SlackWeb, or a fake in tests; built from slack.env when None
        self._ntfy = ntfy or ntfy_send
        self._ids = {}                 # channel name -> id
        self._ids_at = {}              # unknown channel id -> when a message from it last re-read the list
        self._dm = None
        self._socket_open = False
        self.status = {"slack": "off", "ntfy": "off", "lastError": None, "lastSentAt": None}
        saved, _ = self.store.get("notify:settings", {})
        try:
            self.settings = clean_settings(saved or {})
        except ValueError:
            self.settings = dict(SETTINGS_DEFAULTS)
        seen, _ = self.store.get("notify:seen", None)
        self.seen = set(seen) if seen is not None else None   # None until the first tick sets a baseline
        self.held = list(self.store.get("notify:held", [])[0] or [])
        self.lead_posts = dict(self.store.get("notify:lead_posts", {})[0] or {})
        # CC-083: a lead relay marked in flight when ccd stopped may have reached Slack without its acknowledgement, so
        # a restart treats it as delivered now: bare approvals older than this moment are refused.
        self.lead_pending = {}         # key -> relays in flight (in memory); the persisted list survives a restart
        left = self.store.get("notify:lead_pending", [])[0] or []
        if left:
            for key in left:
                self.lead_posts[key] = max(self.lead_posts.get(key, 0), self.clock())
            self.store.put("notify:lead_posts", self.lead_posts)
            self.store.put("notify:lead_pending", [])
        self.threads = dict(self.store.get("notify:threads", {})[0] or {})
        self.tickets = dict(self.store.get("notify:tickets", {})[0] or {})    # ticket key -> its thread in Slack
        self.daily = dict(self.store.get("notify:daily", {})[0] or {})
        self.last_dm = self.store.get("notify:last_dm", None)[0]     # "cid:ts" of ccd's latest top-level DM post
        self._queue = None
        seen_ev, _ = self.store.get("notify:events", [])
        self.seen_events = collections.deque(seen_ev or [], maxlen=SEEN_EVENTS_MAX)
        self.was_quiet = None
        self.mail = ReleaseMail(self)
        self.mail.sweep()

    # ----- settings and status -----

    def status_now(self):
        socket = "off" if not self.settings["slack"] else "connected" if self._socket_open else "reconnecting"
        return dict(self.status, socket=socket)

    def public(self):
        """GET /api/notify. Never a token, never the ntfy URL; whether each is configured, yes."""
        try:
            env = read_env(self.env_path)
            env_error = None
        except SlackError as e:
            env, env_error = {}, str(e)
        return {"settings": dict(self.settings), "status": self.status_now(),
                "configured": {"slackTokens": bool(env.get("SLACK_BOT_TOKEN") and env.get("SLACK_APP_TOKEN")),
                               "slackTokensError": env_error, "jayMemberId": bool(self.conf["jay_member_id"]),
                               "ntfy": bool(self.ntfy_url)},
                "channels": {"cto": self.conf["cto_channel"], **self.conf["channels"]},
                "clientProjects": list(self.conf["client_projects"]), "slackGates": sorted(LOW_RISK_GATES),
                "slackFiles": {"choices": self.file_choices(), "never": sorted(NO_SLACK_FILES),
                               "scope": self.files_scope()},
                "slackPlans": bool(PLAN_GATES),
                "quietNow": in_quiet(self.settings, self.clock()), "held": len(self.held),
                # Whether mail.env is usable and the newest digest's state; never the address or the password.
                "mail": self.mail.status()}

    def update_settings(self, body):
        settings = clean_settings(body, self.settings)
        if isinstance(body, dict) and "slackFiles" in body:
            other = [k for k in settings["slackFiles"] if k not in self.file_choices()]
            if other:
                raise ValueError(f"files from {', '.join(other)} cannot be uploaded to Slack: only "
                                 f"{', '.join(self.file_choices()) or 'no project'}")
        self.settings = settings
        self.store.put("notify:settings", self.settings)
        dirty = getattr(self.d, "_dirty", None)
        if dirty is not None:
            dirty.set()             # a release-email alert appears or clears with the switch
        self.d._event("notify", "notify.settings", "notification settings changed",
                      data={"kind": "notify.settings"})
        return self.public()

    # ----- plumbing -----

    def client(self, project):
        return project in self.conf["client_projects"]

    def file_choices(self):
        """The projects whose Messages files Jay may have uploaded to Slack: those with a channel, never
        NO_SLACK_FILES or a client project."""
        return [k for k in self.conf["channels"] if k not in NO_SLACK_FILES and not self.client(k)]

    def files_upload(self, conv):
        """Whether a lead's files in this conversation are uploaded to Slack now. Checked again on every send."""
        return conv in self.settings["slackFiles"] and conv in self.file_choices()

    def files_scope(self):
        """Whether the bot token has files:write: True or False from Slack's last answer, None before one."""
        scopes = getattr(self._slack, "scopes", None)
        return None if scopes is None else FILES_SCOPE in scopes

    def name(self, project):
        return registry.name_of(project) if registry.project(project) else (project or "CommandCenter")

    def link(self, n=None):
        base = (self.conf["link_base"] or "").rstrip("/")
        if not base:
            return None
        if n and is_ticket(n.get("ref")):
            return f"{base}/#/tasks/{n['ref']}"
        return f"{base}/#/needs"

    def slack(self):
        if self._slack is None:
            env = read_env(self.env_path)
            if not env.get("SLACK_BOT_TOKEN"):
                raise SlackError("no Slack tokens yet (slack.env)")
            self._slack = SlackWeb(env["SLACK_BOT_TOKEN"], env.get("SLACK_APP_TOKEN"))
        return self._slack

    async def _call(self, fn, *a):
        return await asyncio.to_thread(fn, *a)

    async def channel_id(self, name):
        if name not in self._ids:
            self._ids = await self._call(self.slack().channels)
        cid = self._ids.get(name)
        if not cid and getattr(self._ids, "stopped", False):
            raise SlackError(CHANNEL_LIST_STOPPED)
        if not cid:
            raise SlackError(f"the bot is not in #{name} (type /invite @CommandCenter there)")
        return cid

    async def dm_id(self):
        if not self.conf["jay_member_id"]:
            raise SlackError("Jay's Slack member ID is not in config.json yet")
        if self._dm is None:
            self._dm = await self._call(self.slack().dm, self.conf["jay_member_id"])
        return self._dm

    def _fail(self, what, e):
        """Record one failure. `e` is the exception itself, never its text (CC-106): error_line() says only its class
        and a fixed number. A string is for ccd's own fixed lines (release mail) and is still redacted."""
        try:
            # By the real type, never __class__: only a str is a line ccd chose; error_line() describes anything else
            # by its class (an exception) or as the fixed "unexpected error" (any other object, whose str() could be
            # any text).
            line = e if type(e) is str else error_line(e)
            msg = redact(line)[0][:200]
        except Exception:  # noqa: BLE001
            msg = "error"
        self.status["lastError"] = f"{what}: {msg}"
        log.warning(json.dumps({"msg": "notify failed", "what": what, "error": msg}))
        try:
            self.d._event("notify", "notify.failed", f"{what} failed", severity="warn",
                          data={"kind": what, "error": msg})
        except Exception as ex:  # noqa: BLE001 — a failed write (disk full) must not end a loop or chain the text
            log.warning(json.dumps({"msg": "notify failed: event not stored", "error": class_name(ex)}))

    def _as(self, who):
        """How a post shows who wrote it, `who` being (name, icon emoji): under that name and icon once Slack has
        granted CUSTOMIZE, else as the app with the name in bold at the start. Returns (SlackWeb.post's as_, prefix)."""
        if not who:
            return None, ""
        if CUSTOMIZE in (getattr(self.slack(), "scopes", None) or ()):
            return who, ""
        return None, f"{who[1]} *{esc(who[0])}*: "

    async def post(self, where, text, thread_ts=None, item=None, who=None, broadcast=False):
        """Post to a channel name, or 'dm'. Records the thread so a reply can find its item. Returns ts or None."""
        try:
            return await self.post_or_raise(where, text, thread_ts, item, who, broadcast)
        except SlackError as e:
            self._fail(f"slack {where}", e)
            return None

    async def post_or_raise(self, where, text, thread_ts=None, item=None, who=None, broadcast=False):
        """post(), raising the SlackError (with its `uncertain`) for a caller that must not post twice (CC-088)."""
        if not self.settings["slack"]:
            return None
        cid = await (self.dm_id() if where == "dm" else self.channel_id(where))
        as_, prefix = self._as(who)
        started = self.clock()
        r = await self._call(self.slack().post, cid, redact(prefix + text)[0][:POST_LIMIT], thread_ts, as_, broadcast)
        self.status.update(slack="ok", lastSentAt=self.clock())
        ts = r.get("ts")
        if where == "dm" and thread_ts is None and ts:
            # A bare pick typed in the DM answers this post only if it is a questions DM (dm_pick).
            self.last_dm = f"{cid}:{ts}"
            self.store.put("notify:last_dm", self.last_dm)
        if item is not None and ts:
            self.threads[f"{cid}:{ts}"] = dict(item, at=self.clock(), started=started)
            # CC-114: test replies must stay isolated even after a busy week and a restart.
            if len(self.threads) > THREADS_MAX:
                ordinary = [k for k, record in self.threads.items() if record.get("type") != "test"]
                if len(ordinary) > THREADS_MAX:
                    for k in sorted(ordinary, key=lambda k: self.threads[k].get("at") or 0)[:-THREADS_MAX]:
                        del self.threads[k]
            self.store.put("notify:threads", self.threads)
        return ts

    async def push(self, title, link):
        """True when the push was accepted; False when ntfy is off, has no topic, or failed."""
        if not (self.settings["ntfy"] and self.ntfy_url):
            return False
        try:
            await self._call(self._ntfy, self.ntfy_url, title, link)
            self.status["ntfy"] = "ok"
            return True
        except Exception as e:  # noqa: BLE001
            self.status["ntfy"] = "failing"
            self._fail("ntfy", type(e).__name__)
            return False

    async def send_test(self):
        """One test DM, one test push and (Release email on) one test email, each reported on its own. lastError is
        cleared first, so it holds only what failed in this test."""
        self.status["lastError"] = None
        ts = await self.post("dm", "CommandCenter test: Slack works. Reply in this thread to check that your replies "
                                   "reach CommandCenter.", item={"type": "test"})
        pushed = await self.push("CommandCenter test", self.link())
        mailed = await self.mail.send_test() if self.settings["releaseMail"] else False
        return {"ok": True, "slack": bool(ts), "ntfy": pushed, "mail": mailed, "status": self.status_now()}

    # ----- Needs You → DM and ntfy -----

    def needs(self):
        st = self.d.state()
        items = [dict(n) for n in st.get("needs") or []]
        for n in items:
            if n.get("kind") == "questions" and is_ticket(n.get("ref")) and not self.client(n.get("project")):
                n["qids"] = [q["id"] for q in self.open_questions(n["ref"])]
        for b in st.get("blocked") or []:
            items.append({"project": b.get("project"), "kind": "blocked", "ref": b.get("pane_id"),
                          "text": f"{b.get('name') or 'an agent'} is waiting for you"})
        return items

    def need_text(self, n, plan=None, review=None):
        """The DM for one item. A client project's carries its ID and a risk line only. `plan` is a plan gate's
        plan as send_need read it (so the DM shows exactly what its planHash covers); `review` likewise is a merge
        gate's review, whose head the item records."""
        proj = n.get("project")
        label = need_label(n)
        link = self.link(n)
        open_ = f"\n<{link}|Open in CommandCenter>" if link else ""
        if self.client(proj):
            return (f"*{self.name(proj)}* · {esc(n.get('ref'))} · {label}\nClient project: details stay in CommandCenter. "
                    f"Risk: waiting on you; nothing moves until you act.{open_}")
        lines = [f"*{self.name(proj)}* · {esc(n.get('ref'))} · {label}", esc(str(n.get("text") or "")[:300])]
        if n.get("kind") == "questions" and is_ticket(n.get("ref")) and not n.get("stale"):
            shown = set(n.get("qids") or [])
            qs = [q for q in self.open_questions(n["ref"]) if q["id"] in shown]
            several = len(qs) > 1
            for i, q in enumerate(qs, 1):
                lines.append(f"{i}. {esc(q['text'][:400])}")
                lines += option_lines(q, letters=several)
            choice = any(q.get("kind") == "choice" and q.get("options") for q in qs)
            if several:
                lines.append("_Reply in this thread with numbered lines (1. …, 2. …): "
                             + ("an option's letter, or your own answer" if choice else "one answer each") + "._")
            else:
                lines.append("_Reply in this thread with " + ("an option's number, or your own answer" if choice
                                                              else "your answer") + "._")
            lines.append("_A reply that ends with ? goes to the agent as your question; its answer comes back here._")
        elif n.get("kind") == "gate" and n.get("gate") in PLAN_GATES:
            p = plan
            if proj in NO_PLAN_REPLY:
                lines.append("_Approve this plan in CommandCenter, where the full review evidence is. "
                             "A reply here goes to the lead._")
            elif p is None:
                lines.append("_The plan could not be read here: approve it in CommandCenter. A reply here goes to the lead._")
            else:
                lines += plan_lines(p["plan"], p["review"])
                if redact("\n".join(lines))[1] or unshown("\n".join(lines)) or plan_unshown(p["plan"]):
                    # Part of it would not show (post() redacts; Slack draws no invisible character): no planHash.
                    lines.append("_Part of this plan cannot be shown here, so it is approved in CommandCenter only. A "
                                 "reply here goes to the lead._")
                else:
                    lines.append("_Reply *approve* to approve this plan and start implementation, or write to the "
                                 "lead._")
        elif n.get("kind") == "gate" and n.get("gate") == "merge" and self.allows("merge"):
            rv = review if review is not None else self._review(n.get("ref"))
            if rv.get("head"):
                lines.append(f"*PR:* {esc(rv.get('pr') or 'linked PR')} · head `{esc(str(rv['head'])[:12])}` · review "
                             f"{esc(rv.get('verdict'))}")
                lines.append("_Reply *merge* to merge this PR at this head, as the Merge button does, or write to the "
                             "lead._")
            else:
                lines.append("_Merge this in CommandCenter. A reply here goes to the lead._")
        elif n.get("kind") == "gate" and n.get("gate") == "deploy" and self.allows("deploy"):
            lines.append("_Reply *approve* and the agent prepares it: its deploy plan comes to you as a new message, "
                         "and nothing deploys until you reply *deploy* to that one._")
        elif n.get("kind") == "gate" and n.get("gate") == "failure" and self.allows("failure", proj):
            lines.append("_Reply *approve* to clear the blocker and resume, *fix* (with what to fix, if you like) to "
                         "send it back to implementation as Fix and continue does, *replan:* and why to send it back "
                         "to planning, or write to the lead._")
        elif n.get("kind") == "gate" and n.get("gate") == "ui" and self.allows("ui", proj):
            lines.append("_Reply *approve* to accept the UI, or write to the lead._")
        elif n.get("kind") == "gate":
            lines.append("_Approve this in CommandCenter. A reply here goes to the lead._")
        return "\n".join(lines) + open_

    def _work(self, key):
        try:
            return self.d.task_work(key) or {}
        except Exception:  # noqa: BLE001
            return {}

    def _review(self, key):
        return self._work(key).get("review") or {}

    def _deploy(self, key):
        return self._work(key).get("deploy") or {}

    async def send_deploy_plan(self, key, project):
        """The plan an agent recorded for a deploy Jay approved (pipeline.deploy_plan): a new DM, its own item, whose
        "deploy" reply is the go (deploy_go). The agent's lines are in a code block, so they read as its text, not ccd's.
        Every line is shown whole, since the go approves the whole plan; one that will not fit in a post gets no go
        from Slack. Sent at any hour, like a Slack approval's own reply: Jay asked for this plan, so quiet hours do
        not hold it."""
        d = self._deploy(key)
        if self.client(project) or not d.get("plan") or d.get("goAt") or d.get("result"):
            return
        text = str(d["plan"].get("summary") or "")
        shown_lines = [esc(line) for line in text.splitlines() if line.strip()]
        # A code block: no Slack formatting applies inside it (a struck-through or bold step reads as written), and
        # pipeline.deploy_plan refuses the ``` that would end it early.
        quoted = ["```", *shown_lines, "```"]
        head = f"*{self.name(project)}* · {esc(key)} · Deploy plan ready · {len(shown_lines)} lines"
        link = self.link({"ref": key})
        open_ = f"\n<{link}|Open in CommandCenter>" if link else ""
        plan_hash = plan_digest(d["plan"])
        if not self.allows("deploy"):
            # A Slack approval is confirmed only from Slack (pipeline.deployed): say how to turn it back on.
            hint = ("_Deploys from Slack are off now: set Your Slack replies to Everything in CommandCenter, then "
                    "reply *deploy* here._")
        else:
            hint = "_Reply *deploy* to deploy it by this plan. Nothing deploys until you do._"
            if d.get("heldUntil"):
                hint += (f"\n_Held for the release window until {local_time(self.settings, d['heldUntil'])}: "
                         "a *deploy* reply before then is refused._")
        body = "\n".join([head, *quoted, hint]) + open_
        shown, hidden = redact(body)
        if hidden or unshown(body) or len(shown) > POST_LIMIT:
            # post() would hide part of it or cut it, so Jay would not see all of what "deploy" approves.
            # (pipeline.deploy_plan refuses such a plan; this holds for one recorded before that check.)
            plan_hash = None
            body = "\n".join([head, "_This plan cannot be shown here in full, so it cannot be confirmed from Slack. "
                                     "Reply here to ask the agent for a shorter one with no secrets in it._"]) + open_
        await self.post("dm", body, item={"type": "deploy_go", "project": project, "ref": key, "planHash": plan_hash})
        await self.push(f"{self.name(project)}: deploy plan ready · {key}", link)

    def _plan(self, key):
        """The ticket's plan and its technical review as ccd has them now; None when there is no plan to show."""
        try:
            w = self.d.task_work(key) or {}
        except Exception:  # noqa: BLE001
            return None
        plan = w.get("plan") or {}
        return {"plan": plan, "review": w.get("planReview")} if plan.get("summary") else None

    def push_title(self, n):
        proj = n.get("project")
        if self.client(proj):
            return f"{self.name(proj)}: {n.get('ref')} needs you"
        return f"{self.name(proj)}: {need_label(n)} · {n.get('ref')}"

    async def send_need(self, n):
        item = {"type": "need", "project": n.get("project"), "kind": n.get("kind"), "gate": n.get("gate"),
                "ref": n.get("ref"), "stale": bool(n.get("stale")), "qids": list(n.get("qids") or []),
                "textHash": _digest(n.get("text")), "since": n.get("since")}
        p = rv = None
        if n.get("kind") == "gate" and n.get("gate") == "merge" and not self.client(n.get("project")):
            # The head this DM shows, read once: a merge reply merges exactly it (approve()).
            rv = self._review(n.get("ref"))
            item["head"] = rv.get("head")
        if (n.get("kind") == "gate" and n.get("gate") in PLAN_GATES
                and n.get("project") not in NO_PLAN_REPLY and not self.client(n.get("project"))):
            # The plan this DM shows, read once. An approve applies to this plan only (approve()).
            p = self._plan(n.get("ref"))
            item["planHash"] = plan_digest(p["plan"]) if p else None
        text = self.need_text(n, plan=p, review=rv)
        if p is not None and (redact(text)[1] or unshown(text) or plan_unshown(p["plan"])):
            # Part of what an approve approves would not show: CommandCenter only.
            item["planHash"] = None
        await self.post("dm", text, item=item)
        await self.push(self.push_title(n), self.link(n))

    async def check_needs(self):
        items = {item_key(n): n for n in self.needs()}
        if self.seen is None:
            # First run: today's queue is the baseline (it is in the morning summary), not a burst of messages.
            self.seen = set(items)
            self.store.put("notify:seen", sorted(self.seen))
            return
        new = [items[k] for k in items if k not in self.seen]
        self.seen = set(items)
        self.store.put("notify:seen", sorted(self.seen))
        quiet = in_quiet(self.settings, self.clock())
        for n in new:
            if quiet:
                self.held = (self.held + [n])[-HELD_MAX:]
            else:
                await self.send_need(n)
        if quiet:
            self.store.put("notify:held", self.held)
        elif self.held:
            held, self.held = self.held, []
            self.store.put("notify:held", [])
            still = {k for k in items}
            waiting = [n for n in held if item_key(n) in still]
            if waiting:
                await self.post("dm", f"Good morning. {len(waiting)} item{'s' if len(waiting) != 1 else ''} came in "
                                      f"during quiet hours and still need you:")
                for n in waiting:
                    await self.send_need(n)

    # ----- channel alerts -----

    def alert_text(self, ev):
        kind, proj, data = ev.get("kind"), ev.get("project"), ev.get("data") or {}
        if kind == "pr.ci_changed" and data.get("to") != "✗":
            return None
        if kind == "task.pipeline":
            what = PIPELINE_ALERTS.get(data.get("kind"))
            if not what:
                return None
            if self.client(proj):
                return f"{esc(ev.get('ref'))} {what}"
            text = ev.get("text")
            return merge_notice_text(data.get("kind"), text) if data.get("kind") in MERGE_NOTICES else esc(text)
        if self.client(proj):
            return f"{esc(ev.get('ref') or '')} {kind}".strip()
        return esc(ev.get("text"))

    async def on_event(self, ev):
        kind = ev.get("kind")
        if kind == "chat.reply":
            await self.relay_reply(ev)
            return
        if kind in ("budget.alert", "budget.shares"):
            await self.relay_budget_alert(ev)
            return
        if kind == "alert.raised" and ev.get("source") == "alerts" and not ev.get("project"):
            await self.post(self.conf["cto_channel"], f":warning: {esc(ev.get('text'))}")
            return
        if kind not in ALERT_KINDS:
            return
        proj = ev.get("project")
        if kind == "task.pipeline" and (ev.get("data") or {}).get("kind") == "pipeline.deploy_prepared" \
                and is_ticket(ev.get("ref")):
            await self.send_deploy_plan(ev["ref"], proj)
        chan = self.conf["channels"].get(proj)
        if not chan or self.client(proj):
            return
        if kind == "task.pipeline" and is_ticket(ev.get("ref")):
            if (ev.get("data") or {}).get("kind") in TEAM_KINDS:
                await self.team_step(ev, chan)
            return
        text = self.alert_text(ev)
        if text:
            await self.post(chan, text)

    async def relay_budget_alert(self, ev):
        """A weekly budget alert (CC-064 a): the app's channel, or the CTO channel for the all-apps line, posted as the
        app itself (not under a lead's name: no lead wrote it). A client project's channel is never used."""
        proj = ev.get("project")
        if proj and self.client(proj):
            return
        chan = self.conf["channels"].get(proj) if proj else self.conf["cto_channel"]
        if chan:
            await self.post(chan, f":bar_chart: {esc(ev.get('text'))}")

    async def team_step(self, ev, chan):
        """One step of a ticket, in the ticket's own thread in its project's channel, under the seat that recorded
        it (SEATS). The first step starts the thread. Jay's replies there go to the lead with the ticket's key.
        Merged, deployed and done also show in the channel itself."""
        key, data = ev["ref"], ev.get("data") or {}
        text = str(ev.get("text") or "")
        if text.startswith(key + " "):
            text = text[len(key) + 1:]
        if data.get("kind") in ("pipeline.handoff", "pipeline.user_checked"):
            work = self._work(key)
            when = ev.get("at") or self.clock()
            if data.get("kind") == "pipeline.handoff":
                handoff = work.get("handoff") or {}
                if (handoff.get("at") or 0) > when:
                    handoff = {}  # A newer handoff is a different Slack update.
                parts = [f"{label}: {str(handoff[field])[:220]}"
                         + (f" (owner: {handoff['owner']})" if field == "next" and handoff.get("owner") else "")
                         for field, label in
                         (("done", "Completed"), ("next", "Next"), ("blockers", "Blocked by")) if handoff.get(field)]
                text = "\n".join(parts) or text
            else:
                check = work.get("userCheck") or {}
                if check.get("note") and (check.get("at") or 0) <= when:
                    text += f"\nChecked: {str(check['note'])[:220]}"
        root = await self._ticket_thread(key, ev.get("project"), chan)
        if root is None:
            return
        kind = data.get("kind")
        body = merge_notice_text(kind, text) if kind in MERGE_NOTICES else esc(text)
        if kind == "pipeline.questions":
            # The questions themselves, not only "Claude needs 1 answer": Jay answers where he reads them, and a
            # bare pick in this thread answers exactly these (ticket_pick).
            mine = [x for x in self.open_by_id(ev.get("project")).values() if x[1] == key]
            if mine:
                body = "\n".join([body] + self.question_lines(mine) + [self.how_to_answer(mine, here=True)])
                self.tickets[key] = dict(self.tickets.get(key) or {}, qids=[q["id"] for _, _, q in mine[:LIST_MAX]])
                self.store.put("notify:tickets", self.tickets)
        await self.post(chan, body, thread_ts=root, who=SEATS.get(data.get("actor")),
                        broadcast=data.get("kind") in PIPELINE_ALERTS)

    def _ticket_item(self, cid, ts):
        """A ticket's thread found from notify:tickets, for a root that `threads` has already pruned (it keeps
        1000 posts; a busy week can push a quiet ticket's root out while the ticket is still open)."""
        for key, t in self.tickets.items():
            if t.get("ts") == ts and self._ids.get(t.get("channel")) == cid:
                return {"type": "ticket", "project": t.get("project") or self.project_of_channel(cid), "ref": key}
        return None

    async def _ticket_thread(self, key, project, chan):
        """The ts of the ticket's thread in `chan`, starting it (key, title, a link) the first time."""
        t = self.tickets.get(key)
        if t and t.get("channel") == chan:
            return t["ts"]
        try:
            title = str((self.d.tasks.get(key) or {}).get("title") or "") if getattr(self.d, "tasks", None) else ""
        except Exception:  # noqa: BLE001 — a ticket ccd cannot read still gets its thread
            title = ""
        link = self.link({"ref": key})
        head = f"*{esc(key)}*" + (f" · {esc(title[:150])}" if title else "") + (f"  <{link}|Open>" if link else "")
        ts = await self.post(chan, head, item={"type": "ticket", "project": project, "ref": key})
        if ts is None:
            return None
        self.tickets[key] = {"channel": chan, "ts": ts, "at": self.clock(), "project": project}
        if len(self.tickets) > TICKETS_MAX:
            for k in sorted(self.tickets, key=lambda k: self.tickets[k].get("at") or 0)[:len(self.tickets) - TICKETS_MAX]:
                del self.tickets[k]
        self.store.put("notify:tickets", self.tickets)
        return ts

    # ----- summaries -----

    def _day_events(self, since):
        """{project: {kind: [ticket keys]}} for merges, deploys and done in the window, from tasks.db."""
        out = {}
        tasks = getattr(self.d, "tasks", None)
        if tasks is None:
            return out
        for proj, key, kind in tasks.db.execute(
                "SELECT t.project, t.key, e.kind FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id WHERE e.at >= ? "
                "AND e.kind IN ('pipeline.merged','pipeline.auto_merged','pipeline.deployed','pipeline.done') "
                "ORDER BY e.id", (since,)):
            out.setdefault(proj, {}).setdefault(kind, []).append(key)
        return out

    def owner_summary(self, now):
        st = self.d.state()
        needs = {}
        for n in self.needs():
            needs[n.get("project")] = needs.get(n.get("project"), 0) + 1
        day = self._day_events(now - 86400)
        try:
            usage = self.d.usage_state() or {}
        except Exception:  # noqa: BLE001
            usage = {}
        budgets = {b["project"]: b for b in usage.get("budgets") or []}
        spent = {r["key"]: r.get("costUsd") or 0 for r in usage.get("byProject") or []}
        keys = [p["key"] for p in self.d._projects()] if hasattr(self.d, "_projects") else \
            [p.get("key") for p in st.get("projects") or []]
        lines = [f"*Owner's summary* · {local_day(self.settings, now)}"]
        for k in keys:
            shipped = len(set(day.get(k, {}).get("pipeline.done", []) + day.get(k, {}).get("pipeline.merged", [])
                              + day.get(k, {}).get("pipeline.auto_merged", [])))
            deployed = len(set(day.get(k, {}).get("pipeline.deployed", [])))
            b = budgets.get(k)
            money = (f"${b['spentUsd']:.0f} of ${b['monthlyUsd']:.0f} this month" if b and b.get("monthlyUsd")
                     else f"${spent.get(k, 0):.0f} in 14 days, no budget set")
            line = f"• *{self.name(k)}*: {shipped} shipped, {deployed} deployed, {needs.get(k, 0)} waiting on you, {money}"
            if self.client(k):
                line += " · client: details in CommandCenter"
            lines.append(line)
        total = sum(needs.values())
        link = self.link()
        lines.append(f"{total} item{'s wait' if total != 1 else ' waits'} on you in all." + (f" <{link}|Open Needs You>" if link else ""))
        return "\n".join(lines)

    def tech_summary(self, key, now):
        st = self.d.state()
        view = next((v for v in st.get("projects") or [] if v.get("key") == key), None) or {}
        day = self._day_events(now - 86400).get(key, {})
        prs = view.get("prs") or []
        lines = [f"*Technical summary* · {self.name(key)} · {local_day(self.settings, now)}",
                 f"Main checks: {view.get('main_ci') or 'unknown'}",
                 f"Open PRs: {len(prs)}"]
        for pr in prs[:10]:
            review = pr.get("review") or pr.get("reviewDecision") or "no review"
            lines.append(f"  • #{pr.get('number')} {esc(str(pr.get('title') or '')[:80])} · checks {pr.get('ci') or '?'} · {review}")
        merged = sorted(set(day.get("pipeline.merged", []) + day.get("pipeline.auto_merged", [])))
        lines.append(f"Merged in 24 h: {', '.join(merged) if merged else 'none'}")
        deployed = sorted(set(day.get("pipeline.deployed", [])))
        lines.append(f"Deployed in 24 h: {', '.join(deployed) if deployed else 'none'}")
        waiting = [n for n in self.needs() if n.get("project") == key]
        lines.append(f"Waiting on Jay: {len(waiting)}" + (" (" + ", ".join(esc(n.get('ref')) for n in waiting[:8]) + ")"
                                                          if waiting else ""))
        return "\n".join(lines)

    async def summaries(self, force=False):
        now = self.clock()
        if not force and not due(self.settings, self.settings["summaryAt"], self.daily.get("summary"), now):
            return False
        self.daily["summary"] = local_day(self.settings, now)
        self.store.put("notify:daily", self.daily)
        await self.post(self.conf["cto_channel"], self.owner_summary(now))
        for key, chan in self.conf["channels"].items():
            if not self.client(key):
                await self.post(chan, self.tech_summary(key, now))
        return True

    # ----- evening merge list (CC-084) -----

    MERGE_LIST_AT = "18:00"
    # c1 fixes the evening at America/Winnipeg, not at the configurable notification timezone: with another
    # setting the schedule and the once-a-day key would otherwise move (CC-084 review).
    MERGE_LIST_SETTINGS = {"timezone": "America/Winnipeg"}
    MERGE_LIST_MAX = 3500       # under POST_LIMIT, so post() never cuts a line or a link in half

    def merge_list_text(self):
        """One line per PR Jay can merge now, or None when there is none. Uses the daemon's own merge_batch (the
        Ready to merge press), not the Needs Jay queue: that queue swaps a gate for an open question and carries
        the gate reason, not the title. Read-only: it never merges, approves or touches a ticket (Jay merges)."""
        rows = []
        for p in self.d._projects():
            if registry.paused(p["key"]):
                # The Merge ready dialog hides a paused project (Merge.tsx; api.py reads the same registry flag),
                # so the digest must not offer what Jay cannot press (CC-084).
                continue
            try:
                ready, _ = self.d.merge_batch(p["key"])
            except Exception as e:  # noqa: BLE001 — one project's failure must not hide the others
                self._fail("merge list " + str(p.get("key")), e)  # CC-127: the exception itself, as the other sinks pass it
                continue
            for r in ready:
                if self.client(p["key"]):
                    # A client project's details stay in CommandCenter, as in need_text().
                    rows.append(f"- {esc(r['key'])} (client project: details in CommandCenter)")
                    continue
                pr = r.get("pr")
                url = github.pr_ref_url(pr) if pr else None
                tail = f" <{url}|{esc(pr)}>" if url else (f" {esc(pr)}" if pr else "")
                rows.append(f"- {esc(r['key'])} {esc(str(r.get('title') or '')[:90])}{tail}")
        if not rows:
            return None
        head = f"{len(rows)} PR{'s' if len(rows) != 1 else ''} ready to merge:\n"
        if len(head) + sum(len(x) + 1 for x in rows) <= self.MERGE_LIST_MAX:
            return head + "\n".join(rows)
        # One DM, whole lines only; the rest is named by count and points at the full list in CommandCenter.
        kept, size = [], len(head) + 90
        for line in rows:
            if size + len(line) + 1 > self.MERGE_LIST_MAX:
                break
            kept.append(line)
            size += len(line) + 1
        return (head + "\n".join(kept) + f"\n+{len(rows) - len(kept)} more: the full list is under Merge ready "
                "in CommandCenter")

    async def merge_list(self):
        """The 18:00 Winnipeg DM. Marked sent for the day before it is posted, so a restart or a second tick that
        evening never sends it again; nothing ready (or quiet hours) sends nothing."""
        now = self.clock()
        if not due(self.MERGE_LIST_SETTINGS, self.MERGE_LIST_AT, self.daily.get("mergeList"), now):
            return False
        self.daily["mergeList"] = local_day(self.MERGE_LIST_SETTINGS, now)
        self.store.put("notify:daily", self.daily)
        # Quiet hours win (Jay, Messages #340): the day is already marked sent above, so a list that falls in quiet
        # hours is skipped for that evening, not held until they end. Merge ready in Command Center shows the same list.
        text = self.merge_list_text()
        if text is None or in_quiet(self.settings, now):
            return False
        return bool(await self.post("dm", text))

    # ----- Jay's replies -----

    def open_questions(self, key):
        try:
            work = self.d.task_work(key)
        except Exception:  # noqa: BLE001
            return []
        return [q for q in work.get("questions") or [] if q.get("answer") is None and q.get("purpose") != "stale"]

    def project_of_channel(self, cid):
        for k, name in self.conf["channels"].items():
            if self._ids.get(name) == cid:
                return k
        return None

    def from_jay(self, ev, team=None):
        jay = self.conf["jay_member_id"]
        if not jay or ev.get("user") != jay:
            return False
        if ev.get("subtype") or ev.get("bot_id"):
            return False
        if self.conf["team_id"] and (team or ev.get("team")) != self.conf["team_id"]:
            return False
        return ev.get("type") == "message" and isinstance(ev.get("text"), str)

    async def on_slack(self, payload):
        """One Events API payload from the socket. Anything not from Jay is dropped without a trace in Slack."""
        ev = (payload or {}).get("event") or {}
        if not self.settings["slack"] or not self.from_jay(ev, payload.get("team_id")):
            return None
        # Slack redelivers an event after a missed ack or a reconnect: act on each message once.
        mark = ev.get("client_msg_id") or payload.get("event_id") or f"{ev.get('channel')}:{ev.get('ts')}"
        if mark in self.seen_events:
            return None
        self.seen_events.append(mark)
        self.store.put("notify:events", list(self.seen_events))
        cid, text = ev.get("channel"), ev["text"].strip()
        thread = ev.get("thread_ts")
        here = thread or ev.get("ts")
        item = self.threads.get(f"{cid}:{thread}") if thread else None
        if item is None and thread:
            item = self._ticket_item(cid, thread) or self.mail.find_thread(cid, thread)
        # CC-093: top-level means no thread, or the thread's own parent; carried to to_lead without changing the
        # many handler signatures between. Default False, so a path that never sets it is never a request.
        try:
            age = self.clock() - float(ev.get("ts"))
        except (TypeError, ValueError, OverflowError):   # OverflowError: a whole-number ts too big for a float
            age = None   # no readable ts: cannot show it is fresh, so it is not a request
        fresh = age is not None and -REQUEST_MAX_FUTURE_S <= age <= REQUEST_MAX_AGE_S
        candidate = bool(fresh and not quotes_others(ev) and (not thread or thread == ev.get("ts")))
        if candidate:
            cand_key, now = f"{cid}:{ev.get('ts')}", self.clock()
            cands = {k: t for k, t in (self.store.get(CANDIDATES_KEY, {})[0] or {}).items()
                     if now - t <= REQUEST_MAX_AGE_S + REQUEST_MAX_FUTURE_S}
            if cand_key in cands:
                candidate = False          # the same message again: it already had its chance to be a request
            else:
                cands[cand_key] = now
            self.store.put(CANDIDATES_KEY, cands)    # written before the delivery, so a crash cannot allow a replay
        bare = "thread_ts" not in ev and not ev.get("files")
        # CC-087: budget-share proof is only Jay's own top-level words, never a thread reply or a forward.
        proof_token = _SLACK_PROOF.set(not thread and not ev.get("message_snapshots"))
        token = _TOP_LEVEL.set(candidate)
        try:
            result = await self.handle_reply(cid, item, text, ev, bare=bare, at=ev.get("ts"), threaded=bool(thread))
        finally:
            _TOP_LEVEL.reset(token)
            _SLACK_PROOF.reset(proof_token)
        self.d._event("notify", "notify.slack_reply", f"Slack reply: {result['did']}",
                      project=result.get("project"), ref=(item or {}).get("ref"),
                      data={"kind": result["did"], "count": len(text)})
        # CC-088: nothing posts in quiet hours, so a release thread's answer is dropped then (nothing is held or queued).
        if result.get("say") and not ((item or {}).get("type") == "release" and in_quiet(self.settings, self.clock())):
            if result.get("bare"):
                for part in approval_reply_parts(result["say"]):
                    await self._reply(cid, here, "*CommandCenter* · " + part)
            else:
                await self._reply(cid, here, result["say"])
        if result.get("message_id") is not None:
            self.threads[f"msg:{result['message_id']}"] = {"type": "origin", "channel": cid, "ts": here,
                                                         "conversation": result.get("project"), "at": self.clock()}
            self.store.put("notify:threads", self.threads)
        return result

    async def _reply(self, cid, ts, text, who=None):
        """Post in a thread. True when Slack took it."""
        if not self.settings["slack"]:
            return False
        try:
            as_, prefix = self._as(who)
            await self._call(self.slack().post, cid, redact(prefix + text)[0][:POST_LIMIT], ts, as_)
        except SlackError as e:
            self._fail("slack reply", e)
            return False
        return True

    async def handle_reply(self, cid, item, text, ev=None, *, bare=False, at=None, threaded=False):
        if item and item.get("type") == "release":
            # CC-088: a release list's thread only pulls. This returns before every approve, merge, deploy and
            # lead path, so no other word there does anything but get a why (tech review A6).
            return await self.mail.pull(item, text, ev or {})
        match = BARE_APPROVE_RE.fullmatch(text) if bare and item is None else None
        approving = APPROVE_RE.match(text) or MERGE_RE.match(text) or DEPLOY_RE.match(text)
        in_gate = item is not None and (item.get("type") == "deploy_go" or
                                        (item.get("type") == "need" and item.get("kind") == "gate"))
        if (match or (in_gate and approving)) and quotes_others(ev or {}):
            # CC-083 (Codex p7 1, round 2): quoted or forwarded words never approve, keyed or bare, top level or in a
            # gate, merge or deploy thread. Jay types it himself. Answers, "fix" and "replan" are not blocked here.
            return {"did": "quoted_approval", "bare": True, "project": (item or {}).get("project"),
                    "say": "Not approved: this message quotes or forwards other words. Type approve KEY yourself."}
        r = await self._handle_reply(cid, item, text, bare_match=match, at=at, threaded=threaded)
        if str(r.get("did") or "").startswith("lead_") and (looks_like_pick(text) or named_answers(text)):
            open_ = self.open_by_id()
            if open_:
                # Said by ccd, not left to the lead: a pick that went to the lead as chat is not an answer.
                first = next(iter(open_))
                r = dict(r, say=(r.get("say") or "") + f" That was not recorded as an answer: reply with the "
                                                       f"question's number and your pick (`{first} 1`), or say "
                                                       "*questions* to see the open ones.")
        return r

    async def _handle_reply(self, cid, item, text, *, bare_match=None, at=None, threaded=False):
        if not text:
            return {"did": "empty"}
        if item and item.get("type") == "test":
            # The test DM's own thread: say the reply arrived and pass it to no one (it used to reach the CTO).
            return {"did": "test_reply", "say": "Got it: your Slack replies reach CommandCenter. This reply went to "
                                                "no one else."}
        if item and item.get("type") == "ticket":
            proj, key = item.get("project"), item.get("ref")
            if not self.client(proj):
                named = named_answers(text)
                if named and self._all_open(named):
                    return await self.answer_named(named)
                if SHOW_RE.match(text):
                    return self.show_questions(proj, key)
                if looks_like_pick(text):
                    r = await self.ticket_pick(key, proj, text)
                    if r:
                        return r
            return await self.to_lead(proj, text, key)
        if item and item.get("type") == "need":
            proj, ref = item.get("project"), item.get("ref")
            if not self.client(proj):
                named = named_answers(text)
                if named and self._all_open(named):
                    # "305 1" names its question wherever it is typed, but only when each name is an open question
                    # Slack may answer: "12 apples" stays this question's own answer, and a typo reaches the lead
                    # with ccd's note that nothing was recorded.
                    return await self.answer_named(named)
                if item.get("kind") == "questions" and not item.get("stale") and text.rstrip().endswith("?"):
                    # Jay asks the agent back instead of answering (Jay, 2026-11-16): nothing is recorded as an answer.
                    return dict(await self.ask_back(ref, text, proj), project=proj)
                if item.get("kind") == "questions" and not item.get("stale"):
                    r = await self.answer(ref, text, item.get("qids") or [])
                    if r:
                        return dict(r, project=proj)
                gate = item.get("gate")
                if item.get("kind") == "gate" and gate == "merge" and self.allows("merge") \
                        and APPROVE_RE.match(text) and not MERGE_RE.match(text):
                    # A merge ships: an "ok" or 👍 is not one. (A deploy approval only asks for a plan, so it may.)
                    return {"did": "merge_word_needed", "project": proj,
                            "say": "Nothing was merged: reply *merge* to merge this PR."}
                if item.get("kind") == "gate" and gate == "failure" and self.allows("failure", proj) \
                        and not text.rstrip().endswith("?"):
                    # "fix what? the test or the code?" is a question for the lead, not Fix and continue.
                    fix, replan = FIX_RE.match(text), REPLAN_RE.match(text)
                    if fix or replan:
                        return dict(await self.unblock(ref, "rework" if fix else "replan",
                                                       (fix or replan).group(1), item), project=proj)
                word = {"merge": MERGE_RE, "deploy": DEPLOY_RE}.get(gate)
                if item.get("kind") == "gate" and (APPROVE_RE.match(text) or (word and word.match(text))):
                    return dict(await self.approve(ref, gate, item), project=proj)
            return await self.to_lead(proj, text, ref)
        if item and item.get("type") == "deploy_go":
            proj, ref = item.get("project"), item.get("ref")
            if not self.client(proj) and DEPLOY_RE.match(text):
                return dict(await self.deploy_go(ref, item), project=proj)
            if not self.client(proj) and APPROVE_RE.match(text):
                return {"did": "deploy_word_needed", "project": proj,
                        "say": "Nothing was deployed: reply *deploy* to deploy by this plan."}
            return await self.to_lead(proj, text, ref)
        if self._dm is None and cid not in self._ids.values():
            # After a restart ccd knows its DM's id only once it has posted there; Jay's DM was "ignored" till then.
            try:
                await self.dm_id()
            except SlackError as e:
                self._fail("slack dm", e)
        to = self._route(cid)
        if to is None and cid not in self._ids.values() and await self._reread_channels(cid):
            to = self._route(cid)
        if to and bare_match:
            return await self.match_bare_approve(text, to, at=at, channel=cid)
        if to and not self.client(to):
            named = named_answers(text)
            if named and self._all_open(named):
                return await self.answer_named(named)
            if SHOW_RE.match(text):
                return self.show_questions(None if to == "cto" else to)
            if cid == self._dm and looks_like_pick(text) and not (threaded and item is None):
                # CC-114: a pick in a thread ccd does not remember is never answered (it may be a newer DM's
                # question). It falls through to the CTO once, and handle_reply says it was not recorded as an answer.
                r = await self.dm_pick(text)
                if r:
                    return r
        if to:
            return await self.to_lead(to, text, None)
        return {"did": "ignored"}

    def _route(self, cid):
        """Whose a message outside an item's thread is: "cto" (the DM or #cto), a project key, or None."""
        if cid == self._dm or self._ids.get(self.conf["cto_channel"]) == cid:
            return "cto"
        return self.project_of_channel(cid)

    async def _reread_channels(self, cid):
        """The channel list is read when the socket connects, and Slack lists a private channel only once the bot is
        in it. A message from a channel the list lacks means the bot was invited since: read it again, at most once a
        minute for that channel (Slack sends events only from channels the bot is in, so there are few). Returns
        whether it was read."""
        now = self.clock()
        if now - self._ids_at.get(cid, float("-inf")) < IDS_REFRESH_S:
            return False
        self._ids_at = {k: v for k, v in self._ids_at.items() if now - v < IDS_REFRESH_S}
        self._ids_at[cid] = now
        try:
            self._ids = await self._call(self.slack().channels)
        except SlackError as e:
            self._fail("slack channels", e)
            return False
        return True

    async def ask_back(self, key, text, project):
        """Jay's question about a ticket's open questions: typed into its task session (Daemon.slack_ask_back), which
        answers into this thread (agent_reply). With no task session it goes to the project's lead instead."""
        try:
            r = await self.d.slack_ask_back(key, text)
        except Exception as e:  # noqa: BLE001
            return {"did": "ask_back_failed", "say": f"Could not send that: {esc(error_line(e))}"}
        if r.get("delivered"):
            return {"did": "asked_back",
                    "say": "Sent to the agent. Its answer comes back in this thread; your answers still go here too."}
        if r.get("noSession"):
            return await self.to_lead(project, text, key)
        return {"did": "ask_back_undelivered",
                # CC-120: the daemon's reason is not written here; a fixed line, as the other failure replies are.
                "say": "Not delivered: the task session was not reached. Try again in a minute."}

    def _questions_thread(self, key):
        """(channel id, ts) of the latest questions DM for this ticket, or None."""
        found = [(item.get("at") or 0, k) for k, item in self.threads.items()
                 if item.get("type") == "need" and item.get("kind") == "questions" and item.get("ref") == key]
        if not found:
            return None
        cid, _, ts = max(found)[1].partition(":")
        return (cid, ts) if cid and ts else None

    async def agent_reply(self, key, project, text):
        """The task session's answer to Jay's question (pipeline_cli reply), in the thread of the ticket's latest
        questions DM, quoted so it reads as the agent's words; a new DM when there is no such thread. Never a client
        project's. Returns whether it was posted."""
        if not self.settings["slack"] or self.client(project) or not str(text or "").strip():
            return False
        quoted = "\n".join(f"> {esc(line)}" for line in str(text).splitlines() if line.strip())
        body = f"*{self.name(project)}* · {esc(key)} · The agent answers:\n{quoted}"
        where = self._questions_thread(key)
        # CC-083: the agent's text lands where Jay reads decisions, so it counts as a newer post by someone other than
        # ccd: pending before the post, stamped after it, under the same keys a lead relay uses.
        try:
            cid = where[0] if where else await self.dm_id()
        except SlackError:
            cid = None
        keys = [project, f"slack:{cid}"] if cid else [project]
        if cid is None or self._cto_cid(cid):
            keys.append("cto")
        with self._lead_mark(keys):
            if where is None:
                return bool(await self.post("dm", body, item={"type": "ticket", "project": project, "ref": key}))
            try:
                await self._call(self.slack().post, where[0], redact(body)[0][:POST_LIMIT], where[1], None)
            except SlackError as e:
                self._fail("slack agent reply", e)
                return False
            return True

    async def answer(self, key, text, qids):
        """Answers exactly the questions that message showed. If any of them was answered since, or there are
        newer ones, nothing is recorded: a late reply never answers a question Jay did not see in Slack."""
        open_ = {q["id"]: q for q in self.open_questions(key)}
        if not qids or any(i not in open_ for i in qids):
            link = self.link({"ref": key})
            return {"did": "answer_stale",
                    "say": "These questions have changed since this message, so nothing was recorded. Answer the newer "
                           "message, or in CommandCenter." + (f" <{link}|Open it>" if link else "")}
        answers, bad = parse_answers([open_[i] for i in qids], text)
        if bad:
            return bad
        return await self._record(key, answers)

    async def _record(self, key, answers):
        try:
            # Jay, identified by his Slack member ID: answering is within what a Slack reply may do (C3, D4).
            r = await self.d.task_answers(key, {"answers": answers}, actor="jay", developer=True, via="slack")
        except Exception as e:  # noqa: BLE001
            # The class line, never the exception's words: they can carry paths or remote text, and this reply goes to
            # Slack (CC-106; #175 sends it from any thread).
            return {"did": "answer_failed", "say": f"Could not record that: {esc(error_line(e))}."}
        said = answered_say(r)
        return {"did": "answered", "say": said}

    # ----- answering from anywhere in Slack (Jay, 2026-11-30) -----
    # Before, only a reply in the questions DM's own thread was recorded; a reply in the ticket's channel thread or
    # in the DM itself reached the lead as chat, and question 305 stayed open after Jay answered it twice.

    def open_by_id(self, project=None):
        """{question id: (project, ticket key, question)}: every open question a Slack reply may answer (never a
        client project's), oldest ticket first as the needs list orders them."""
        out = {}
        for n in self.needs():
            proj, key = n.get("project"), n.get("ref")
            if n.get("kind") != "questions" or not is_ticket(key) or self.client(proj):
                continue
            if project and proj != project:
                continue
            for q in self.open_questions(key):
                out.setdefault(q["id"], (proj, key, q))
        return out

    def question_lines(self, items):
        """Open questions as a Slack list: each one's number, ticket and text, its options under it as a quote, the
        recommended one starred. Agent text stays on one line each."""
        lines = []
        for _, key, q in items[:LIST_MAX]:
            lines.append(f"*{q['id']}* · {esc(key)} · {esc(_cut(q['text'], 400))}")
            if q.get("kind") == "choice":
                for j, o in enumerate(q.get("options") or []):
                    line = f">*{j + 1}*  {esc(_cut(o, 200))}"
                    if q.get("recommended") == j:
                        line += "  ⭐ _recommended_" + (f": {esc(_cut(q.get('why'), 300))}" if q.get("why") else "")
                    lines.append(line)
            elif q.get("kind") == "yesno":
                lines.append(">yes or no")
        if len(items) > LIST_MAX:
            lines.append(f"_…and {len(items) - LIST_MAX} more in CommandCenter._")
        return lines

    def how_to_answer(self, items, here=False):
        first = items[0][2]["id"] if items else 305
        tail = ("Reply here with the option's number or *recommended*, or anywhere in Slack with the question's "
                f"number and your pick: `{first} 1`") if here else \
            f"To answer, reply anywhere in Slack with the question's number and your pick: `{first} 1`"
        return f"_{tail}, or `{first} recommended`. Several at once: one per line._"

    def show_questions(self, project=None, key=None):
        """Jay's "show me the questions": the open ones of this ticket, this project, or (DM, #cto) all of them."""
        found = list(self.open_by_id(project).values())
        if key:
            found = [x for x in found if x[1] == key]
        if not found:
            where = key or (self.name(project) if project else "any project")
            return {"did": "questions_none", "project": project, "say": f"No open questions for {esc(where)}."}
        if key:
            t = dict(self.tickets.get(key) or {})
            if t:
                # What this thread showed: a bare pick here answers exactly these (ticket_pick).
                self.tickets[key] = dict(t, qids=[q["id"] for _, _, q in found[:LIST_MAX]])
                self.store.put("notify:tickets", self.tickets)
        head = f"{plural(len(found), 'open question')}" + (f" on {esc(key)}" if key else "") + ":"
        body = "\n".join([head] + self.question_lines(found) + [self.how_to_answer(found, here=bool(key))])
        return {"did": "questions_shown", "project": project, "say": body}

    def _all_open(self, pairs):
        open_ = self.open_by_id()
        keys = {x[1] for x in open_.values()}
        return all((ref in open_) if isinstance(ref, int) else (ref in keys) for ref, _ in pairs)

    async def answer_named(self, pairs):
        """Answers named by question number ("305 1") or ticket ("CC-104 recommended"). Every line is checked
        before anything is recorded; a ticket with several open questions needs the question's number."""
        open_ = self.open_by_id()
        picked, seen = [], set()
        for ref, pick in pairs:
            if isinstance(ref, int):
                if ref not in open_:
                    return {"did": "answer_unknown",
                            "say": f"Question {ref} is not open (answered already, or not one Slack can answer), so "
                                   "nothing was recorded. Say *questions* to see the open ones."}
                proj, key, q = open_[ref]
            else:
                mine = [x for x in open_.values() if x[1] == ref]
                if not mine:
                    return {"did": "answer_unknown", "say": f"{esc(ref)} has no open question, so nothing was recorded."}
                if len(mine) > 1:
                    return {"did": "answer_which", "project": mine[0][0],
                            "say": f"{esc(ref)} has {len(mine)} open questions, so nothing was recorded. Name the one "
                                   "you mean:\n" + "\n".join(self.question_lines(mine) + [self.how_to_answer(mine)])}
                proj, key, q = mine[0]
            if q["id"] in seen:
                return {"did": "answer_invalid", "say": f"Question {q['id']} was answered twice here, so nothing was "
                                                        "recorded. Name each question once."}
            seen.add(q["id"])
            got, why = resolve_answer(q, pick, f"Question {q['id']}")
            if why:
                return {"did": "answer_invalid", "project": proj, "say": why}
            picked.append((proj, key, q["id"], got))
        by_ticket = {}
        for proj, key, qid, got in picked:
            by_ticket.setdefault((proj, key), []).append({"id": qid, "answer": got})
        said, dids = [], []
        for (proj, key), answers in by_ticket.items():
            r = await self._record(key, answers)
            dids.append(r["did"])
            what = "; ".join(f"{a['id']}: “{esc(cut(a['answer'], 120))}”" for a in answers)
            said.append(f"*{esc(key)}* · {what}. {r['say']}")
        did = "answered" if all(d == "answered" for d in dids) else "answer_failed"
        return {"did": did, "project": picked[0][0], "say": "\n".join(said)}

    async def ticket_pick(self, key, project, text):
        """A bare pick in a ticket's channel thread ("1", "Answer: recommended"). It answers what ccd last showed in
        that thread, when those questions are all still open; otherwise ccd shows the open ones and records nothing,
        so a pick never lands on a question Jay has not seen. None when the ticket has no open question."""
        mine = [x for x in self.open_by_id(project).values() if x[1] == key]
        if not mine:
            return None
        open_ids = {x[2]["id"] for x in mine}
        shown = [i for i in (self.tickets.get(key) or {}).get("qids") or []]
        if shown and set(shown) <= open_ids and (len(shown) == 1 or is_recommended(text)):
            r = await self.answer(key, text, shown)
            return dict(r, project=project)
        r = self.show_questions(project, key)
        lead = ("Nothing was recorded yet: these questions changed since this thread showed them. "
                if shown and not set(shown) <= open_ids else "Nothing was recorded yet. ")
        if len(mine) > 1 and shown and set(shown) <= open_ids:
            lead = "Nothing was recorded: this ticket has several open questions, so name the one you mean. "
        return dict(r, did="answer_shown", say=lead + r["say"])

    async def dm_pick(self, text):
        """A bare pick typed in the DM itself, not in a thread: it answers the questions DM ccd posted last, only
        when ccd's latest DM post is that questions DM (not a lead's reply, not another item)."""
        item = self.threads.get(self.last_dm or "")
        if not item or item.get("type") != "need" or item.get("kind") != "questions" or item.get("stale") \
                or self.client(item.get("project")) or not is_ticket(item.get("ref")):
            return None
        r = await self.answer(item["ref"], text, item.get("qids") or [])
        return dict(r, project=item.get("project"), say=f"For *{esc(item['ref'])}* (the latest questions message): "
                                                       + r["say"])

    @staticmethod
    def _message_time(value):
        try:
            stamp = float(value)
            return stamp if 0 < stamp < float("inf") else 0
        except (TypeError, ValueError):
            return 0

    def _lead_keys(self, conversation, project, channel):
        """Where a lead's or an agent's text may have reached Jay that this reply could be about: the conversation, the
        Slack channel it is typed in, and the candidate project's own lead. CC-083: the project key applies on every
        path, not only Messages, since a project lead's post in its channel is newer than a plan shown in the DM."""
        return [conversation, f"slack:{channel}", project]

    def _lead_pending(self, conversation, project, channel, via):
        """CC-083: a lead's message is on its way to Slack and not yet acknowledged, so Jay may already see it while
        ccd cannot yet date it. A bare approval then cannot tell which decision he meant."""
        return any(self.lead_pending.get(k) for k in self._lead_keys(conversation, project, channel))

    @contextlib.contextmanager
    def _lead_mark(self, keys):
        """Marks text by a lead or an agent as in flight before it is posted, and stamps it afterwards whether or not
        Slack answered: the socket loop can read a decision while the post waits for Slack's acknowledgement, and a
        lost acknowledgement (post returns None, ccd stops, the task is cancelled) must leave the cutoff, never the gap."""
        keys = list(dict.fromkeys(keys))
        for k in keys:
            self.lead_pending[k] = self.lead_pending.get(k, 0) + 1
        self._pending_save()
        try:
            yield
        finally:
            for k in keys:
                self.lead_posts[k] = self.clock()
                self.lead_pending[k] -= 1
            self.store.put("notify:lead_posts", self.lead_posts)
            self._pending_save()

    def _cto_cid(self, cid):
        return bool(cid) and (cid == self._dm or self._ids.get(self.conf["cto_channel"]) == cid)

    def _pending_save(self):
        self.store.put("notify:lead_pending", sorted(k for k, v in self.lead_pending.items() if v))

    def _shown_for_bare(self, need, conversation, at, via, channel):
        project, key, gate = need["project"], need["ref"], need["gate"]
        if (self.client(project) or gate in SHIP_GATES or not self.allows(gate, project)
                or (gate in PLAN_GATES and project in NO_PLAN_REPLY)):
            return None
        chat = getattr(self.d, "chat", None)
        if self._lead_pending(conversation, project, channel, via):
            return None
        last_lead = max([(chat.last_lead_at(k) if chat is not None else None) or 0 for k in {conversation, project}]
                        + [self.lead_posts.get(k, 0) for k in self._lead_keys(conversation, project, channel)])
        digest = None
        if gate in PLAN_GATES:
            plan = self._plan(key)
            if not plan:
                return None
            digest = plan_digest(plan["plan"])
        shown = []
        for thread, item in self.threads.items():
            if (item.get("type") != "need" or item.get("kind") != "gate" or item.get("stale")
                    or (item.get("project"), item.get("ref"), item.get("gate")) != (project, key, gate)
                    or item.get("since") != need.get("since") or item.get("textHash") != _digest(need.get("text"))
                    or (gate in PLAN_GATES and item.get("planHash") != digest)):
                continue
            posted = self._message_time(item.get("at"))
            received_after = posted if via == "messages" else self._message_time(thread.rpartition(":")[2])
            # CC-083: an older approval or a newer lead prompt could refer to a different decision.
            started = self._message_time(item.get("started", posted))
            if posted and received_after and received_after < at and started > last_lead:
                shown.append((posted, item))
        return max(shown, key=lambda entry: entry[0])[1] if shown else None


    def _open_decisions(self, scope, needs):
        """CC-083: everything in this scope that still waits on Jay, as (kind, ref, detail) tuples: gates (hidden ones
        too), open questions, an open deploy plan DM, and anything of a kind this code does not know ("unknown:...").
        `needs` is the caller's list, so one read feeds both. Raises when a read fails: the caller then refuses."""
        def mine(project):
            return project == scope if scope != "cto" else not self.client(project)
        out = []
        for n in needs:
            if not mine(n.get("project")):
                continue
            kind = n.get("kind")
            if kind == "gate":
                out.append(("gate", n["ref"], n.get("gate")))
            elif kind == "questions":
                out.append(("questions", n["ref"], None))
            else:
                out.append((f"unknown:{kind}", n.get("ref"), None))
        for item in self.threads.values():
            kind = item.get("type")
            if kind in ("need", "ticket", "origin", "test", "release"):
                continue       # needs are read live above; ccd's own ticket, test and release-list posts decide nothing
            if kind != "deploy_go":
                out.append((f"unknown:{kind}", item.get("ref"), None))
            elif mine(item.get("project")) and not item.get("stale"):
                d = self._deploy(item["ref"])
                if d.get("plan") and plan_digest(d["plan"]) == item.get("planHash") and not d.get("goAt") \
                        and not d.get("result"):
                    out.append(("deploy_go", item["ref"], None))
        return out

    async def match_bare_approve(self, text, scope, *, at, via="slack", channel=None):
        match = BARE_APPROVE_RE.fullmatch(text)
        if not match:
            return None
        key = (match[1] or "").upper()
        at = self._message_time(at)
        needs = self.needs()
        shown_refs = {n["ref"] for n in needs if n.get("kind") == "gate"}
        pipeline = getattr(self.d, "pipeline", None)
        if pipeline is not None:
            # Questions replace a ticket's gate in Needs You. The hidden gate still makes a bare reply ambiguous.
            needs.extend(n for n in pipeline.needs(include_hidden_gates=True)
                         if n["kind"] == "gate" and n["ref"] not in shown_refs)
        gates = [n for n in needs if n.get("kind") == "gate" and
                 (n.get("project") == scope if scope != "cto" else not self.client(n.get("project")))]
        try:
            decisions = self._open_decisions(scope, needs)
            candidates = [(n, self._shown_for_bare(n, scope, at, via, channel) if n["ref"] in shown_refs else None)
                          for n in gates]
        except Exception:  # noqa: BLE001 — a read that fails is an unknown: nothing is recorded, Jay is asked
            decisions, candidates = None, [(n, None) for n in gates]
        relevant = [(n, item) for n, item in candidates if not key or n["ref"] == key]
        # Jay's decision (2026-12-13): a bare "approve" without a ticket key never closes anything; it only asks which
        # ticket. "approve KEY" names the decision: it must still be the decision Jay was shown (same gate, plan digest,
        # since and text), and a newer lead or agent message in the conversation still refuses it. A newer question on
        # another ticket does not. Replies in a decision's own thread still work as before.
        alone = bool(key)

        def label(n):
            ref, gate = n["ref"], n["gate"]
            title = None
            if not self.client(n["project"]):
                try:
                    title = " ".join((self.d.task_get(ref).get("title") or "").split())
                except Exception:  # noqa: BLE001 — a disappeared ticket cannot disclose its old title
                    pass
            line = f"{ref} · {gate}"
            return line + (f" · {esc(title) if via == 'slack' else title}" if title else "")

        if len(relevant) == 1 and relevant[0][1] and alone:
            need, item = relevant[0]
            ref, gate = need["ref"], need["gate"]
            result = await self.approve(ref, gate, item, via=via)
            return dict(result, say=f"{label(need)} — {result['say']}", project=need["project"], bare=True)

        available = {n["ref"] for n, item in candidates if item}
        lines = ["I couldn’t match that approval. Which decision did you mean?"]
        if not gates and decisions == []:
            lines = ["There are no open gates in this conversation’s scope."]
        for index, n in enumerate(gates, 1):
            ref = n["ref"]
            line = f"{index}. {label(n)}"
            if not self.client(n["project"]):
                link = self.link(n)
                if ref in available:
                    instruction = f"approve {ref} or use its decision thread"
                else:
                    instruction = "Open in CommandCenter"
                if link:
                    instruction += f" <{link}|Open ticket>" if via == "slack" else f" {link}"
                line += f" — {instruction}"
            lines.append(line)
        for kind, ref, _ in (decisions or []):
            if kind != "gate":
                # Never a title or a text: only what kind of decision waits and where to answer it.
                how = "answer in its thread" if kind in ("questions", "deploy_go") else "open in CommandCenter"
                lines.append(f"{len(lines)}. {esc(str(ref))} · {esc(kind)} — {how}")
        if decisions is None:
            lines.append("I could not read everything that is open, so I recorded nothing.")
        return {"did": "bare_approval_choice", "say": "\n".join(lines), "project": scope, "bare": True}

    def allows(self, gate, project=None):
        """Whether a Slack reply closes this gate now: fixed in code (SLACK_GATES), then Jay's replyScope. A blocker
        on an UNBLOCK_PROJECTS project is always cleared from Slack (Jay, 2026-11-26); a client project never is."""
        scope = self.settings["replyScope"]
        if gate == "failure" and project in UNBLOCK_PROJECTS and not self.client(project):
            return True
        return (gate in PLAN_GATES or (gate in LOW_RISK_GATES and scope in ("answers_low_risk", "all"))
                or (gate in SHIP_GATES and scope == "all"))

    def _same(self, key, gate, item):
        """Whether the gate this DM showed (same ticket, gate, reason and time) is still the one open now."""
        now = [n for n in self.needs() if n.get("kind") == "gate" and n.get("ref") == key and n.get("gate") == gate]
        return bool(item) and any(_digest(n.get("text")) == item.get("textHash") and n.get("since") == item.get("since")
                                  for n in now)

    async def unblock(self, key, op, reason, item):
        """Fix and continue ("rework") or Re-plan ("replan") on the blocker this DM showed, from Jay's Slack reply.
        With no words after "fix", the blocker's own recommended action (else its reason) is what Claude is told,
        as the blocked card's Fix and continue suggests."""
        link = self.link({"ref": key})
        if not self._same(key, "failure", item):
            return {"did": "unblock_stale",
                    "say": "This has changed since this message, so nothing was done." + (f" <{link}|Open it>" if link else "")}
        reason = " ".join(str(reason or "").split())
        if not reason:
            b = (self._work(key).get("blocked") or {})
            reason = " ".join(str(b.get("action") or b.get("reason") or "").split())
        if not reason:
            return {"did": "unblock_reason_needed",
                    "say": ("Say what to fix: reply *fix:* and what needs fixing." if op == "rework"
                            else "Say why: reply *replan:* and why it goes back to planning.")}
        try:
            r = await self.d.slack_unblock(key, op, reason[:300])
        except Exception as e:  # noqa: BLE001
            return {"did": "unblock_failed", "say": f"Could not do that: {esc(error_line(e))}"}
        said = ("Back to implementation: Claude fixes it in the same worktree and it returns to review on the new head."
                if op == "rework" else "Back to planning: Claude re-plans it.")
        return {"did": f"unblocked_{op}",
                "say": said + ("" if (r or {}).get("delivered", True) else " The task session was not running to hear it.")}

    async def approve(self, key, gate, item=None, *, via="slack"):
        link = self.link({"ref": key})
        project = (item or {}).get("project")
        if (not self.allows(gate, project) or (gate in PLAN_GATES and project in NO_PLAN_REPLY)
                or (via == "messages" and gate in SHIP_GATES)):
            return {"did": "approval_refused",
                    "say": "That one is approved in CommandCenter, not from Slack." + (f" <{link}|Open it>" if link else "")}
        # Only the gate that message showed: same ticket, gate, reason and time, and for a plan the same plan.
        # Anything else is refused.
        same = self._same(key, gate, item)
        if gate in PLAN_GATES and item and not item.get("planHash"):
            return {"did": "approval_refused",
                    "say": "This plan could not be shown here in full, so it is approved in CommandCenter only."
                    + (f" <{link}|Open it>" if link else "")}
        if same and gate in PLAN_GATES:
            p = self._plan(key)
            same = p is not None and bool(item.get("planHash")) and plan_digest(p["plan"]) == item["planHash"]
        if same and gate == "merge":
            same = bool(item.get("head")) and self._review(key).get("head") == item["head"]
        if not same:
            return {"did": "approval_stale",
                    "say": "This has changed since this message, so nothing was approved." + (f" <{link}|Open it>" if link else "")}
        try:
            if gate == "merge":
                # The Merge button's own path, for this one PR at the head the DM showed.
                m = await self.d.slack_merge(key, item["head"])
                # CC-116: a ticket in `errors` was dropped (scope edit, hand move) while the message was sent: the
                # lead was told to check it first, but Slack must not say "Merging" for it.
                errs = [e for e in m.get("errors") or [] if str(e.get("key")).upper() == str(key).upper()]
                if not m.get("merging") or errs:
                    why = "; ".join(esc(s.get("reason")) for s in m.get("skipped") or []) \
                        or "; ".join(esc(e.get("error")) for e in errs) or "it is no longer ready"
                    return {"did": "merge_skipped", "say": f"Not merged: {why}."}
                return {"did": "approved_merge", "say": "Merging: the lead merges this PR at that head and reports "
                                                       "in the ticket's thread."}
            # A plan: the daemon checks the hash again as it closes the gate, so a plan replaced after the check
            # above is not approved either.
            confirm = self.d.messages_confirm if via == "messages" else self.d.slack_confirm
            r = await (confirm(key, gate, plan_hash=item.get("planHash")) if gate in PLAN_GATES else confirm(key, gate))
        except Exception as e:  # noqa: BLE001
            return {"did": "approve_failed", "say": f"Could not approve: {esc(error_line(e))}"}
        said = {"failure": "Blocker cleared; the task resumes.", "ui": "UI accepted.",
                "plan": "Plan approved; implementation starts."}.get(gate, "Approved.")
        d = ((r or {}).get("work") or {}).get("deploy") or {}
        if gate == "deploy" and d.get("approvedAt") and not d.get("result"):
            said = ("Approved to prepare. The agent writes the deploy plan and it comes to you here as a new message; "
                    "nothing deploys until you reply *deploy* to that one.")
        elif gate == "deploy":
            said = "Release approved."
        return {"did": f"approved_{gate}",
                "say": said + ("" if (r or {}).get("delivered", True) else " The task session was not running to hear it.")}

    async def deploy_go(self, key, item):
        """Jay's "deploy" reply to a deploy plan DM: the go for exactly that plan (Daemon.slack_deploy checks it again
        in the transaction that records it)."""
        link = self.link({"ref": key})
        if not self.allows("deploy"):
            return {"did": "deploy_refused",
                    "say": "Deploys from Slack are off now: set Your Slack replies to Everything in CommandCenter, then "
                           "reply *deploy* here." + (f" <{link}|Open it>" if link else "")}
        if not item.get("planHash"):
            return {"did": "deploy_refused",
                    "say": "Nothing was deployed: this plan could not be shown here in full. Reply here to ask the "
                           "agent for a shorter one with no secrets in it."}
        d = self._deploy(key)
        if not d.get("plan") or plan_digest(d["plan"]) != item["planHash"] or d.get("goAt") or d.get("result"):
            return {"did": "deploy_stale",
                    "say": "This plan changed or was already handled, so nothing was deployed." + (f" <{link}|Open it>" if link else "")}
        try:
            r = await self.d.slack_deploy(key, item["planHash"])
        except Exception as e:  # noqa: BLE001
            return {"did": "deploy_failed", "say": f"Could not confirm: {esc(error_line(e))}"}
        return {"did": "deploy_confirmed",
                "say": "Deploying by this plan. The result comes in the ticket's thread."
                + ("" if (r or {}).get("delivered", True) else " The task session was not running to hear it: open "
                   "CommandCenter to start it.")}

    async def to_lead(self, conversation, text, ref):
        deliver = getattr(self.d, "deliver_to_lead", None)
        who = "the CTO" if conversation == "cto" else f"the {self.name(conversation)} lead"
        if deliver is None:
            return {"did": "lead_unavailable", "project": conversation,
                    "say": "Messages to leads arrive with the chat update. Open CommandCenter for now."}
        try:
            r = await deliver(conversation, text, via="slack", ref=ref, author="jay", verified_jay=True,
                              top_level=_TOP_LEVEL.get(), slack_verified=_SLACK_PROOF.get())
        except Exception as e:  # noqa: BLE001
            return {"did": "lead_failed", "project": conversation,
                    "say": f"Could not pass that on: {esc(error_line(e))}"}
        delivery = (r or {}).get("delivery")
        say = {"nudged": f"Sent to {who}.", "queued": (f"Not delivered yet: {who} is busy or has text in its input line. ccd tells it when its pane is free. "
                      "No reply in 15 minutes? Open its pane in Workspace."),
               "lead-offline": f"Saved, but {who} is not running. Open Messages in CommandCenter to start it.",
               "lead-paused": f"Saved. {self.name(conversation)} is paused, so {who} reads it when you resume it."}
        return {"did": f"lead_{delivery or 'sent'}", "project": conversation, "say": say.get(delivery, f"Sent to {who}."),
                "message_id": ((r or {}).get("message") or {}).get("id")}

    async def relay_reply(self, ev):
        """A lead answered a message: post it in the Slack thread it came from, or the project's channel."""
        data = ev.get("data") or {}
        chat = getattr(self.d, "chat", None)
        if chat is None:
            return
        try:
            msg = chat.get(data.get("messageId"))
        except Exception:  # noqa: BLE001
            return
        if not msg:
            return
        conv = msg.get("conversation") or data.get("conversation")
        reply_to = msg.get("replyTo")
        origin = self.threads.get(f"msg:{reply_to}") if reply_to is not None else None
        if origin is None:
            # Leads usually answer without --reply-to: thread it under Jay's latest Slack message to this
            # conversation from the last day, if there is one.
            recent = [v for k, v in self.threads.items() if k.startswith("msg:") and v.get("conversation") == conv
                      and (v.get("at") or 0) > self.clock() - 86400]
            origin = max(recent, key=lambda v: v.get("at") or 0) if recent else None
        from_ccd = msg.get("author") == "ccd"
        who = "CommandCenter" if from_ccd else "CTO" if conv == "cto" else f"{self.name(conv)} lead"
        files = [f for f in msg.get("files") or [] if isinstance(f, dict) and f.get("id")]
        upload = bool(files) and self.files_upload(conv)
        if self.client(conv):
            body = "replied. Client project: read it in CommandCenter."
        elif upload:
            body = esc(str(msg.get('text') or '')[:3000]) or f"sent {plural(len(files), 'file')}."
        else:
            body = esc(str(msg.get('text') or '')[:2800 if files else 3000])
            if files:
                body = f"{body}\n{self.file_list(files, conv)}" if body else self.file_list(files, conv)
        as_ = (who, CTO_ICON if conv == "cto" else LEAD_ICON)
        where = None
        if not origin:
            where = self.conf["cto_channel"] if conv == "cto" else self.conf["channels"][conv] \
                if self.conf["channels"].get(conv) and not self.client(conv) else "dm"
        keys, channel = [], None
        if not from_ccd:
            # A lookup that fails here can still succeed inside post() below, so the key must not depend on it (CC-083):
            # a post meant for the DM or #cto marks "cto" whether or not the channel id was found.
            channel = origin["channel"] if origin else None
            if channel is None:
                try:
                    channel = await (self.dm_id() if where == "dm" else self.channel_id(where))
                except SlackError:
                    channel = None
            keys = [conv] + ([f"slack:{channel}"] if channel else [])
            if (where in ("dm", self.conf["cto_channel"])) or self._cto_cid(channel):
                keys.append("cto")
        posted = None
        with (self._lead_mark(keys) if keys else contextlib.nullcontext()):
            if origin:
                cid, thread = origin["channel"], origin["ts"]
                posted = await self._reply(cid, thread, body, as_)
            else:
                thread = posted = await self.post(where, body, who=as_)
                cid = (await (self.dm_id() if where == "dm" else self.channel_id(where))) if posted else None
        if upload and posted:
            await self.upload_files(cid, thread, files, conv)

    def file_list(self, files, conv, failed=None):
        """Files that stay in CommandCenter, for Slack: one line each (name and size) and why they are not here.
        SamVision's and the CTO's get a count only: a file name can carry an address or an MLS number."""
        if conv in NO_SLACK_FILES:
            whose = "The CTO's" if conv == "cto" else self.name(conv)
            return (f"_:paperclip: {plural(len(files), 'file')} in CommandCenter → Messages. {whose} files and their "
                    "names never go to Slack._")
        lines = [f":paperclip: {esc(cut(str(f.get('name') or 'file'), 80))} · {size_text(f.get('size'))}" for f in files]
        if failed:
            why = ("Slack has not granted the bot files:write yet (docs/runbooks/slack-and-ntfy.md)"
                   if "missing_scope" in failed or "not_allowed_token_type" in failed
                   else "it looks like it holds a password, token or key" if SECRET_FILE in failed
                   else "the upload to Slack failed")
            lines.append(f"_In CommandCenter → Messages: {why}._")
        else:
            lines.append(f"_In CommandCenter → Messages. To get {self.name(conv)}'s files here, switch it on in "
                         "Settings → Slack and phone._")
        return "\n".join(lines)

    async def upload_files(self, cid, thread, files, conv):
        """Upload a lead's files into the thread its words went to. A file that does not upload is listed instead."""
        failed, reason = [], None
        for f in files:
            try:
                data = await self._call(self._lead_file, f["id"], conv)
                await self._call(self.slack().upload, cid, thread, str(f.get("name") or "file"), data)
            except Exception as e:  # noqa: BLE001 — a file that cannot go is listed; the words already went
                self._fail("slack file", e)
                failed.append(f)
                reason = reason or error_line(e)
                continue
            # What left the server, on the record: which conversation's file, its name, size and digest.
            self.d._event("notify", "notify.file_uploaded", f"{conv}: uploaded {cut(str(f.get('name')), 120)} to Slack",
                          data={"conversation": conv, "fileId": f["id"], "size": len(data), "sha256": f.get("sha256")})
        if failed:
            await self._reply(cid, thread, self.file_list(failed, conv, failed=reason))

    def _lead_file(self, fid, conv):
        """The bytes of a file the lead of `conv` sent in Messages, at most UPLOAD_MAX."""
        fd, row = self.d.chat.open(fid)
        with os.fdopen(fd, "rb") as fh:
            if row.get("conversation") != conv or row.get("side") != "lead" or row.get("messageId") is None:
                raise SlackError("not a file this lead sent")
            data = fh.read(UPLOAD_MAX + 1)
        if len(data) > UPLOAD_MAX:
            raise SlackError("file too large to upload")
        # Words to Slack go through redact(); a text file is checked the same way and stays here if it would change.
        # (Messages already refused one that matched onboarding.SECRET_RE when the lead sent it.)
        if str(row.get("mime") or "").startswith("text/") and redact(data.decode("utf-8", "replace"))[1]:
            raise SlackError(SECRET_FILE)
        return data

    # ----- loops -----

    async def tick(self):
        if self.settings["slack"] or self.settings["ntfy"]:
            try:
                await self.check_needs()
                if self.settings["slack"]:
                    await self.summaries()
                    await self.merge_list()
            except Exception as e:  # noqa: BLE001 — notifications never take ccd down
                self._fail("notify tick", e)
        if self.settings["releaseMail"]:
            # Its own guard and not under the Slack one: a failing Slack must not stop the digest, nor a failing
            # mail step the needs and summaries (CC-078). Sent whatever the quiet hours: Jay fixed the time (c10).
            try:
                await self.mail.run()
            except Exception as e:  # noqa: BLE001
                self._fail("release mail", type(e).__name__)

    async def tick_loop(self):
        while not self.d._stopping:
            await self.tick()
            await asyncio.sleep(self.TICK)

    async def event_loop(self):
        q = self.d.subscribe()
        try:
            while not self.d._stopping:
                ev = await q.get()
                if self.settings["slack"]:
                    try:
                        await self.on_event(ev)
                    except Exception as e:  # noqa: BLE001
                        self._fail("notify event", e)
        finally:
            self.d.unsubscribe(q)

    async def socket_loop(self, connect=None):
        """Socket Mode: an outbound WebSocket that Slack pushes Jay's messages into. Reconnects with backoff."""
        backoff = 2
        while not self.d._stopping:
            if not self.settings["slack"]:
                await asyncio.sleep(10)
                continue
            try:
                await self._socket_once(connect)
                backoff = 2
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self._fail("slack socket", e)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)

    async def _socket_once(self, connect=None):
        if connect is None:
            from websockets.asyncio.client import connect  # pinned in requirements.txt
        url = await self._call(self.slack().socket_url)
        if not self._ids:
            self._ids = await self._call(self.slack().channels)
        if self.conf["jay_member_id"]:
            await self.dm_id()
        # The flag is cleared inside the connection: "connected" never outlives the socket it describes.
        async with connect(url, max_size=2 ** 20, logger=QUIET_SOCKET_LOG) as ws:
            try:
                self._socket_open = True
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("envelope_id"):
                        await ws.send(json.dumps({"envelope_id": msg["envelope_id"]}))
                    if msg.get("type") == "disconnect":
                        return
                    if msg.get("type") == "events_api":
                        try:
                            await self.on_slack(msg.get("payload") or {})
                        except Exception as e:  # noqa: BLE001
                            self._fail("slack reply", e)
                    if not self.settings["slack"]:
                        return
            finally:
                self._socket_open = False

    def loops(self):
        return [self.tick_loop, self.event_loop, self.socket_loop]
