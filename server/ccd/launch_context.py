"""CC-128: the launch context scripts/go-live.sh leaves ccd right before it restarts it.

    python3 -I server/ccd/launch_context.py --file F --branch main --to <40-hex> --from <40-hex or empty> --web NAME \
        [--launch <32-hex>]

One small JSON file (0600, written atomically): which branch this release is, the commit it deploys, the commit that
was live, and the UI release name. ccd's auto-deploy policy (ccd/autodeploy.py) reads it once at startup. Without it
the release is ineligible for automatic records: the release journal line alone proves nothing, because a feature
branch can point at main's sha (CC-128, F3). The file is plain data a same-user process could also write; the policy
therefore also needs Jay's audited Go Live press (docs/SECURITY.md).

Stdlib only: go-live runs it with `python3 -I` from the live checkout. Exit 0 written, 1 refused (nothing written).
"""
import argparse
import json
import os
import re
import secrets
import stat
import sys
import time

SHA_RE = re.compile(r"[0-9a-f]{40}")
WEB_RE = re.compile(r"[A-Za-z0-9._-]{1,120}")
BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]{1,120}")
LAUNCH_RE = re.compile(r"[0-9a-f]{32}")      # the one-time launch ID ccd gave the coordinator for one Go Live press
MAX_BYTES = 4096


def build(branch, to, from_, web, now=None, launch=None):
    """The context dict, or ValueError when any field is not what go-live would pass. `launch` is the optional
    one-time launch ID of CC-128: it ties this release to one Go Live press (it is not a secret or a permission)."""
    if not isinstance(branch, str) or not BRANCH_RE.fullmatch(branch):
        raise ValueError("branch")
    if not isinstance(to, str) or not SHA_RE.fullmatch(to):
        raise ValueError("to")
    if from_ not in ("",) and not (isinstance(from_, str) and SHA_RE.fullmatch(from_)):
        raise ValueError("from")
    if not isinstance(web, str) or not WEB_RE.fullmatch(web):
        raise ValueError("web")
    ctx = {"v": 1, "branch": branch, "to": to, "from": from_, "web": web, "at": int(time.time() if now is None else now)}
    if launch is not None:
        if not isinstance(launch, str) or not LAUNCH_RE.fullmatch(launch):
            raise ValueError("launch")
        ctx["launch"] = launch
    return ctx


def write(path, ctx):
    """Atomic: a reader sees the old file or the whole new one, never half."""
    # A PID-derived name could already exist as a FIFO or a link, and a plain open would block on it or follow it
    # (CC-128 Codex review P1). A random name, created exclusively and never followed, can only be a new regular file.
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("launch context temp file is not a regular file")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(ctx, separators=(",", ":")))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read(path):
    """The context, or None for anything missing, oversized, not JSON, of another version or with a bad field."""
    try:
        # A FIFO or link left at this path must read as "no context", not block ccd's startup (Codex review of c615b11,
        # P1): open without following or waiting, and only read what is a regular file.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return None
        d = json.loads(raw.decode("utf-8"))
        if not isinstance(d, dict) or d.get("v") != 1 or isinstance(d.get("at"), bool) or not isinstance(d.get("at"), int):
            return None
        return {**build(d.get("branch"), d.get("to"), d.get("from"), d.get("web"), now=d["at"], launch=d.get("launch"))}
    except (OSError, ValueError, TypeError):
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(description="Write the go-live launch context for ccd.")
    ap.add_argument("--file", required=True)
    ap.add_argument("--branch", required=True)
    ap.add_argument("--to", required=True)
    ap.add_argument("--from", dest="from_sha", default="")
    ap.add_argument("--web", required=True)
    ap.add_argument("--launch", default=None)
    a = ap.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        write(a.file, build(a.branch, a.to, a.from_sha, a.web, launch=a.launch))
    except (ValueError, OSError) as e:
        print(f"launch context: refused: {type(e).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
