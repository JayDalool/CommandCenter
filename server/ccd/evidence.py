"""User-check proof (CC-104): files on this server that show the running change, bound to the PR head they were made on.

Jay (PR #154 review, answers 257 and 258): a user check rests on evidence files ccd opened itself, tied to the reviewed
head; a link or a name is not proof. A reviewer's sentence about what it saw is an observation, kept apart in
pipeline.py; it is never proof.

    <evidence_root>/<project>/<KEY>/<40-char head>/<file>

The root is private (0700, ccd's own user) and is prepared only by ccd's real startup and the isolated dev startup
(prepare_root); the CLI copies a reviewer's files in (copy_in) but never creates the root. ccd reopens every named file
itself: descriptor-relative, no-follow, regular files owned by ccd's user with one link, bounded in count and bytes, and
stat-compared before and after the read. What it records is bytes read and bound to a head, not who wrote them and not
a guarantee that a screenshot tells the truth (docs/SECURITY.md).

For a UI change the proof is a 1280 and a 375 CSS-pixel wide PNG (at device scale 1, 2 or 3). SamVision's rules forbid
images in its output (answer 258), so there the two views are text the reviewer writes, whose first line is the full
head and whose rest is made-up data or counts. Images are validated by framing, CRC, dimensions and a capped inflation
of the pixel data; nothing is decoded to pixels.
"""
import errno
import hashlib
import os
import re
import secrets
import stat
import struct
import zlib
from pathlib import Path

from .tasks import TaskError

MAX_FILES = 10
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 40 * 1024 * 1024
MAX_CHUNKS = 4096                       # PNG chunks per file (review 2: a cap on framing work)
MAX_INFLATE_FILE = 64 * 1024 * 1024     # decompressed pixel bytes per file ...
MAX_INFLATE_CHECK = 128 * 1024 * 1024   # ... and per user check
MAX_DIMENSION = 20000
MAX_TEXT_BYTES = 256 * 1024
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{0,9}-[0-9]{1,6}$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
VIEWS = {"desktop": 1280, "phone": 375}     # docs/flow/seats/user-reviewer.md
SCALES = (1, 2, 3)                          # deviceScaleFactor 2 makes a 1280 view 2560 pixels wide
PNG_SIG = b"\x89PNG\r\n\x1a\n"
TEXT_PROJECTS = ("samvision",)              # answer 258: text views instead of images, no image in the root at all
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRECTORY = getattr(os, "O_DIRECTORY", 0)
# colour type -> allowed bit depths, and samples per pixel (PNG spec, 11.2.2)
PNG_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
PNG_SAMPLES = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def _refuse(msg, code=None, label=""):
    e = TaskError(409, msg)
    # CC-171: open_proofs runs before ccd knows whether the change has a screen; user_check uses the code to pick
    # the wording for one that has none.
    e.code = code
    e.label = label
    raise e


def no_screen_text(code, key, head, label=""):
    """CC-171: the refusal wording for a change with no screen, which must not mention PNGs or desktop/phone views."""
    if code == "no_proof":
        return (f"pass needs proof files in {key}'s evidence folder for {head[:7]}: --proof PATH "
                f"(one plain text file saying what you ran and saw at this head)")
    return f"{label}: this change has no screen, so pass the file without a view: --proof PATH"


def _own_private_dir(fd, label):
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        _refuse(f"{label} is not a folder")
    if st.st_uid != os.getuid():
        _refuse(f"{label} is not owned by ccd's user")
    return st


def prepare_root(root):
    """Make the evidence root: private (0700), ccd's own, never a link. Called by ccd's real startup and the dev
    startup only. Raises RuntimeError rather than serving with a root another user could read or replace."""
    p = Path(root)
    try:
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(p, os.O_RDONLY | DIRECTORY | NOFOLLOW)
    except OSError as e:
        raise RuntimeError(f"evidence root {p} cannot be prepared: {e.strerror or e}") from None
    try:
        st = os.fstat(fd)
        if st.st_uid != os.getuid():
            raise RuntimeError(f"evidence root {p} is not owned by ccd's user")
        if st.st_mode & 0o077:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return p


def parse(raw):
    """[(view or None, name)] from refs like "desktop=after.png", "out.txt" or {view, ref}. Names only: a path, a
    link or a duplicate is refused (the CLI sends the plain name of the file it copied in)."""
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list) or len(raw) > MAX_FILES:
        raise TaskError(400, f"proof is a list of at most {MAX_FILES} files")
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
            raise TaskError(400, "a link is not proof: ccd cannot open it or tie it to the head; pass the file "
                                 "with --proof PATH")
        if not NAME_RE.match(ref):
            raise TaskError(400, f"proof {ref[:40]!r} must be a plain file name in the head's evidence folder")
        if any(r == ref for _, r in out):
            raise TaskError(400, f"proof {ref} is named twice")
        if view and any(v == view for v, _ in out):
            raise TaskError(400, f"two proof files claim the {view} view")
        out.append((view, ref))
    return out


# ---------- file formats ----------

def _png(data, label, want_width, inflate_left):
    """Validate a PNG's framing, CRCs, header, dimensions and (capped) pixel-data inflation. Returns
    (width, height, inflated_bytes). Nothing is decoded to pixels."""
    if len(data) < 45 or data[:8] != PNG_SIG:
        _refuse(f"{label} is not a PNG")
    pos, n, seen_idat, ended = 8, 0, False, False
    width = height = 0
    inflated = 0
    d = zlib.decompressobj()
    expect = None
    first = True
    while pos < len(data):
        n += 1
        if n > MAX_CHUNKS:
            _refuse(f"{label} has more than {MAX_CHUNKS} PNG chunks")
        if pos + 12 > len(data):
            _refuse(f"{label} is a truncated PNG")
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        if length > 0x7FFFFFFF or pos + 12 + length > len(data):
            _refuse(f"{label} is a truncated PNG")
        body = data[pos + 8:pos + 8 + length]
        crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
        if zlib.crc32(ctype + body) & 0xFFFFFFFF != crc:
            _refuse(f"{label} has a bad PNG checksum")
        if first and ctype != b"IHDR":
            _refuse(f"{label} does not start with a PNG header")
        if ended:
            _refuse(f"{label} has data after the PNG's end")
        if ctype == b"IHDR":
            if not first or length != 13:
                _refuse(f"{label} has a bad PNG header")
            width, height, depth, color, comp, filt, lace = struct.unpack(">IIBBBBB", body)
            if not (0 < width <= MAX_DIMENSION and 0 < height <= MAX_DIMENSION) or comp or filt or lace not in (0, 1) \
                    or depth not in PNG_DEPTHS.get(color, ()):
                _refuse(f"{label} has an unsupported or oversized PNG header")
            if lace == 0:
                row = (width * PNG_SAMPLES[color] * depth + 7) // 8
                expect = height * (row + 1)
                if expect > min(MAX_INFLATE_FILE, inflate_left):
                    _refuse(f"{label} would inflate past the {MAX_INFLATE_FILE // (1024 * 1024)} MiB limit")
            if want_width is not None and width not in {want_width * s for s in SCALES}:
                _refuse(f"{label} is {width} px wide; expected {want_width} (or {want_width * 2} / {want_width * 3} "
                        f"at device scale 2 / 3)")
        elif ctype == b"IDAT":
            seen_idat = True
            if d.eof:
                _refuse(f"{label} has pixel data after its end")
            cap = min(MAX_INFLATE_FILE, inflate_left)
            try:
                chunk = d.decompress(body, cap - inflated + 1)
            except zlib.error:
                _refuse(f"{label} has corrupt PNG pixel data")
            inflated += len(chunk)
            if inflated > cap:
                _refuse(f"{label} inflates past the {cap // (1024 * 1024)} MiB limit")
        elif ctype == b"IEND":
            if length:
                _refuse(f"{label} has a bad PNG end")
            ended = True
        elif not (ctype[0] & 0x20) and ctype not in (b"PLTE",):
            _refuse(f"{label} has an unknown critical PNG chunk")
        first = False
        pos += 12 + length
    if not (ended and seen_idat and d.eof):
        _refuse(f"{label} is an incomplete PNG")
    if expect is not None and inflated != expect:
        _refuse(f"{label}'s pixel data does not match its size")
    return width, height, inflated


def _text_view(data, label, head):
    """A SamVision text view: UTF-8, first line the full head, then made-up counts or data. Never an image."""
    if data[:8] == PNG_SIG or data[:3] == b"\xff\xd8\xff":
        _refuse(f"{label}: SamVision proof is text the reviewer writes, never an image")
    if len(data) > MAX_TEXT_BYTES:
        _refuse(f"{label} is larger than {MAX_TEXT_BYTES // 1024} KB")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        _refuse(f"{label} is not UTF-8 text")
    first, _, rest = text.partition("\n")
    if first.strip() != head:
        _refuse(f"{label} must start with the full head {head} on its first line")
    if len(rest.strip()) < 20:
        _refuse(f"{label} has nothing after the head line; write what the view showed (made-up data or counts)")
    return text


def _classify(data, label, view, project, head, inflate_left):
    """(kind, extra) for one file's bytes, or a refusal. General files may be PNG or text; JPEG and anything
    else is unsupported; blank data is refused. A named view has to be what it claims."""
    if not data.strip(b"\x00 \t\r\n"):
        _refuse(f"{label} is blank")
    if data[:3] == b"\xff\xd8\xff":
        _refuse(f"{label} is a JPEG; proof images are PNG")
    text_only = project in TEXT_PROJECTS
    if data[:8] == PNG_SIG:
        if text_only:
            _refuse(f"{label}: {project} proof is text the reviewer writes, never an image")
        w, h, inflated = _png(data, label, VIEWS.get(view), inflate_left)
        return "screenshot", {"width": w, "height": h}, inflated
    if view and not text_only:
        _refuse(f"{label} is not a PNG screenshot; a {view} view is a {VIEWS[view]} px wide PNG",
                "view_not_png", label)
    if b"\x00" in data:
        _refuse(f"{label} is a format ccd does not accept as proof (PNG or UTF-8 text only)")
    if view:
        _text_view(data, label, head)
        return "file", {"text": True}, 0
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        _refuse(f"{label} is a format ccd does not accept as proof (PNG or UTF-8 text only)")
    return "file", {}, 0


# ---------- the reader ----------

def _open_dir(parent_fd, name, label):
    try:
        fd = os.open(name, os.O_RDONLY | DIRECTORY | NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError:
        _refuse(f"no evidence folder {label}")
    except OSError:
        _refuse(f"evidence folder {label} cannot be opened (a link or not a folder)")
    try:
        _own_private_dir(fd, label)
    except TaskError:
        os.close(fd)
        raise
    return fd


def _read_file(dir_fd, ref, key, head, budget):
    """(data, size) of one proof file, refusing anything that is not a plain private file; stat compared around the
    read so a file changed while it was read is refused."""
    try:
        fd = os.open(ref, os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
    except FileNotFoundError:
        _refuse(f"proof {ref} does not exist in {key}'s evidence folder for head {head[:7]}")
    except OSError as e:
        _refuse(f"proof {ref} cannot be opened ({'a link' if e.errno in (errno.ELOOP, errno.EMLINK) else 'not a file'})")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            _refuse(f"proof {ref} is not a regular file")
        if st.st_uid != os.getuid():
            _refuse(f"proof {ref} is not owned by ccd's user")
        if st.st_nlink != 1:
            _refuse(f"proof {ref} has more than one link")
        if st.st_size == 0:
            _refuse(f"proof {ref} is empty")
        if st.st_size > MAX_FILE_BYTES:
            _refuse(f"proof {ref} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
        if st.st_size > budget:
            _refuse(f"the proof files together are larger than {MAX_TOTAL_BYTES // (1024 * 1024)} MB")
        chunks, got = [], 0
        while True:
            c = os.read(fd, 1024 * 1024)
            if not c:
                break
            got += len(c)
            if got > MAX_FILE_BYTES:
                _refuse(f"proof {ref} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
            chunks.append(c)
        after = os.fstat(fd)
        same = (st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev, st.st_nlink)
        if (after.st_size, after.st_mtime_ns, after.st_ino, after.st_dev, after.st_nlink) != same or got != st.st_size:
            _refuse(f"proof {ref} changed while ccd read it")
        return b"".join(chunks), st.st_size
    finally:
        os.close(fd)


def open_proofs(root, project, key, head, refs):
    """Open and validate each named file for this ticket and head: [{ref, kind, view, bytes, sha256, ...}]. Only one
    file's bytes are in memory at a time. Raises TaskError (409) for anything unusable; reads, never writes."""
    if not root:
        _refuse("ccd has no evidence folder (config evidence_root); a user check cannot pass without proof")
    if not SHA_RE.fullmatch(str(head or "")):
        _refuse("proof is bound to the full 40-character head")
    if not refs:
        _refuse(f"pass needs proof files in {key}'s evidence folder for {head[:7]} (--proof [desktop=|phone=]PATH)",
                "no_proof")
    if len(refs) > MAX_FILES:
        _refuse(f"at most {MAX_FILES} proof files")
    try:
        rfd = os.open(str(root), os.O_RDONLY | DIRECTORY | NOFOLLOW)
    except OSError:
        _refuse("ccd's evidence folder is missing or not a real folder")
    fds = [rfd]
    try:
        st = _own_private_dir(rfd, "ccd's evidence folder")
        if st.st_mode & 0o077:
            _refuse("ccd's evidence folder is not private (0700)")
        cur = rfd
        for name in (project, key, head):
            cur = _open_dir(cur, name, f"{name} for {key} at {head[:7]}")
            fds.append(cur)
        items, total, inflated_total, seen = [], 0, 0, {}
        for view, ref in refs:
            data, size = _read_file(cur, ref, key, head, MAX_TOTAL_BYTES - total)
            total += size
            kind, extra, inflated = _classify(data, f"proof {ref}", view, project, head,
                                              MAX_INFLATE_CHECK - inflated_total)
            inflated_total += inflated
            digest = hashlib.sha256(data).hexdigest()
            del data
            if digest in seen:
                _refuse(f"proof {ref} is the same file as {seen[digest]}")
            seen[digest] = ref
            items.append({"ref": ref, "kind": kind, "view": view, "bytes": size, "sha256": digest, **extra})
        return items
    finally:
        for fd in reversed(fds):
            os.close(fd)


def require_views(items, ui, project=None):
    """The head-bound requirement for a UI change: a desktop and a phone view that are two different files."""
    if not ui:
        return
    views = {i.get("view"): i for i in items if i.get("view")}
    if set(views) != set(VIEWS) or views["desktop"]["sha256"] == views["phone"]["sha256"]:
        how = ("two text views you write (--proof desktop=FILE --proof phone=FILE)" if project in TEXT_PROJECTS else
               "a desktop 1280 and a phone 375 wide PNG (--proof desktop=FILE --proof phone=FILE)")
        _refuse(f"a UI change needs {how}, two different files, at this head")


# ---------- the CLI side: copy a reviewer's file in ----------

def copy_in(root, project, key, head, view, source, created=None):
    """Copy one caller file into root/project/KEY/head/ without ever creating the root; return the name for --proof.
    The source must be a regular file (no link, FIFO or folder) within the size cap; identical bytes already there
    are fine, different bytes under the same name are refused. A temp name is written exclusively and linked into
    place only when complete, so ccd never sees a half-written proof. CC-181: when `created` is a list, a file this
    call newly linked into place is appended to it as (name, sha256), an identical one already there is not, so a
    caller can undo exactly its own copy (see discard)."""
    if not SHA_RE.fullmatch(str(head or "")):
        raise ValueError("--head must be the full 40-character commit SHA")
    # The key and project become folder names under the root: a slash or ".." would walk out of it (CC-104 review 1).
    if not KEY_RE.match(str(key or "")) or not NAME_RE.match(str(project or "")) or ".." in str(project):
        raise ValueError("the ticket key must look like CC-123 and the project must be a plain name")
    name = os.path.basename(str(source))
    if not NAME_RE.match(name):
        raise ValueError(f"{name[:40]!r} cannot be a proof name: letters, digits, dot, dash and underscore only")
    try:
        sfd = os.open(str(source), os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        raise ValueError(f"proof file {source} does not exist") from None
    except OSError:
        raise ValueError(f"proof file {source} cannot be opened (a link or not a file)") from None
    fds = []
    tmp = None
    try:
        st = os.fstat(sfd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"proof file {source} is not a regular file")
        if not 0 < st.st_size <= MAX_FILE_BYTES:
            raise ValueError(f"proof file {source} must be between 1 byte and {MAX_FILE_BYTES // (1024 * 1024)} MB")
        try:
            cur = os.open(str(root), os.O_RDONLY | DIRECTORY | NOFOLLOW)
        except OSError:
            raise ValueError("ccd's evidence folder does not exist or is not a real folder; ccd prepares it at "
                             "startup (this command never creates it)") from None
        fds.append(cur)
        rst = os.fstat(cur)
        if rst.st_uid != os.getuid() or rst.st_mode & 0o077:
            raise ValueError("ccd's evidence folder is not private to your user (0700)")
        for part in (project, key, head):
            try:
                os.mkdir(part, 0o700, dir_fd=cur)
            except FileExistsError:
                pass
            try:
                cur = os.open(part, os.O_RDONLY | DIRECTORY | NOFOLLOW, dir_fd=cur)
            except OSError:
                raise ValueError(f"evidence folder {part} is a link or not a folder") from None
            fds.append(cur)
        digest = hashlib.sha256()
        tmp = f".tmp-{secrets.token_hex(8)}"
        dfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600, dir_fd=cur)
        try:
            got = 0
            while True:
                c = os.read(sfd, 1024 * 1024)
                if not c:
                    break
                got += len(c)
                if got > MAX_FILE_BYTES:
                    raise ValueError(f"proof file {source} grew past {MAX_FILE_BYTES // (1024 * 1024)} MB")
                digest.update(c)
                os.write(dfd, c)
            os.fsync(dfd)
        finally:
            os.close(dfd)
        try:
            os.link(tmp, name, src_dir_fd=cur, dst_dir_fd=cur, follow_symlinks=False)
            if created is not None:
                created.append((name, digest.hexdigest()))
        except FileExistsError:
            same = _same_bytes(cur, name, digest.hexdigest())
            if not same:
                # CC-181: name the stored file in full so the leftover can be found; no rename workaround.
                raise ValueError(f"{os.path.join(str(root), project, key, head, name)} already holds different "
                                 f"bytes for this head; if no recorded user check names it (pipeline_cli work "
                                 f"KEY, evidence), remove it and run the check again") from None
        return name
    finally:
        if tmp and fds:
            try:
                os.unlink(tmp, dir_fd=fds[-1])
            except OSError:
                pass
        for fd in reversed(fds):
            os.close(fd)
        os.close(sfd)


def discard(root, project, key, head, name, sha256):
    """CC-181: undo one copy_in. Removes root/project/KEY/head/name only if it is a regular file of this user with a
    single link whose bytes still hash to `sha256` (what this run wrote); anything else stays. Never creates the root
    or a folder. Best effort: any OSError means keep. Returns True if the file was removed."""
    fds = []
    try:
        cur = os.open(str(root), os.O_RDONLY | DIRECTORY | NOFOLLOW)
        fds.append(cur)
        for part in (project, key, head):
            cur = os.open(part, os.O_RDONLY | DIRECTORY | NOFOLLOW, dir_fd=cur)
            fds.append(cur)
        fd = os.open(name, os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=cur)
        try:
            st = os.fstat(fd)
        finally:
            os.close(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            return False
        if not _same_bytes(cur, name, sha256):
            return False
        os.unlink(name, dir_fd=cur)
        return True
    except OSError:
        return False
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _same_bytes(dir_fd, name, want):
    try:
        fd = os.open(name, os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
            return False
        h = hashlib.sha256()
        while True:
            c = os.read(fd, 1024 * 1024)
            if not c:
                break
            h.update(c)
        return h.hexdigest() == want
    finally:
        os.close(fd)
