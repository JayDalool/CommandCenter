"""python -m ccd — run the daemon on 127.0.0.1:7777.

The bind address is fixed in code (owner decision 6). There is no flag or
environment variable that makes ccd listen anywhere but loopback.
"""
import asyncio
import contextlib
import hmac
import json
import logging
import logging.handlers
import os
import re
import sys

import uvicorn

from . import (__version__, attachments, chat, config, evidence, files, gitops, hq, nightshift, notify, pty, records,
               search, security, uitests)
from .api import create_app
from .daemon import Daemon
from .herdr import Herdr
from .store import Store
from .tasks import TaskStore


class _JsonLines(logging.Formatter):
    def format(self, record):
        msg = record.getMessage()
        try:
            body = json.loads(msg)
            if not isinstance(body, dict):
                body = {"msg": msg}
        except (json.JSONDecodeError, TypeError):
            body = {"msg": msg}
        body.update(level=record.levelname, logger=record.name,
                    at=self.formatTime(record, "%Y-%m-%dT%H:%M:%S"))
        if record.exc_info:
            body["exc"] = self.formatException(record.exc_info)[-2000:]
        return json.dumps(body)


class _RedactTokens(logging.Filter):
    """uvicorn logs each WebSocket path with its query string, and a browser's
    token arrives as ?token=. Scrub it before anything reaches the file."""
    _pat = re.compile(r"(token=)[^&\s\"']+")

    def filter(self, record):
        msg = record.getMessage()
        clean = self._pat.sub(r"\1[redacted]", msg)
        if clean != msg:
            record.msg, record.args = clean, ()
        return True


def setup_logging():
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(config.STATE_DIR / "ccd.log", maxBytes=10 * 1024 * 1024,
                                                   backupCount=3)
    handler.setFormatter(_JsonLines())
    handler.addFilter(_RedactTokens())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    # uvicorn's access log would record query strings, and the WS token can be one.
    logging.getLogger("uvicorn.access").disabled = True


async def _expire_ptys(ptys):
    while True:
        await asyncio.sleep(300)
        try:
            await ptys.expire_idle()
        except Exception as e:  # noqa: BLE001 — housekeeping must never take ccd down
            logging.getLogger("ccd").warning(json.dumps({"msg": "pty expiry failed", "error": repr(e)[:200]}))


def build(cfg=None):
    cfg = cfg or config.load()
    store = Store(config.STATE_DIR / "ccd.db")
    config.DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    tasks = TaskStore(config.DATA_DIR / "tasks.db", config.task_projects(cfg))
    if cfg.get("evidence_root"):
        evidence.prepare_root(cfg["evidence_root"])    # CC-104: private proof root, made here and nowhere else
    daemon = Daemon(cfg, store, Herdr(config.HERDR_SOCKET), tasks=tasks)
    token = security.load_or_create_token(config.TOKEN_PATH)
    # Workspace: registered roots only; attachments outside every repository;
    # a second credential (developer.token, 0600) for anything that writes.
    upload_max = int(cfg.get("upload_max_mb") or 50) * 1024 * 1024
    daemon.files = files.Roots(upload_max=upload_max)
    daemon.attachments = attachments.Attachments(config.DATA_DIR / "attachments.db", config.ATTACH_DIR, upload_max)
    daemon.chat = chat.Chat(config.DATA_DIR / "chat.db", config.CHAT_FILES_DIR,
                            int(cfg.get("chat_file_max_mb") or 20) * 1024 * 1024)
    daemon.hq = hq.HqStore(config.DATA_DIR / "hq.db", config.LOGO_DIR)   # milestones and project logos
    dev_secret = security.load_or_create_token(config.DEV_TOKEN_PATH)
    if hmac.compare_digest(dev_secret, token):
        sys.exit("developer.token must differ from ccd.token")
    # Unlocks survive a restart (contract §6): only HMACs of session ids reach this 0600 file.
    daemon.dev_gate = security.DeveloperGate(dev_secret, path=config.DATA_DIR / "developer-sessions.json")
    daemon.autodeploy_at_start = True   # CC-128: only the real ccd reads the release journal and launch context
    daemon.dev_token_hint = str(config.DEV_TOKEN_PATH).replace(str(os.path.expanduser("~")), "~", 1)
    daemon.secret_values = (token, dev_secret)
    daemon.launcher_dir = config.LAUNCHER_DIR
    daemon.search = search.Search(daemon.files)
    daemon.scm = gitops.SourceControl(daemon.files)
    daemon.ptys = pty.PtyManager(audit=lambda kind, text, data: daemon._event("pty", kind, text, data=data),
                                 own_scope=True, task=daemon.task_cwd)
    daemon.records_dir = records.RECORDS_DIR
    daemon.night = nightshift.NightShift(nightshift.NIGHT_DIR)
    daemon.uitests = uitests.UiTests(uitests.UI_TEST_DIR)
    daemon.notifier = notify.Notifier(daemon, cfg)   # Slack and ntfy: both off until Jay switches them on

    @contextlib.asynccontextmanager
    async def lifespan(app):
        daemon.start()
        expiry = asyncio.create_task(_expire_ptys(daemon.ptys))
        logging.getLogger("ccd").info(json.dumps({"msg": "started", "version": __version__, "pid": os.getpid(),
                                                  "bind": f"{config.HOST}:{config.PORT}"}))
        try:
            yield
        finally:
            expiry.cancel()
            await daemon.ptys.close_all()  # terminals end with ccd; herdr's Claude panes are untouched
            await daemon.stop()
            store.close()
            tasks.close()
            daemon.attachments.close()
            daemon.chat.close()
            daemon.hq.close()
            logging.getLogger("ccd").info(json.dumps({"msg": "stopped"}))

    guarded, _ = create_app(daemon, token, config.PORT, lifespan=lifespan)
    return guarded, daemon


def main():
    if config.HOST != "127.0.0.1":  # belt and braces: refuse to run if someone edits HOST
        sys.exit("ccd binds 127.0.0.1 only")
    setup_logging()
    app, _ = build()
    server = uvicorn.Server(uvicorn.Config(
        app, host=config.HOST, port=config.PORT, log_config=None, access_log=False, server_header=False,
        proxy_headers=False, ws="websockets", lifespan="on", timeout_graceful_shutdown=3))
    asyncio.run(server.serve())


if __name__ == "__main__":
    main()
