"""User-check proof: files on this server that show the running change, bound to the PR head they were made on.

Jay, PR #154 review (2026-11-29): a user check must rest on "evidence artifacts that exist and are tied to the
reviewed head", with distinct desktop and phone screenshots of known size for UI work, and observations kept apart
from proof. So a proof is never a name the reviewer typed: ccd opens the file itself, in the folder for that exact
head, and records what it found (size, sha256, image dimensions). A reviewer's sentence about what it saw is an
observation (the criterion's `seen`); it is stored, but it is never proof.

    <evidence_root>/<project>/<KEY>/<40-char head>/<file>

The reviewer saves its screenshots and captured output there, then names each file with `--proof`. A file in another
head's folder, a symlink, an empty or oversized file, or a name with a path in it is refused. A UI screenshot named
`desktop=` must be 1280 CSS pixels wide and `phone=` 375 (at device scale 1, 2 or 3), as the seat page says.
"""
import hashlib
import os
import re
import stat
import struct
from pathlib import Path

from .tasks import TaskError

MAX_BYTES = 20 * 1024 * 1024
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
VIEWS = {"desktop": 1280, "phone": 375}     # docs/flow/seats/user-reviewer.md: 1280 and 375 wide
SCALES = (1, 2, 3)                          # a screenshot taken at deviceScaleFactor 2 is 2560 / 750 pixels wide


def folder(root, project, key, head):
    return Path(root) / project / key / head


def parse(raw):
    """[(view or None, name)] from refs like "desktop=after.png", "out.txt" or {view, ref}."""
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list) or len(raw) > 20:
        raise TaskError(400, "proof must be a list of at most 20 file names")
    out = []
    for x in raw:
        if isinstance(x, dict):
            view, ref = x.get("view"), x.get("ref")
        else:
            view, sep, ref = str(x).partition("=")
            if not sep:
                view, ref = None, view
        view = (view or "").strip() or None
        ref = str(ref or "").strip()
        if view is not None and view not in VIEWS:
            raise TaskError(400, f"a proof view is {' or '.join(VIEWS)} (desktop=FILE, phone=FILE)")
        if not ref:
            continue
        if ref.lower().startswith(("http://", "https://")):
            raise TaskError(400, "a link is not proof: ccd cannot open it or tie it to the head; save the "
                                 "screenshot or output in the head's evidence folder and name the file")
        if not NAME_RE.match(ref):
            raise TaskError(400, f"proof {ref[:40]!r} must be a plain file name in the head's evidence folder")
        if (view, ref) not in out:
            out.append((view, ref))
    return out


def image_size(data):
    """(width, height) of a PNG or JPEG, else None. Only the header is read; nothing is decoded."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                return None
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            length = struct.unpack(">H", data[i + 2:i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return w, h
            i += 2 + length
    return None


def inspect(root, project, key, head, view, ref):
    """Open one proof file for this ticket and head; return what ccd saw, or refuse."""
    if not root:
        raise TaskError(409, "ccd has no evidence folder (config evidence_root); a user check cannot pass without one")
    base = Path(root)
    where = folder(root, project, key, head)
    # Every folder below the root must be a real folder, so a link cannot point this head at another head's files.
    part = base
    for name in (project, key, head):
        part = part / name
        try:
            st = os.lstat(part)
        except FileNotFoundError:
            raise TaskError(409, f"no evidence folder for {key} at {head[:7]}: save proof in "
                                 f"{where}/ first") from None
        if not stat.S_ISDIR(st.st_mode):
            raise TaskError(409, f"{part} is not a folder")
    path = where / ref
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        raise TaskError(409, f"proof {ref} does not exist in {key}'s folder for head {head[:7]}") from None
    except OSError:
        raise TaskError(409, f"proof {ref} cannot be opened (a link or not a file)") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TaskError(409, f"proof {ref} is not a regular file")
        if st.st_size == 0:
            raise TaskError(409, f"proof {ref} is empty")
        if st.st_size > MAX_BYTES:
            raise TaskError(409, f"proof {ref} is larger than {MAX_BYTES // (1024 * 1024)} MB")
        with os.fdopen(fd, "rb") as f:
            fd = None
            data = f.read(MAX_BYTES + 1)
    finally:
        if fd is not None:
            os.close(fd)
    size = image_size(data)
    item = {"ref": ref, "kind": "screenshot" if size else "file", "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "view": view}
    if size:
        item.update(width=size[0], height=size[1])
    if view:
        want = VIEWS[view]
        if not size:
            raise TaskError(409, f"{view} proof {ref} is not a PNG or JPEG screenshot")
        if size[0] not in {want * s for s in SCALES}:
            raise TaskError(409, f"{view} proof {ref} is {size[0]} px wide; a {view} screenshot is {want} wide "
                                 f"(or {want * 2} / {want * 3} at device scale 2 / 3)")
    return item
