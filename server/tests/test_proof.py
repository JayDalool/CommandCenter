"""CC-104: user-check proof. ccd opens evidence files itself, bound to the reviewed head (c1); a UI change needs a
desktop and a phone view (c7); observations are kept apart and each criterion needs its own (c3); a ticket in flight at
the upgrade with a pass recorded before proof is held at the guards and nothing is demoted (c8). Synthetic files only."""
import io
import json
import os
import stat
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from ccd import evidence, flow, pipeline, pipeline_cli, sources
from ccd.tasks import TaskError
from tests.helpers import make_proof, png_bytes, put_proof, seen_marks
from tests.test_flow import HEAD, HEAD2, Base

SV = "samvision"


def chunk(t, b, crc=None):
    return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xFFFFFFFF if crc is None else crc)


def ihdr(w, h, depth=8, color=2):
    return chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, depth, color, 0, 0, 0))


class Root(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ev-")
        self.key = "SV-9"

    def put(self, name, data, head=HEAD):
        return put_proof(self.root, SV, self.key, head, name, data)

    def open(self, refs, head=HEAD, project=SV):
        return evidence.open_proofs(self.root, project, self.key, head, evidence.parse(refs))

    def refused(self, refs, text, head=HEAD, project=SV):
        with self.assertRaises(TaskError) as e:
            self.open(refs, head, project)
        self.assertEqual(e.exception.status, 409)
        self.assertIn(text, e.exception.message)


class Reader(Root):
    """c1: the descriptor-relative reader."""

    def test_a_text_view_and_a_general_file_are_read_and_hashed(self):
        self.put("out.txt", b"3 rows exported\n")
        self.put("d.txt", f"{HEAD}\ndesktop: 3 rows, 2 filters, made-up counts\n".encode())
        items = self.open(["out.txt", "desktop=d.txt"])
        self.assertEqual([(i["ref"], i["view"], i["kind"]) for i in items],
                         [("out.txt", None, "file"), ("d.txt", "desktop", "file")])
        import hashlib
        self.assertEqual(items[0]["sha256"], hashlib.sha256(b"3 rows exported\n").hexdigest())
        self.assertEqual(items[0]["bytes"], 16)

    def test_nothing_named_nothing_opened_and_no_root_no_proof(self):
        self.refused([], "pass needs proof files")
        with self.assertRaises(TaskError):
            evidence.open_proofs(None, SV, self.key, HEAD, [("desktop", "a")])
        self.assertIn("missing", self._msg(lambda: evidence.open_proofs(self.root + "-nope", SV, self.key, HEAD,
                                                                        [(None, "a.txt")])))

    def _msg(self, fn):
        with self.assertRaises(TaskError) as e:
            fn()
        return e.exception.message

    def test_a_missing_file_a_missing_head_folder_and_a_short_head(self):
        self.put("a.txt", b"output made up\n")
        self.refused(["b.txt"], "does not exist")
        self.refused(["a.txt"], "no evidence folder", head=HEAD2)
        self.assertIn("40-character", self._msg(lambda: evidence.open_proofs(self.root, SV, self.key, HEAD[:7],
                                                                             [(None, "a.txt")])))

    def test_a_symlinked_file_is_refused(self):
        real = self.put("real.txt", b"made up output\n")
        os.symlink(real, os.path.join(os.path.dirname(real), "link.txt"))
        self.refused(["link.txt"], "link")

    def test_a_symlinked_folder_in_the_path_is_refused(self):
        self.put("a.txt", b"made up output\n", head=HEAD2)
        os.symlink(os.path.join(self.root, SV, self.key, HEAD2), os.path.join(self.root, SV, self.key, HEAD))
        self.refused(["a.txt"], "cannot be opened")

    def test_a_hardlink_is_refused_even_when_the_other_name_is_elsewhere(self):
        real = self.put("a.txt", b"made up output\n")
        os.link(real, os.path.join(self.root, "elsewhere.txt"))
        self.refused(["a.txt"], "more than one link")

    def test_special_files_are_refused_without_blocking(self):
        d = os.path.dirname(self.put("seed.txt", b"made up output\n"))
        os.mkfifo(os.path.join(d, "pipe.txt"))
        os.mkdir(os.path.join(d, "dir.txt"))
        self.refused(["pipe.txt"], "not a regular file")
        self.refused(["dir.txt"], "not a regular file")

    def test_a_file_owned_by_another_user_is_refused(self):
        self.put("a.txt", b"made up output\n")
        real = os.getuid
        with mock.patch.object(evidence.os, "getuid", lambda: real() + 1):
            with self.assertRaises(TaskError):
                self.open(["a.txt"])

    def test_an_empty_blank_binary_and_jpeg_file_are_refused(self):
        self.put("empty.txt", b"")
        self.put("blank.txt", b"  \n\n \t\n")
        self.put("zeros.bin", b"\x00" * 64)
        self.put("bin.dat", b"abc\x00\x01\x02def")
        self.put("shot.jpg", b"\xff\xd8\xff\xe0" + b"x" * 40)
        self.refused(["empty.txt"], "empty")
        self.refused(["blank.txt"], "blank")
        self.refused(["zeros.bin"], "blank")
        self.refused(["bin.dat"], "format ccd does not accept")
        self.refused(["shot.jpg"], "JPEG")

    def test_the_count_and_size_caps(self):
        names = []
        for i in range(evidence.MAX_FILES + 1):
            self.put(f"f{i}.txt", f"made up output {i}\n".encode())
            names.append(f"f{i}.txt")
        with self.assertRaises(TaskError) as e:
            evidence.parse(names)
        self.assertEqual(e.exception.status, 400)
        self.put("big.txt", b"a" * (evidence.MAX_FILE_BYTES + 1))
        self.refused(["big.txt"], "larger than 8 MB")
        # five files of exactly 8 MB fit; a sixth tips the 40 MB total
        for i in range(6):
            self.put(f"m{i}.txt", bytes([97 + i]) * evidence.MAX_FILE_BYTES)
        self.assertEqual(len(self.open([f"m{i}.txt" for i in range(5)])), 5)
        self.refused([f"m{i}.txt" for i in range(6)], "together")

    def test_a_file_that_changes_while_it_is_read_is_refused(self):
        path = self.put("a.txt", b"made up output\n")
        real = evidence.os.read
        done = []

        def read(fd, n):
            data = real(fd, n)
            if not done:
                done.append(1)
                with open(path, "ab") as f:
                    f.write(b"more\n")
            return data
        with mock.patch.object(evidence.os, "read", read):
            self.refused(["a.txt"], "changed while ccd read it")

    def test_a_root_that_is_not_private_is_refused(self):
        self.put("a.txt", b"made up output\n")
        os.chmod(self.root, 0o755)
        self.refused(["a.txt"], "not private")
        os.chmod(self.root, 0o700)
        self.assertEqual(len(self.open(["a.txt"])), 1)

    def test_the_same_bytes_under_two_names_are_one_file(self):
        self.put("a.txt", b"made up output\n")
        self.put("b.txt", b"made up output\n")
        self.refused(["a.txt", "b.txt"], "same file")

    def test_names_must_be_plain(self):
        for bad in ("../x.txt", "a/b.txt", ".hidden", "a b.txt", "https://x/y.png", "x" * 200):
            with self.subTest(bad):
                with self.assertRaises(TaskError) as e:
                    evidence.parse([bad])
                self.assertEqual(e.exception.status, 400)
        with self.assertRaises(TaskError):
            evidence.parse(["a.txt", "a.txt"])
        with self.assertRaises(TaskError):
            evidence.parse(["desktop=a.png", "desktop=b.png"])
        with self.assertRaises(TaskError):
            evidence.parse(["tablet=a.png"])

    def test_only_one_files_bytes_are_in_memory_at_a_time(self):
        for i in range(4):
            self.put(f"f{i}.txt", bytes([100 + i]) * 200_000)
        held = []
        real = evidence._classify

        def spy(data, *a, **kw):
            held.append(len(data))
            return real(data, *a, **kw)
        with mock.patch.object(evidence, "_classify", spy):
            items = self.open([f"f{i}.txt" for i in range(4)])
        self.assertEqual(len(items), 4)
        self.assertEqual(held, [200_000] * 4)       # each file read, classified and dropped in turn


class Images(Root):
    """c7: PNG framing, CRC, dimensions and the inflation caps; SamVision takes text only."""

    def setUp(self):
        super().setUp()
        self.key = "GYST-9"

    def put(self, name, data, head=HEAD):
        return put_proof(self.root, "gyst", self.key, head, name, data)

    def open(self, refs, head=HEAD, project="gyst"):
        return evidence.open_proofs(self.root, project, self.key, head, evidence.parse(refs))

    def test_the_pair_at_each_supported_ratio(self):
        for scale in (1, 2, 3):
            with self.subTest(scale=scale):
                self.put(f"d{scale}.png", png_bytes(1280 * scale, seed=scale))
                self.put(f"p{scale}.png", png_bytes(375 * scale, seed=scale + 10))
                items = self.open([f"desktop=d{scale}.png", f"phone=p{scale}.png"])
                self.assertEqual([(i["view"], i["width"]) for i in items],
                                 [("desktop", 1280 * scale), ("phone", 375 * scale)])
                evidence.require_views(items, True, "gyst")

    def test_other_colour_types_and_depths_are_accepted(self):
        for color, depth in ((0, 8), (4, 8), (6, 8), (2, 16)):
            with self.subTest(color=color, depth=depth):
                self.put("c.png", png_bytes(375, color=color, depth=depth, seed=color))
                self.assertEqual(self.open(["phone=c.png"])[0]["width"], 375)

    def test_wrong_width_for_the_view_and_a_view_that_is_not_a_png(self):
        self.put("a.png", png_bytes(1000))
        self.put("t.txt", b"made up output\n")
        self.assertIn("1000 px wide", self._msg(["desktop=a.png"]))
        self.assertIn("375", self._msg(["phone=a.png"]))
        self.assertIn("not a PNG screenshot", self._msg(["desktop=t.txt"]))

    def _msg(self, refs):
        with self.assertRaises(TaskError) as e:
            self.open(refs)
        return e.exception.message

    def test_two_views_must_be_two_different_files(self):
        items = [{"view": "desktop", "sha256": "a" * 64}, {"view": "phone", "sha256": "a" * 64}]
        with self.assertRaises(TaskError):
            evidence.require_views(items, True, "gyst")
        with self.assertRaises(TaskError):
            evidence.require_views(items[:1], True, "gyst")
        evidence.require_views(items[:1], False, "gyst")      # not UI work: nothing required

    def test_bad_checksum_truncation_trailing_data_and_unknown_chunks(self):
        good = png_bytes(375)
        cases = {"crc": good[:-1] + bytes([good[-1] ^ 1]), "truncated": good[:-20], "tail": good + b"junk",
                 "sig": b"\x89PNG\r\n\x1a\x0b" + good[8:]}
        for name, data in cases.items():
            with self.subTest(name):
                self.put(f"{name}.png", data)
                with self.assertRaises(TaskError):
                    self.open([f"phone={name}.png"])

    def test_more_than_4096_chunks_is_refused(self):
        body = ihdr(375, 4) + chunk(b"IDAT", zlib.compress(b"\x00" * 1129 * 4))
        body += b"".join(chunk(b"tEXt", b"k\x00v") for _ in range(evidence.MAX_CHUNKS)) + chunk(b"IEND", b"")
        self.put("many.png", b"\x89PNG\r\n\x1a\n" + body)
        self.assertIn("4096", self._msg(["phone=many.png"]))

    def test_a_decompression_bomb_and_an_oversized_header_are_refused(self):
        # a header that promises 20000 x 20000 pixels would inflate past the cap long before it is decoded
        bomb = b"\x89PNG\r\n\x1a\n" + ihdr(20000, 20000) + chunk(b"IDAT", zlib.compress(b"\x00" * 100)) + chunk(b"IEND", b"")
        self.put("bomb.png", bomb)
        self.assertIn("inflate", self._msg(["phone=bomb.png"]))
        wide = b"\x89PNG\r\n\x1a\n" + ihdr(40000, 4) + chunk(b"IDAT", zlib.compress(b"\x00")) + chunk(b"IEND", b"")
        self.put("wide.png", wide)
        self.assertIn("unsupported or oversized", self._msg(["phone=wide.png"]))
        # pixel data that inflates to more than the header says
        big = b"\x89PNG\r\n\x1a\n" + ihdr(375, 4) + chunk(b"IDAT", zlib.compress(b"\x00" * 5_000_000)) + chunk(b"IEND", b"")
        self.put("big.png", big)
        with self.assertRaises(TaskError):
            self.open(["phone=big.png"])

    def test_the_inflation_cap_per_check_is_shared_between_files(self):
        with mock.patch.object(evidence, "MAX_INFLATE_CHECK", 4000):
            self.put("a.png", png_bytes(375, height=1, seed=1))     # about 1126 bytes inflated
            self.put("b.png", png_bytes(375, height=1, seed=2))
            self.put("c.png", png_bytes(375, height=3, seed=3))
            self.put("d.png", png_bytes(375, height=1, seed=4))
            self.assertEqual(len(self.open(["phone=a.png"])), 1)
            with self.assertRaises(TaskError):
                self.open(["a.png", "b.png", "c.png", "d.png"])

    def test_samvision_proof_is_text_never_an_image(self):
        self.key = "SV-9"
        put_proof(self.root, SV, self.key, HEAD, "d.png", png_bytes(1280))
        put_proof(self.root, SV, self.key, HEAD, "p.png", png_bytes(375, seed=2))
        for ref in ("d.png", "desktop=d.png"):
            with self.assertRaises(TaskError) as e:
                evidence.open_proofs(self.root, SV, self.key, HEAD, evidence.parse([ref]))
            self.assertIn("never an image", e.exception.message)

    def test_samvision_text_views_need_the_exact_full_head_first(self):
        self.key = "SV-9"

        def view(name, text):
            put_proof(self.root, SV, self.key, HEAD, name, text.encode())
            return evidence.open_proofs(self.root, SV, self.key, HEAD, evidence.parse([f"desktop={name}"]))
        view("ok.txt", f"{HEAD}\n3 rows shown, 2 filters, made-up counts\n")
        for name, text, why in (("short.txt", f"{HEAD[:7]}\n3 rows shown, 2 filters, made-up counts\n", "full head"),
                                ("other.txt", f"{HEAD2}\n3 rows shown, 2 filters, made-up counts\n", "full head"),
                                ("second.txt", f"hello\n{HEAD}\nrows rows rows rows rows rows\n", "full head"),
                                ("bare.txt", f"{HEAD}\n", "nothing after")):
            with self.subTest(name):
                with self.assertRaises(TaskError) as e:
                    view(name, text)
                self.assertIn(why, e.exception.message)


class Prepare(unittest.TestCase):
    def test_prepare_makes_a_private_root_and_tightens_a_loose_one(self):
        base = Path(tempfile.mkdtemp(prefix="ev-"))
        evidence.prepare_root(base / "a" / "root")
        self.assertEqual(stat.S_IMODE(os.stat(base / "a" / "root").st_mode), 0o700)
        os.chmod(base / "a" / "root", 0o755)
        evidence.prepare_root(base / "a" / "root")
        self.assertEqual(stat.S_IMODE(os.stat(base / "a" / "root").st_mode), 0o700)

    def test_prepare_refuses_a_link_and_a_file(self):
        base = Path(tempfile.mkdtemp(prefix="ev-"))
        (base / "real").mkdir()
        os.symlink(base / "real", base / "link")
        with self.assertRaises(RuntimeError):
            evidence.prepare_root(base / "link")
        (base / "file").write_text("x")
        with self.assertRaises(RuntimeError):
            evidence.prepare_root(base / "file")


class Copy(unittest.TestCase):
    """The CLI side: a reviewer's file goes into the head's folder; the root is never created here."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ev-")
        self.src = Path(tempfile.mkdtemp(prefix="src-"))

    def copy(self, name, data=None, **kw):
        path = self.src / name
        if data is not None:
            path.write_bytes(data)
        return evidence.copy_in(self.root, SV, "SV-9", HEAD, kw.get("view"), path)

    def test_copy_then_ccd_reopens_it(self):
        self.assertEqual(self.copy("out.txt", b"made up output\n"), "out.txt")
        items = evidence.open_proofs(self.root, SV, "SV-9", HEAD, [(None, "out.txt")])
        self.assertEqual(items[0]["bytes"], 15)
        d = Path(self.root) / SV / "SV-9" / HEAD
        self.assertEqual([p.name for p in d.iterdir()], ["out.txt"])          # no temp name left behind
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)

    def test_the_same_bytes_again_are_fine_and_different_bytes_are_refused(self):
        self.copy("out.txt", b"made up output\n")
        self.assertEqual(self.copy("out.txt"), "out.txt")
        (self.src / "out.txt").write_bytes(b"other made up output\n")
        with self.assertRaises(ValueError) as e:
            self.copy("out.txt")
        self.assertIn("different bytes", str(e.exception))
        # CC-181: the refusal names the stored file, so a leftover can be found and removed; no rename workaround.
        self.assertIn(str(Path(self.root) / SV / "SV-9" / HEAD / "out.txt"), str(e.exception))
        self.assertNotIn("another file name", str(e.exception))
        d = Path(self.root) / SV / "SV-9" / HEAD
        self.assertEqual((d / "out.txt").read_bytes(), b"made up output\n")
        self.assertEqual([p.name for p in d.iterdir()], ["out.txt"])

    def test_created_lists_only_a_file_this_call_made(self):
        # CC-181: the CLI removes only what its own run created, so an identical leftover must not be listed.
        made = []
        path = self.src / "out.txt"
        path.write_bytes(b"made up output\n")
        evidence.copy_in(self.root, SV, "SV-9", HEAD, None, path, created=made)
        self.assertEqual(made, [("out.txt", __import__("hashlib").sha256(b"made up output\n").hexdigest())])
        again = []
        evidence.copy_in(self.root, SV, "SV-9", HEAD, None, path, created=again)
        self.assertEqual(again, [])

    def test_discard_removes_only_the_exact_regular_file(self):
        import hashlib
        data = b"made up output\n"
        sha = hashlib.sha256(data).hexdigest()
        d = Path(self.root) / SV / "SV-9" / HEAD
        self.copy("a.txt", data)
        self.assertFalse(evidence.discard(self.root, SV, "SV-9", HEAD, "a.txt", "0" * 64))      # other bytes: kept
        self.assertTrue((d / "a.txt").exists())
        os.link(d / "a.txt", d / "b.txt")                                                        # hard-linked: kept
        self.assertFalse(evidence.discard(self.root, SV, "SV-9", HEAD, "a.txt", sha))
        os.unlink(d / "b.txt")
        os.symlink(d / "a.txt", d / "s.txt")                                                     # a link: kept
        self.assertFalse(evidence.discard(self.root, SV, "SV-9", HEAD, "s.txt", sha))
        self.assertTrue((d / "s.txt").is_symlink())
        self.assertTrue(evidence.discard(self.root, SV, "SV-9", HEAD, "a.txt", sha))
        self.assertFalse((d / "a.txt").exists())
        self.assertFalse(evidence.discard(self.root, SV, "SV-9", HEAD, "a.txt", sha))            # already gone

    def test_discard_never_creates_the_root_or_folders(self):
        gone = os.path.join(self.root, "nope")
        self.assertFalse(evidence.discard(gone, SV, "SV-9", HEAD, "a.txt", "0" * 64))
        self.assertFalse(os.path.exists(gone))
        self.assertFalse(evidence.discard(self.root, SV, "SV-9", HEAD, "a.txt", "0" * 64))
        self.assertEqual(list(Path(self.root).iterdir()), [])

    def test_the_root_is_never_created_here(self):
        (self.src / "x.txt").write_bytes(b"made up output\n")
        with self.assertRaises(ValueError) as e:
            evidence.copy_in(self.root + "-absent", SV, "SV-9", HEAD, None, self.src / "x.txt")
        self.assertIn("never creates", str(e.exception))
        self.assertFalse(os.path.exists(self.root + "-absent"))

    def test_sources_that_are_not_plain_files_are_refused(self):
        os.symlink(self.src / "real.txt", self.src / "link.txt")
        (self.src / "real.txt").write_bytes(b"made up output\n")
        os.mkfifo(self.src / "pipe.txt")
        (self.src / "dir.txt").mkdir()
        (self.src / "empty.txt").write_bytes(b"")
        (self.src / "big.txt").write_bytes(b"a" * (evidence.MAX_FILE_BYTES + 1))
        for name in ("link.txt", "pipe.txt", "dir.txt", "missing.txt", "empty.txt", "big.txt"):
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.copy(name)
        self.assertEqual(list((Path(self.root)).iterdir()), [])

    def test_bad_names_and_heads_are_refused(self):
        (self.src / "a b.txt").write_bytes(b"made up output\n")
        (self.src / "a.txt").write_bytes(b"made up output\n")
        with self.assertRaises(ValueError):
            self.copy("a b.txt")
        with self.assertRaises(ValueError):
            evidence.copy_in(self.root, SV, "SV-9", HEAD[:7], None, self.src / "a.txt")

    def test_cc223_a_head_with_a_trailing_newline_is_refused_everywhere(self):
        # $ matched before a final newline, so copy_in made a "<sha>\n" folder and open_proofs took the head.
        (self.src / "a.txt").write_bytes(b"made up output\n")
        with self.assertRaises(ValueError):
            evidence.copy_in(self.root, SV, "SV-9", HEAD + "\n", None, self.src / "a.txt")
        self.assertEqual(list(Path(self.root).iterdir()), [])
        # Assert the head text, not just TaskError: with no folder for SV-9 the old match() code also raised a 409
        # ("no evidence folder"), so a bare TaskError passed without the fix (code review of CC-223).
        with self.assertRaises(evidence.TaskError) as e:
            evidence.open_proofs(self.root, SV, "SV-9", HEAD + "\n", [(None, "out.txt")])
        self.assertIn("full 40-character head", str(e.exception))
        # A real proof file, so the only thing left to refuse is the head: a missing file exits earlier with another
        # message and never reaches the pipeline_cli head check.
        with mock.patch.object(pipeline_cli, "_evidence_root", lambda: self.root), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err, self.assertRaises(SystemExit):
            pipeline_cli.build(["user-check", "GYST-9", "pass", "--head", HEAD + "\n", "--session", "u", "--note",
                                "ok", "--proof", str(self.src / "a.txt")])
        self.assertIn("--proof needs the full 40-character --head", err.getvalue())
        self.assertEqual(list(Path(self.root).iterdir()), [])
        self.assertEqual(self.copy("out.txt", b"made up output\n"), "out.txt")      # a plain head still copies

    def test_a_key_or_project_that_walks_out_of_the_root_is_refused(self):
        (self.src / "a.txt").write_bytes(b"made up output\n")
        for project, key in ((SV, "../x"), (SV, "SV-9/.."), (SV, "sv-9"), (SV, ""), ("..", "SV-9"), ("a/b", "SV-9"),
                             ("", "SV-9")):
            with self.subTest(project=project, key=key):
                with self.assertRaises(ValueError) as e:
                    evidence.copy_in(self.root, project, key, HEAD, None, self.src / "a.txt")
                self.assertIn("ticket key", str(e.exception))
        self.assertEqual(list(Path(self.root).iterdir()), [])

    def test_a_symlinked_head_folder_is_not_followed(self):
        (self.src / "a.txt").write_bytes(b"made up output\n")
        other = Path(self.root) / "elsewhere"
        other.mkdir(mode=0o700)
        (Path(self.root) / SV / "SV-9").mkdir(parents=True, mode=0o700)
        os.symlink(other, Path(self.root) / SV / "SV-9" / HEAD)
        with self.assertRaises(ValueError):
            self.copy("a.txt")
        self.assertEqual(list(other.iterdir()), [])

    def test_a_loose_root_is_refused(self):
        (self.src / "a.txt").write_bytes(b"made up output\n")
        os.chmod(self.root, 0o755)
        with self.assertRaises(ValueError):
            self.copy("a.txt")


class Cli(unittest.TestCase):
    """A worktree-isolated reviewer: --proof copies files and sends only relative names; ccd reopens them."""

    def test_the_proof_flags_become_names_after_a_copy(self):
        root = tempfile.mkdtemp(prefix="ev-")
        src = Path(tempfile.mkdtemp(prefix="wt-"))
        (src / "after-1280.png").write_bytes(png_bytes(1280))
        (src / "after-375.png").write_bytes(png_bytes(375, seed=3))
        (src / "out.txt").write_bytes(b"made up output\n")
        with mock.patch.object(pipeline_cli, "_evidence_root", lambda: root):
            m, path, body, actor = pipeline_cli.build(
                ["user-check", "GYST-9", "pass", "--head", HEAD, "--session", "u", "--note", "ok",
                 "--criterion", "c1=pass:clicked and saw it work",
                 "--proof", f"desktop={src / 'after-1280.png'}", "--proof", f"phone={src / 'after-375.png'}",
                 "--proof", str(src / "out.txt")])
        self.assertEqual((m, path, actor), ("POST", "/api/tasks/GYST-9/work/user-check", "agent:user-reviewer"))
        self.assertEqual(body["proof"], [{"view": "desktop", "ref": "after-1280.png"},
                                         {"view": "phone", "ref": "after-375.png"}, {"view": None, "ref": "out.txt"}])
        self.assertNotIn(str(src), json.dumps(body))                            # only names go over the wire
        items = evidence.open_proofs(root, "gyst", "GYST-9", HEAD, evidence.parse(body["proof"]))
        self.assertEqual([i["width"] for i in items[:2]], [1280, 375])

    def test_a_bad_source_stops_the_command_before_anything_is_sent(self):
        root = tempfile.mkdtemp(prefix="ev-")
        with mock.patch.object(pipeline_cli, "_evidence_root", lambda: root), self.assertRaises(SystemExit):
            pipeline_cli.build(["user-check", "GYST-9", "pass", "--head", HEAD, "--session", "u", "--note", "ok",
                                "--proof", "/nonexistent/path.png"])
        with mock.patch.object(pipeline_cli, "_evidence_root", lambda: root), self.assertRaises(SystemExit):
            pipeline_cli.build(["user-check", "GYST-9", "pass", "--head", HEAD[:7], "--session", "u", "--note", "ok",
                                "--proof", "x.txt"])

    # CC-181: a refused user-check record must not leave its copied proof, or a corrected file at the same head
    # under the same name is refused for "different bytes" (CC-138 hit this with a 1156 px desktop PNG).
    def _run(self, root, src, files, result, calls):
        argv = ["user-check", "GYST-9", result, "--head", HEAD, "--session", "u", "--note", "ok",
                "--criterion", "c1=pass:clicked and saw it work"]
        for view, name in files:
            argv += ["--proof", f"{view}={src / name}"]
        with mock.patch.object(pipeline_cli, "_evidence_root", lambda: root), \
                mock.patch.object(pipeline_cli, "call", side_effect=calls), \
                mock.patch("sys.stderr", new_callable=__import__("io").StringIO) as err:
            return pipeline_cli.main(argv), err.getvalue()

    def _dir(self, root):
        return Path(root) / "gyst" / "GYST-9" / HEAD

    def _setup(self):
        root = tempfile.mkdtemp(prefix="ev-")
        src = Path(tempfile.mkdtemp(prefix="wt-"))
        (src / "desktop.png").write_bytes(png_bytes(1156))
        return root, src

    def test_a_refused_pass_leaves_no_copied_proof_and_a_retake_is_accepted(self):
        root, src = self._setup()
        refuse = [(1, {"error": "1156 px wide"}), (0, {"evidence": []})]                    # POST, then GET work
        code, _ = self._run(root, src, [("desktop", "desktop.png")], "pass", refuse)
        self.assertEqual(code, 1)
        self.assertEqual(list(self._dir(root).iterdir()), [])
        (src / "desktop.png").write_bytes(png_bytes(1280))                                    # the corrected file
        code, err = self._run(root, src, [("desktop", "desktop.png")], "pass", [(0, {})])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((self._dir(root) / "desktop.png").read_bytes(), png_bytes(1280))

    def test_a_refused_pass_keeps_a_file_a_recorded_check_names(self):
        root, src = self._setup()
        calls = [(1, {"error": "x"}), (0, {"evidence": [{"ref": f"{HEAD}/desktop.png"}]})]
        self._run(root, src, [("desktop", "desktop.png")], "pass", calls)
        self.assertTrue((self._dir(root) / "desktop.png").exists())

    def test_a_refused_pass_keeps_the_file_when_ccd_cannot_say_and_names_its_path(self):
        root, src = self._setup()
        calls = [(1, {"error": "HTTP 500"}), (1, {"error": "not reachable", "transport": True})]
        code, err = self._run(root, src, [("desktop", "desktop.png")], "pass", calls)
        self.assertEqual(code, 1)
        self.assertTrue((self._dir(root) / "desktop.png").exists())
        self.assertIn(str(self._dir(root) / "desktop.png"), err)

    # CC-184: a POST that timed out may still commit after a GET answers "not recorded"; the CLI must not then delete
    # a file the later-recorded check names. No transport failure of the POST ever allows cleanup.
    def test_a_post_timeout_keeps_the_file_even_when_a_get_says_not_recorded(self):
        root, src = self._setup()
        calls = [(1, {"error": "Command Center is not reachable (timed out)", "transport": True}),
                 (0, {"evidence": []})]
        code, err = self._run(root, src, [("desktop", "desktop.png")], "pass", calls)
        self.assertEqual(code, 1)
        self.assertTrue((self._dir(root) / "desktop.png").exists())
        self.assertIn(str(self._dir(root) / "desktop.png"), err)

    def test_unreachable_ccd_keeps_the_copies_and_prints_their_paths(self):
        root, src = self._setup()
        code, err = self._run(root, src, [("desktop", "desktop.png")], "pass",
                              [(1, {"error": "refused", "transport": True})])
        self.assertEqual(code, 1)
        self.assertTrue((self._dir(root) / "desktop.png").exists())
        self.assertIn(str(self._dir(root) / "desktop.png"), err)

    def test_call_marks_a_timeout_or_unreachable_as_transport_and_a_refusal_as_not(self):
        import urllib.error
        with mock.patch.object(pipeline_cli.urllib.request, "urlopen", side_effect=TimeoutError("timed out")):
            code, out = pipeline_cli.call("POST", "/x", {}, None, port=1, token="t")
        self.assertEqual(code, 1)
        self.assertTrue(out.get("transport"))
        err = urllib.error.HTTPError("u", 400, "bad", {}, __import__("io").BytesIO(b'{"error": "no"}'))
        with mock.patch.object(pipeline_cli.urllib.request, "urlopen", side_effect=err):
            code, out = pipeline_cli.call("POST", "/x", {}, None, port=1, token="t")
        self.assertEqual((code, out), (1, {"error": "no"}))

    def test_a_refused_pass_never_removes_a_file_that_was_already_there(self):
        root, src = self._setup()
        self._run(root, src, [("desktop", "desktop.png")], "pass", [(0, {})])                 # an earlier run copied it
        calls = [(1, {"error": "x"}), (0, {"evidence": []})]
        self._run(root, src, [("desktop", "desktop.png")], "pass", calls)                     # same bytes: not created
        self.assertTrue((self._dir(root) / "desktop.png").exists())

    def test_a_refused_record_without_proof_leaves_an_earlier_calls_files(self):
        root, src = self._setup()
        self._run(root, src, [("desktop", "desktop.png")], "pass", [(0, {})])                 # recorded, files stay
        code, _ = self._run(root, src, [], "pass", [(1, {"error": "x"}), (0, {"evidence": []})])
        self.assertEqual(code, 1)
        self.assertTrue((self._dir(root) / "desktop.png").exists())

    def test_a_later_proof_that_fails_to_copy_removes_only_this_runs_earlier_copies(self):
        """CC-185: _undo_copies had no test. Three proofs: an identical file already stored, a new copy, then one that cannot be copied. Only the
        new copy goes; a file already in the store (same bytes as a proof, and an unrelated one) stays."""
        root, src = self._setup()
        (src / "phone.png").write_bytes(png_bytes(400))
        d = self._dir(root)
        d.mkdir(parents=True)
        (d / "phone.png").write_bytes(png_bytes(400))          # already there, identical: copy_in does not create it
        (d / "other.png").write_bytes(png_bytes(999))           # already there, not named by this run
        with self.assertRaises(SystemExit) as ex:               # argparse's p.error exits 2
            self._run(root, src, [("phone", "phone.png"), ("desktop", "desktop.png"),
                                  ("phone", "missing.png")], "pass", [])
        self.assertEqual(ex.exception.code, 2)
        self.assertFalse((d / "desktop.png").exists())          # this run's own copy is undone
        self.assertEqual((d / "phone.png").read_bytes(), png_bytes(400))
        self.assertEqual((d / "other.png").read_bytes(), png_bytes(999))
        self.assertEqual(sorted(x.name for x in d.iterdir()), ["other.png", "phone.png"])

    def test_a_fail_result_copies_its_proof(self):
        # CC-203 (QA report): failure evidence could not carry files; a fail keeps its proof as a pass does.
        root, src = self._setup()
        code, _ = self._run(root, src, [("desktop", "desktop.png")], "fail", [(0, {})])
        self.assertEqual(code, 0)
        self.assertEqual((self._dir(root) / "desktop.png").read_bytes(), png_bytes(1156))


class Sources(unittest.TestCase):
    def test_the_poll_keeps_each_prs_changed_files_with_its_head(self):
        node = {"number": 1, "title": "t", "url": "u", "isDraft": False, "headRefName": "b", "headRefOid": HEAD,
                "updatedAt": "x", "labels": {"nodes": []}, "commits": {"nodes": []},
                "files": {"totalCount": 2, "nodes": [{"path": "web/app/src/A.tsx", "changeType": "MODIFIED"},
                                                      {"path": "a.svg", "changeType": "RENAMED"}]}}
        out = sources.reshape({"data": {"repository": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                                                         "pullRequests": {"nodes": [node]},
                                                         "merged": {"nodes": []}, "closed": {"nodes": []},
                                                         "ref": None}}})["prs"][0]
        self.assertEqual(out["filesComplete"], True)
        self.assertEqual(out["files"][1], {"path": "a.svg", "changeType": "RENAMED"})
        node["files"]["totalCount"] = 150          # more than the poll read: not complete
        out = sources.reshape({"data": {"repository": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                                                         "pullRequests": {"nodes": [node]},
                                                         "merged": {"nodes": []}, "closed": {"nodes": []},
                                                         "ref": None}}})["prs"][0]
        self.assertFalse(out["filesComplete"])
        del node["files"]
        out = sources.reshape({"data": {"repository": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                                                         "pullRequests": {"nodes": [node]},
                                                         "merged": {"nodes": []}, "closed": {"nodes": []},
                                                         "ref": None}}})["prs"][0]
        self.assertNotIn("files", out)


class UiChange(unittest.TestCase):
    """c7: which changes are UI work, from the PR's files at that head."""

    def pr(self, files, head=HEAD, complete=True):
        return {"head": head, "files": files, "filesComplete": complete}

    def f(self, path, change="MODIFIED"):
        return {"path": path, "changeType": change}

    def test_ui_files_including_js_and_svg(self):
        for path in ("web/app/src/App.tsx", "static/app.js", "x/logo.svg", "a.css", "index.html", "web/readme.png"):
            with self.subTest(path):
                self.assertIs(flow.ui_change(self.pr([self.f(path)]), HEAD), True)

    def test_a_served_file_under_a_tests_path_is_ui(self):
        # CC-112 round 4: served paths win over test-like paths for the proof rule, as they do for the owe rule.
        for path in ("web/app/public/tests/banner.png", "public/live.test.js", "static/e2e/x.png"):
            with self.subTest(path):
                self.assertIs(flow.ui_change(self.pr([self.f(path)]), HEAD), True)

    def test_tests_and_server_files_are_not_ui(self):
        for path in ("server/tests/test_x.py", "web/app/e2e/home.spec.ts", "docs/x.md", "server/ccd/flow.py",
                     "web/app/src/App.test.tsx"):
            with self.subTest(path):
                self.assertIs(flow.ui_change(self.pr([self.f(path)]), HEAD), False)

    def test_any_rename_or_copy_counts_as_ui_even_for_tests(self):
        for change in ("RENAMED", "COPIED"):
            self.assertIs(flow.ui_change(self.pr([self.f("server/tests/test_x.py", change)]), HEAD), True)

    def test_unknown_partial_or_wrong_head_metadata_never_lowers_the_requirement(self):
        self.assertIsNone(flow.ui_change({"head": HEAD}, HEAD))
        self.assertIsNone(flow.ui_change(self.pr([]), HEAD))
        self.assertIsNone(flow.ui_change(self.pr([self.f("a.py")], complete=False), HEAD))
        self.assertIsNone(flow.ui_change(self.pr([self.f("a.py")], head=HEAD2), HEAD))
        self.assertIsNone(flow.ui_change(self.pr([{"changeType": "ADDED"}]), HEAD))
        self.assertIsNone(flow.ui_change(None, HEAD))


class Pass(Base):
    """c1, c3, c7 at the pipeline: what a pass needs, and that a refusal writes nothing and spends no round."""

    def setUp(self):
        super().setUp()
        self.k = self.approved()
        self.in_review(self.k)

    def call(self, marks=None, proof=None, result="pass", head=HEAD, pr=None, actor="agent:user-reviewer"):
        return self.pl.user_check(self.k, result, head, actor, "tried it",
                                  self.marks(self.k) if marks is None else marks,
                                  pr=pr or self.pr(head), session="ur-1",
                                  proof=self.proof(self.k, head) if proof is None else proof)

    def snapshot(self):
        w = self.pl.work(self.k)
        n = self.ts.db.execute("SELECT COUNT(*) FROM ticket_evidence").fetchone()[0]
        return (w["userCheck"], w["criteria"], w["flow"]["rounds"], len(self.ts.get(self.k)["timeline"]), n)

    def refused_clean(self, status, text, **kw):
        before = self.snapshot()
        msg = self.refused(status, self.call, **kw)
        self.assertIn(text, msg)
        self.assertEqual(self.snapshot(), before)          # nothing written, no round spent
        return msg

    def test_a_pass_stores_proof_observations_and_the_scope_apart(self):
        self.call()
        uc = self.pl.work(self.k)["userCheck"]
        self.assertEqual(uc["result"], "pass")
        self.assertEqual(len(uc["proof"]), 1)
        self.assertEqual(set(uc["proof"][0]) >= {"ref", "kind", "view", "bytes", "sha256"}, True)
        self.assertEqual(sorted(uc["observations"]), ["c1", "c2"])
        self.assertNotIn("seen", json.dumps(self.pl.work(self.k)["criteria"]))        # criterion rows keep their shape
        self.assertEqual(uc["scope"], flow.scope_digest(self.pl.work(self.k)))
        self.assertIsNone(flow.user_check_owed(self.pl._flow(self.ts._id_of(self.k))))
        ev = self.ts.db.execute("SELECT kind, ref, note FROM ticket_evidence").fetchall()
        self.assertEqual(len(ev), 1)
        self.assertTrue(ev[0][1].startswith(HEAD + "/"))
        self.assertIn("sha256", ev[0][2])

    def test_a_fail_keeps_its_proof_file_as_a_pass_does(self):
        # CC-203 (QA report): user_check dropped proof on a fail, so failure evidence carried no files.
        self.call(result="fail", marks=["c1=fail"])
        uc = self.pl.work(self.k)["userCheck"]
        self.assertEqual(uc["result"], "fail")
        self.assertEqual(len(uc["proof"]), 1)
        ev = self.ts.db.execute("SELECT ref, note FROM ticket_evidence").fetchall()
        self.assertEqual(len(ev), 1)
        self.assertTrue(ev[0][0].startswith(HEAD + "/"))

    def test_a_fail_with_no_proof_still_needs_none(self):
        self.call(result="fail", marks=["c1=fail"], proof=[])
        self.assertNotIn("proof", self.pl.work(self.k)["userCheck"])

    def test_no_proof_or_unreadable_proof_is_refused_cleanly(self):
        self.refused_clean(409, "needs proof files", proof=[])
        self.proof(self.k)      # the head's folder exists now, with other files in it
        self.refused_clean(409, "does not exist", proof=[{"view": None, "ref": "nope.txt"}])

    def test_no_screen_and_no_proof_asks_only_for_a_proof_file(self):
        # CC-171: a change with no screen is never told to send PNGs, desktop or phone views.
        msg = self.refused_clean(409, "needs proof files", proof=[])
        self.assertIn("--proof PATH", msg)
        for word in ("PNG", "desktop", "phone", "1280", "375"):
            self.assertNotIn(word, msg)

    def test_a_link_is_not_proof(self):
        self.refused(400, self.pl.user_check, self.k, "pass", HEAD, "agent:user-reviewer", "ok", self.marks(self.k),
                     pr=self.pr(), session="ur-1", proof=["https://example.test/a.png"])

    def test_proof_for_another_head_is_not_proof_for_this_one(self):
        other = self.proof(self.k, HEAD2)
        self.refused_clean(409, "no evidence folder", proof=other)

    def test_an_unconfigured_root_means_no_pass(self):
        proof = self.proof(self.k)
        self.pl.evidence_root = None
        self.refused_clean(409, "no evidence folder", proof=proof)

    def test_observations_one_per_criterion_distinct_and_long_enough(self):
        self.refused_clean(409, "what you did and saw", marks=["c1=pass:clicked through and saw it work", "c2=pass"])
        self.refused_clean(409, "what you did and saw", marks=["c1=pass:short", "c2=pass:clicked and saw it work"])
        self.refused_clean(409, "same observation", marks=["c1=pass:Clicked it and saw it work.",
                                                           "c2=pass:  clicked IT and saw it work "])
        self.refused_clean(409, "what you did and saw", marks={"c1": "pass", "c2": "pass"})
        self.refused(400, self.pl.user_check, self.k, "pass", HEAD, "agent:user-reviewer", "ok",
                     ["c1=pass:" + "x" * 600, "c2=pass:fine fine fine fine"], pr=self.pr(), session="u", proof=[])

    def test_marks_of_an_earlier_call_still_never_count(self):
        self.refused_clean(409, "every criterion marked pass", marks=["c1=pass:clicked through and saw it work"])

    def test_a_deliberate_fail_keeps_its_old_meaning_and_needs_no_proof(self):
        t, _, _ = self.pl.user_check(self.k, "fail", HEAD, "agent:user-reviewer", "button overlaps", ["c1=fail"],
                                     pr=self.pr(), session="ur-1")
        self.assertEqual(t["status"], "IN_PROGRESS")
        self.assertEqual(self.pl._flow(self.ts._id_of(self.k))["rounds"]["userCheck"], 1)

    def test_a_refused_pass_after_a_fail_does_not_spend_a_second_round(self):
        self.pl.user_check(self.k, "fail", HEAD, "agent:user-reviewer", "button overlaps", ["c1=fail"], pr=self.pr(),
                           session="ur-1")
        self.pl.new_head(self.k, self.pr(HEAD2))
        self.ts.update(self.k, {"status": "IN_REVIEW"}, "system:automation", trigger="new head")
        before = self.pl._flow(self.ts._id_of(self.k))["rounds"]
        self.refused(409, self.pl.user_check, self.k, "pass", HEAD2, "agent:user-reviewer", "ok",
                     self.marks(self.k), pr=self.pr(HEAD2), session="ur-2", proof=[])
        self.assertEqual(self.pl._flow(self.ts._id_of(self.k))["rounds"], before)
        self.assertEqual(self.status(self.k), "IN_REVIEW")

    def test_the_same_bytes_as_another_tickets_proof_are_refused_even_renamed(self):
        self.call()
        other = self.approved()
        self.in_review(other)
        first = self.pl.work(self.k)["userCheck"]["proof"][0]["ref"]
        data = Path(self.pl.evidence_root, SV, self.k, HEAD, first).read_bytes()
        put_proof(self.pl.evidence_root, SV, other, HEAD, "renamed-copy.txt", data)
        msg = self.refused(409, self.pl.user_check, other, "pass", HEAD, "agent:user-reviewer", "ok",
                           self.marks(other), pr=self.pr(), session="ur-2",
                           proof=[{"view": None, "ref": "renamed-copy.txt"}])
        self.assertIn("another ticket's proof", msg)
        self.assertIsNone(self.pl.work(other)["userCheck"])

    def test_the_same_bytes_at_a_later_head_of_the_same_ticket_are_marked_same_as(self):
        self.call()
        first = self.pl.work(self.k)["userCheck"]["proof"][0]
        data = Path(self.pl.evidence_root, SV, self.k, HEAD, first["ref"]).read_bytes()
        self.pl.new_head(self.k, self.pr(HEAD2))
        self.ts.update(self.k, {"status": "IN_REVIEW"}, "system:automation", trigger="new head")
        put_proof(self.pl.evidence_root, SV, self.k, HEAD2, "again.txt", data)
        self.pl.user_check(self.k, "pass", HEAD2, "agent:user-reviewer", "again", self.marks(self.k, "again"),
                           pr=self.pr(HEAD2), session="ur-2", proof=[{"view": None, "ref": "again.txt"}])
        later = self.pl.work(self.k)["userCheck"]["proof"][0]
        self.assertEqual(later["sameAs"], HEAD)
        self.assertEqual(later["sha256"], first["sha256"])

    def test_scope_changing_while_the_files_are_read_is_refused_under_the_transaction(self):
        real = evidence.open_proofs

        def slow(*a, **kw):
            out = real(*a, **kw)
            self.pl.define(self.k, "jay", requirements=["a new requirement"], developer=True)
            return out
        with mock.patch.object(evidence, "open_proofs", slow):
            msg = self.refused(409, self.call)
        self.assertIn("changed while ccd read the proof", msg)

    def test_the_stage_or_head_changing_while_the_files_are_read_is_refused(self):
        real = evidence.open_proofs

        def moved(*a, **kw):
            out = real(*a, **kw)
            self.ts.update(self.k, {"status": "IN_PROGRESS"}, "jay")
            return out
        with mock.patch.object(evidence, "open_proofs", moved):
            self.refused(409, self.call)
        self.refused(409, self.call, head=HEAD2, pr=self.pr(HEAD))      # the PR's head is not the one submitted


class UiPass(Base):
    """c7 at the pipeline: label, design reviewer or the PR's files make the two views a requirement."""

    def setUp(self):
        super().setUp()
        self.k = self.approved()
        self.in_review(self.k)

    def call(self, pr, ui_proof, actor="agent:user-reviewer"):
        return self.pl.user_check(self.k, "pass", HEAD, actor, "tried it", self.marks(self.k), pr=pr, session="ur-1",
                                  proof=self.proof(self.k, HEAD, ui=ui_proof))

    def files(self, *files, head=HEAD, complete=True):
        return dict(self.pr(head), files=[{"path": p, "changeType": c} for p, c in files], filesComplete=complete)

    def test_a_plain_change_with_one_output_file_passes(self):
        self.call(self.files(("server/ccd/x.py", "MODIFIED")), False)
        self.assertFalse(self.pl.work(self.k)["userCheck"]["ui"])

    def test_a_ui_file_in_the_pr_needs_both_views_for_pinned_and_unpinned_alike(self):
        pr = self.files(("web/app/src/App.tsx", "MODIFIED"))
        msg = self.refused(409, self.call, pr, False)
        self.assertIn("desktop", msg)
        self.call(pr, True)
        self.assertTrue(self.pl.work(self.k)["userCheck"]["ui"])

    def test_js_svg_and_any_rename_need_the_views(self):
        for f in (("static/app.js", "MODIFIED"), ("icon.svg", "ADDED"), ("server/tests/t.py", "RENAMED"),
                  ("server/ccd/a.py", "COPIED")):
            with self.subTest(f):
                self.refused(409, self.call, self.files(f), False)

    def test_the_label_the_flag_and_the_design_reviewer_need_the_views_whatever_the_files(self):
        plain = self.files(("server/ccd/x.py", "MODIFIED"))
        self.refused(409, self.call, plain, False, "agent:design-reviewer")
        self.ts.update(self.k, {"labels": ["ui"]}, "jay")
        self.refused(409, self.call, plain, False)
        self.call(plain, True)

    def test_missing_cut_short_or_wrong_head_files_never_lower_the_requirement(self):
        for label, pr in (("missing", self.pr()), ("short", self.files(("a.py", "MODIFIED"), complete=False)),
                          ("other head", self.files(("a.py", "MODIFIED"), head=HEAD2)),
                          ("empty", self.files())):
            with self.subTest(label):
                if label == "missing":
                    pr = {k: v for k, v in pr.items() if k not in ("files", "filesComplete")}
                msg = self.refused(409, self.call, pr, False)
                self.assertTrue("changed files" in msg or "current head" in msg, msg)
        self.assertIsNone(self.pl.work(self.k)["userCheck"])

    def test_a_view_label_on_text_proof_of_a_no_screen_change_says_send_it_without_a_view(self):
        # CC-171: gyst takes images for views; a no-screen change that labels text desktop= is told to drop the label.
        k = self.approved(project="gyst")
        self.in_review(k)
        put_proof(self.pl.evidence_root, "gyst", k, HEAD, "t.txt", f"{HEAD}\nran it, saw 3 rows\n".encode())
        msg = self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "x", self.marks(k),
                           pr=self.files(("server/ccd/x.py", "MODIFIED")), session="ur-1",
                           proof=[{"view": "desktop", "ref": "t.txt"}])
        self.assertIn("without a view", msg)
        self.assertIn("--proof PATH", msg)
        for word in ("PNG", "1280", "375", "phone"):
            self.assertNotIn(word, msg)

    def test_a_screen_change_with_no_proof_keeps_the_view_wording(self):
        # CC-171 guard: only a change with no screen loses the PNG/desktop/phone wording.
        k = self.approved()
        self.in_review(k)
        msg = self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "x", self.marks(k),
                           pr=self.files(("web/app/src/App.tsx", "MODIFIED")), session="ur-1", proof=[])
        self.assertIn("[desktop=|phone=]", msg)

    def test_a_screen_change_with_a_labelled_text_file_keeps_the_png_wording(self):
        # CC-171 guard: gyst takes images for views, so a labelled text file on a screen change is still refused so.
        k = self.approved(project="gyst")
        self.in_review(k)
        put_proof(self.pl.evidence_root, "gyst", k, HEAD, "t.txt", f"{HEAD}\nran it, saw 3 rows\n".encode())
        msg = self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "x", self.marks(k),
                           pr=self.files(("web/app/src/App.tsx", "MODIFIED")), session="ur-1",
                           proof=[{"view": "desktop", "ref": "t.txt"}])
        self.assertIn("not a PNG screenshot", msg)
        self.assertIn("1280", msg)

    def test_two_views_that_are_the_same_bytes_are_refused(self):
        root = self.pl.evidence_root
        put_proof(root, SV, self.k, HEAD, "d.txt", f"{HEAD}\nview with made-up counts 3 rows\n".encode())
        put_proof(root, SV, self.k, HEAD, "p.txt", f"{HEAD}\nview with made-up counts 3 rows\n".encode())
        self.ts.update(self.k, {"labels": ["ui"]}, "jay")
        with self.assertRaises(TaskError):
            self.pl.user_check(self.k, "pass", HEAD, "agent:user-reviewer", "x", self.marks(self.k), pr=self.pr(),
                               session="u", proof=[{"view": "desktop", "ref": "d.txt"}, {"view": "phone", "ref": "p.txt"}])

    def test_samvision_text_views_pass_and_a_png_does_not(self):
        self.ts.update(self.k, {"labels": ["ui"]}, "jay")
        self.call(self.pr(), True)
        uc = self.pl.work(self.k)["userCheck"]
        self.assertEqual(sorted(i["view"] for i in uc["proof"]), ["desktop", "phone"])
        self.assertTrue(all(i["ref"].endswith(".txt") for i in uc["proof"]))


class Upgrade(Base):
    """c8: a row in flight at the upgrade with a pass recorded before proof is held at every guard, its history is
    kept and nothing moves it (answer 291: no demotion at the upgrade)."""

    def legacy_ready(self, scoped=True):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        tid = self.ts._id_of(k)
        uc = {x: v for x, v in self.pl._flow(tid)["userCheck"].items() if x not in ("proof", "observations", "ui")}
        if not scoped:
            uc.pop("scope")
        self.pl._flow_set(tid, 1.0, user_check=uc)          # the row as the old build wrote it
        return k

    def test_a_ready_to_merge_row_stays_put_across_polls_and_keeps_its_history(self):
        k = self.legacy_ready()
        before = (self.pl.work(k)["userCheck"], self.pl.work(k)["review"], self.pl.work(k)["criteria"],
                  len(self.ts.get(k)["timeline"]))
        for _ in range(3):
            self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual((self.pl.work(k)["userCheck"], self.pl.work(k)["review"], self.pl.work(k)["criteria"],
                          len(self.ts.get(k)["timeline"])), before)
        self.assertEqual(self.pl.work(k)["review"]["verdict"], "APPROVE")

    def test_merge_ok_is_refused_with_proof_owed_and_the_way_out(self):
        for scoped in (True, False):
            with self.subTest(scoped=scoped):
                k = self.legacy_ready(scoped)
                msg = self.refused(409, self.pl.confirm, k, "merge", "jay")
                self.assertIn("proof owed", msg)
                self.assertIn("In Review", msg)
                self.assertFalse(any(g.startswith("merge:") for g in self.pl.work(k)["confirmed"]))

    def test_list_work_and_the_merge_hold_agree(self):
        k = self.legacy_ready()
        w = self.pl.work(k)
        self.assertEqual(self.ts.get(k)["status"], "READY_TO_MERGE")
        self.assertEqual(self.pl._owed(self.ts._id_of(k), self.ts.get(k), head=HEAD), "proof")
        f = {"userCheck": w["userCheck"], "criteria": w["criteria"], "requirements": w["requirements"]}
        self.assertEqual(flow.user_check_owed(f, tuple(w["flow"]["route"]), head=HEAD), "proof")

    def test_an_in_review_row_with_an_approval_waits_for_a_check_and_is_not_promoted(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.ts.update(k, {"status": "IN_REVIEW"}, "jay")          # a hand move; the settle keeps the pass
        tid = self.ts._id_of(k)
        uc = {x: v for x, v in self.pl._flow(tid)["userCheck"].items() if x not in ("proof", "observations", "ui")}
        self.pl._flow_set(tid, 1.0, user_check=uc)
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "userCheck")
        for _ in range(2):
            self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.pl.sync_pr(k, self.pr())
        self.passed(k)                       # a fresh check with proof recovers it at the same head
        self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")

    def test_a_new_approval_is_refused_while_proof_is_owed(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        tid = self.ts._id_of(k)
        uc = {x: v for x, v in self.pl._flow(tid)["userCheck"].items() if x not in ("proof", "observations", "ui")}
        self.pl._flow_set(tid, 1.0, user_check=uc)
        msg = self.refused(409, self.pl.review, k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.assertIn("no longer counts", msg)

    def test_the_way_out_is_a_return_to_review_and_a_fresh_check_with_proof(self):
        k = self.legacy_ready()
        self.ts.update(k, {"status": "IN_REVIEW"}, "jay")
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "userCheck")
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-2", pr=self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.confirm(k, "merge", "jay")

    def test_a_route_with_no_user_check_and_a_recorded_merge_owe_nothing(self):
        k = self.sized("small")
        self.pl.start(k, f"{k}-x", "/srv/w/x", "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.confirm(k, "merge", "jay")
        self.assertTrue(any(g.startswith("merge:") for g in self.pl.work(k)["confirmed"]))

    def test_a_stored_pass_with_proof_never_asks_the_files_again(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        import shutil
        shutil.rmtree(self.pl.evidence_root)           # the files are gone; eligibility reads the stored record only
        self.assertIsNone(self.pl._owed(self.ts._id_of(k), self.ts.get(k), head=HEAD))


class LegacyApproval(Base):
    """c8 (plan step 8): an approval older than a real criteria, requirements or size edit made before CC-116 existed
    (CC-116 itself drops the approval at such an edit) must not survive the upgrade into Ready to Merge."""

    def edit_event(self, k, data):
        tid = self.ts._id_of(k)
        self.ts._begin()
        self.ts._audit(tid, "jay", "pipeline.criteria", trigger="criteria updated: 1 edited", data=data, at=2.0)
        self.ts._commit()

    def approved_then(self, data, edit_after=True):
        """A ticket whose last review is APPROVE and whose edit event `data` came after (or before) it."""
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        if not edit_after:
            self.edit_event(k, data)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        if edit_after:
            self.edit_event(k, data)
        return k

    def verdict(self, k):
        return self.pl.work(k)["review"]["verdict"]

    def test_a_pre_cc116_pass_older_than_a_criteria_edit_cannot_return_to_ready_to_merge(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        tid = self.ts._id_of(k)
        uc = {x: v for x, v in self.pl._flow(tid)["userCheck"].items() if x not in ("proof", "observations", "ui", "scope")}
        self.pl._flow_set(tid, 1.0, user_check=uc)          # the pass as the old build wrote it
        self.edit_event(k, {"criteria": 3, "edited": ["c1"]})  # an edit the old build let through after the approval
        self.ts.update(k, {"status": "IN_REVIEW"}, "jay")   # Jay's way out of "proof owed"
        self.passed(k)                                      # a fresh check with proof at the same head
        self.assertIsNone(self.verdict(k))
        self.assertFalse(any(g.startswith("merge") for g in self.pl.work(k)["confirmed"]))
        for _ in range(2):
            self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "IN_REVIEW")       # no promotion on the old approval
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-2", pr=self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")  # a fresh review restores it

    def test_every_real_scope_kind_drops_it(self):
        for data in ({"requirements": 2}, {"size": "standard"}, {"criteria": 3, "changed": ["criteria"]},
                     {"criteria": 3, "edited": ["c1"]}, {"criteria": 3, "added": ["c3"]},
                     {"criteria": 2, "removed": ["c2"]}):
            with self.subTest(data):
                k = self.approved_then(data)
                self.ts.update(k, {"status": "IN_REVIEW"}, "jay")
                self.assertIsNone(self.verdict(k))

    def test_an_edit_before_the_approval_or_a_priority_or_due_edit_keeps_it(self):
        for label, data, after in (("older edit", {"criteria": 3}, False),
                                   ("legacy count alone", {"criteria": 3}, True),
                                   ("legacy resubmit", {"criteria": 3, "added": [], "edited": [], "removed": []}, True), ("priority", {"priority": "P1"}, True),
                                   ("due", {"dueAt": 99.0}, True),
                                   ("resubmitted", {"criteria": 3, "changed": []}, True)):
            with self.subTest(label):
                k = self.approved_then(data, edit_after=after)
                self.pl.sync_pr(k, self.pr())
                self.assertEqual(self.verdict(k), "APPROVE")
                self.assertEqual(self.status(k), "READY_TO_MERGE")

    def test_a_poll_never_demotes_a_legacy_ready_row_and_the_merge_guard_holds_it(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        tid = self.ts._id_of(k)
        uc = {x: v for x, v in self.pl._flow(tid)["userCheck"].items() if x not in ("proof", "observations", "ui", "scope")}
        self.pl._flow_set(tid, 1.0, user_check=uc)          # a pass from before CC-116
        self.edit_event(k, {"requirements": 2})              # an edit after the approval, from before CC-116
        before = (self.status(k), self.verdict(k), list(self.pl.work(k)["confirmed"]))
        n = len(self.ts.get(k)["timeline"])
        for _ in range(3):
            self.pl.sync_pr(k, self.pr())
        self.assertEqual((self.status(k), self.verdict(k), list(self.pl.work(k)["confirmed"])), before)
        self.assertEqual(len(self.ts.get(k)["timeline"]), n)    # no gate event, no demotion note
        msg = self.refused(409, self.pl.confirm, k, "merge", "jay")
        self.assertIn("proof owed", msg)


    def stale_ready(self):
        """READY_TO_MERGE on a pass that counts (scoped, with proof) and an approval older than a real edit."""
        k = self.approved_then({"requirements": 2})
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        return k

    def set_status_raw(self, k, status):
        """The row as an older build left it, without the settle a hand move would run."""
        self.pl.db.execute("UPDATE tickets SET status=? WHERE key=?", (status, k))
        self.pl.db.commit()

    def test_a_fresh_user_check_drops_the_stale_approval_and_merge_ok(self):
        k = self.stale_ready()
        self.set_status_raw(k, "IN_REVIEW")  # no hand move: the check itself is what settles it
        self.passed(k)
        self.assertIsNone(self.verdict(k))
        self.assertFalse(any(g.startswith("merge") for g in self.pl.work(k)["confirmed"]))
        self.assertEqual(self.status(k), "IN_REVIEW")

    def test_a_red_ci_poll_demotes_a_ready_row_and_the_stale_approval_goes_with_it(self):
        """The legacy demotion branch (checks not green) runs on a Ready to Merge row; its status move settles the
        stale approval and merge OK, and the fresh pass is kept."""
        k = self.stale_ready()
        self.pl.confirm(k, "merge", "jay")
        self.assertTrue(any(g.startswith("merge:") for g in self.pl.work(k)["confirmed"]))
        self.pl.sync_pr(k, dict(self.pr(), ciGreen=False))
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertIsNone(self.verdict(k))
        self.assertFalse(any(g.startswith("merge") for g in self.pl.work(k)["confirmed"]))
        self.assertTrue(any(e["kind"] == "pipeline.not_ready" for e in self.ts.get(k)["timeline"]))
        self.assertEqual(self.pl.work(k)["userCheck"]["result"], "pass")
        self.assertIsNone(self.pl._owed(self.ts._id_of(k), self.ts.get(k), head=HEAD))

    def test_a_poll_opens_no_merge_gate_on_a_stale_approval(self):
        k = self.stale_ready()
        tid = self.ts._id_of(k)
        self.pl.db.execute("UPDATE ticket_work SET gate=NULL, gate_reason=NULL WHERE ticket_id=?", (tid,))
        self.pl.db.commit()
        self.pl.sync_pr(k, self.pr())
        self.assertIsNone(self.pl.work(k)["gate"])
        self.assertEqual(self.status(k), "READY_TO_MERGE")

    def test_a_poll_does_not_promote_an_in_review_row_on_a_stale_approval(self):
        k = self.stale_ready()
        self.set_status_raw(k, "IN_REVIEW")
        for _ in range(2):
            self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual(self.verdict(k), "APPROVE")        # held, not rewritten
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-2", pr=self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")  # a fresh review lifts the hold

    def test_a_hand_move_keeps_an_approval_whose_only_newer_event_is_no_scope_proof(self):
        """The drop itself, so a bare criteria count (or a no-op list) that wrongly counted would show here."""
        for label, data in (("count alone", {"criteria": 3}),
                            ("empty id lists", {"criteria": 3, "added": [], "edited": [], "removed": []}),
                            ("no-op changed", {"criteria": 3, "changed": []}), ("priority", {"priority": "P1"})):
            with self.subTest(label):
                k = self.approved_then(data)
                self.ts.update(k, {"status": "IN_REVIEW"}, "jay")
                self.assertEqual(self.verdict(k), "APPROVE")

    def test_a_pinned_merge_while_proof_is_owed_names_jay_and_leaves_the_row(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        tid = self.ts._id_of(k)
        uc = {x: v for x, v in self.pl._flow(tid)["userCheck"].items() if x not in ("proof", "observations", "ui")}
        self.pl._flow_set(tid, 1.0, user_check=uc)          # proof owed
        ref = self.pr()["ref"]
        before = (self.status(k), self.pl.work(k)["review"], self.pl.work(k)["userCheck"])
        with mock.patch.object(self.pl, "_pin_of", return_value=ref), \
                mock.patch.object(self.pl, "pins", return_value={ref.lower(): k}):
            self.pl.pin_merged(k, ref, HEAD, "f" * 40)
            self.pl.pin_merged(k, ref, HEAD, "f" * 40)      # a replay adds nothing
        notes = [e for e in self.ts.get(k)["timeline"] if e["kind"] == "pipeline.unreviewed_merge"]
        self.assertEqual(len(notes), 1)
        text = json.dumps(notes[0])
        self.assertIn("only Jay moves", text)
        self.assertNotIn("the lead moves", text)
        self.assertEqual((self.status(k), self.pl.work(k)["review"], self.pl.work(k)["userCheck"]), before)
        self.assertIsNone(self.pl.work(k)["merge"])


class Verifying(Base):
    """A scope edit after a hand move into Verifying (or Blocked from Verify) with no merge of the reviewed PR drops the
    check, the approval and the merge OK; a recorded merge of the reviewed PR keeps them (CC-116 settle, CC-104 7)."""

    def ready(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        if self.pl.work(k)["gate"] == "merge":
            self.pl.confirm(k, "merge", "jay")
        return k

    def edit(self, k, text="A brand new criterion"):
        self.pl.define(k, "jay", ["Five comps show", "Sold dates are used", text], developer=True)

    def gone(self, k):
        w = self.pl.work(k)
        self.assertIsNone(w["userCheck"])
        self.assertIsNone(w["review"]["verdict"])
        self.assertFalse(any(g.startswith("merge:") for g in w["confirmed"]))

    def test_a_scope_edit_in_verifying_without_a_merge_drops_everything(self):
        k = self.ready()
        self.ts.update(k, {"status": "VERIFYING"}, "jay")
        self.edit(k)
        self.gone(k)

    def test_a_scope_edit_in_blocked_from_verify_drops_everything(self):
        k = self.ready()
        self.ts.update(k, {"status": "VERIFYING"}, "jay")
        self.pl.block(k, "waiting on a person", "agent:coordinator", {"what": "x", "why": "y", "action": "z"})
        self.assertEqual(self.status(k), "BLOCKED")
        self.edit(k)
        self.gone(k)

    def test_a_return_a_scope_edit_and_a_fresh_check_never_reuse_the_old_approval(self):
        k = self.ready()
        self.ts.update(k, {"status": "VERIFYING"}, "jay")
        self.edit(k)
        self.ts.update(k, {"status": "IN_REVIEW"}, "jay")
        self.passed(k)
        self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "IN_REVIEW")           # no stale APPROVE promotes it
        self.assertIsNone(self.pl.work(k)["review"]["verdict"])

    def test_a_recorded_merge_of_the_reviewed_pr_keeps_check_and_approval(self):
        k = self.ready()
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.pl.merged(k, self.pr()["ref"], "f" * 40)
        self.edit(k)
        w = self.pl.work(k)
        self.assertIsNotNone(w["userCheck"])
        self.assertEqual(w["review"]["verdict"], "APPROVE")

    def test_an_earlier_merge_of_a_different_pr_does_not_exempt_it(self):
        k = self.ready()
        self.ts.update(k, {"status": "VERIFYING"}, "jay")
        self.pl.merged(k, "JayDalool/SamVisionAI#99", "e" * 40)
        self.edit(k)
        self.gone(k)

    def test_priority_due_and_the_same_scope_drop_nothing(self):
        k = self.ready()
        self.ts.update(k, {"status": "VERIFYING"}, "jay")
        self.pl.define(k, "jay", ["Five comps show", "Sold dates are used"], priority="HIGH", due="2030-01-01",
                       developer=True)
        self.pl.define(k, "jay", ["Sold dates are used", "Five comps show"], developer=True)       # a reorder
        w = self.pl.work(k)
        self.assertIsNotNone(w["userCheck"])
        self.assertEqual(w["review"]["verdict"], "APPROVE")


def previous_user_check_owed(f, rt=None, head=None, pin=None):
    """main's user_check_owed as it stood at 3b176a9 (before CC-104), copied here so the rollback check runs on CI:
    ci.yml checks out depth 1, so reading it with `git show` skipped on every CI run."""
    if rt is not None and "userCheck" not in rt:
        return None
    uc = (f or {}).get("userCheck")
    if not isinstance(uc, dict) or uc.get("result") != "pass":
        return "none"
    if head is not None and uc.get("head") != head:
        return "head"
    if pin and str(uc.get("pr") or "").lower() != str(pin).lower():
        return "pin"
    if "scope" in uc:
        if uc["scope"] != flow.scope_digest(f):
            return "scope"
        crit = (f or {}).get("criteria") or []
        if not crit or any(not isinstance(c, dict) or c.get("state") != "pass" or c.get("head") != uc.get("head")
                           for c in crit):
            return "criteria"
    return None


class Rollback(unittest.TestCase):
    """A revert restores the previous eligibility and the enriched record still reads (no schema change): the rule as
    main had it before CC-104 counts a pass that carries proof, observations and ui keys."""

    def test_the_previous_rule_reads_an_enriched_pass(self):
        crit = [{"id": "c1", "text": "works", "state": "pass", "by": "x", "at": 1.0, "head": HEAD}]
        f = {"criteria": crit, "requirements": []}
        uc = {"result": "pass", "head": HEAD, "pr": "o/r#1", "scope": flow.scope_digest(f),
              "proof": [{"ref": "o.txt", "kind": "file", "view": None, "bytes": 4, "sha256": "a" * 64}], "ui": False,
              "observations": {"c1": "clicked it and saw it work"}}
        f["userCheck"] = uc
        self.assertIsNone(previous_user_check_owed(f, tuple(flow.STAGES), head=HEAD))
        self.assertIsNone(flow.user_check_owed(f, flow.STAGES, head=HEAD))
        json.loads(json.dumps(uc))                                  # plain JSON all the way
        self.assertEqual(previous_user_check_owed({**f, "userCheck": {**uc, "head": HEAD2}}, head=HEAD), "head")

    @unittest.skipUnless(os.path.exists(Path(__file__).resolve().parents[2] / ".git"), "no git checkout")
    def test_the_copy_is_main_s_rule_where_the_history_is_there(self):
        repo = Path(__file__).resolve().parents[2]
        r = subprocess.run(["git", "-C", str(repo), "show", "3b176a9b01699173ae243488b6955b98c9709509:server/ccd/flow.py"],
                           capture_output=True, text=True)
        if r.returncode:
            self.skipTest("the pre-CC-104 flow.py is not in this clone (a shallow CI checkout)")
        old = {}
        exec(compile(r.stdout, "old_flow.py", "exec"), old)      # noqa: S102 - our own repository's file, in a test
        crit = [{"id": "c1", "text": "works", "state": "pass", "by": "x", "at": 1.0, "head": HEAD}]
        for uc in ({"result": "pass", "head": HEAD}, {"result": "pass", "head": HEAD2}, {"result": "fail"}, None):
            f = {"criteria": crit, "requirements": [], "userCheck": uc}
            self.assertEqual(old["user_check_owed"](f, head=HEAD), previous_user_check_owed(f, head=HEAD))


class NotAnAncestor(unittest.TestCase):
    def test_the_forbidden_hunks_of_the_old_proof_branch_are_absent(self):
        """History-free (a shallow CI clone cannot answer the ancestry question): 031822f's file and label
        exemptions (policy().noBehaviour, CC-112 scope) are not in the tree."""
        ccd = Path(__file__).resolve().parents[1] / "ccd"
        for f in sorted(ccd.glob("*.py")):
            text = f.read_text()
            self.assertNotIn("noBehaviour", text, f.name)
            self.assertNotIn("NO_BEHAVIOUR_LABELS", text, f.name)

    def test_the_old_proof_branch_was_ported_by_hand_not_merged(self):
        repo = Path(__file__).resolve().parents[2]
        r = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", "031822f87935eaacee33f173f33e8f19190ffaf3"],
                           capture_output=True)
        if r.returncode:
            self.skipTest("the old branch is not in this clone")
        r = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor",
                            "031822f87935eaacee33f173f33e8f19190ffaf3", "HEAD"], capture_output=True)
        self.assertEqual(r.returncode, 1, "031822f must not be an ancestor of this branch (review 2)")


if __name__ == "__main__":
    unittest.main()
