import codecs
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

from mdimg_janitor import operations, transaction
from mdimg_janitor.cli import main
from mdimg_janitor.compress import encoder
from mdimg_janitor.paths import LIMIT
from mdimg_janitor.scanner import scan

try:
    from PIL import Image, features
    WEBP = features.check("webp")
except ImportError:
    WEBP = False


class Vault(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "笔记 2026"
        self.root.mkdir()

    def put(self, rel, data=b"png"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err), redirect_stdout(out):
            actual = main([str(arg) for arg in args])
        self.assertEqual(actual, code, out.getvalue() + err.getvalue())
        return out.getvalue() if not code else err.getvalue()

    def apply(self, command, *args):
        out = self.cli(command, self.root, *args, "--apply")
        path = Path(out.split("Manifest  ")[-1].strip())
        self.assertTrue(path.is_file(), out)
        return path

    def undo(self, manifest):
        self.cli("rollback", manifest)
        self.assertEqual(json.loads(manifest.read_bytes())["state"], "rolled_back")


class ScannerTests(Vault):
    def test_clickable_thumbnail_protects_both_images(self):
        self.put("thumb.png")
        self.put("full.png")
        self.put("page.md", "[![Preview](thumb.png)](full.png)")
        self.assertFalse(scan(self.root).orphans)

    def test_escaped_and_percent_encoded_characters(self):
        self.put("file (1).png")
        self.put("abc#图.png")
        self.put("a & b.png")
        self.put("n.md", r"""![a](file\ \(1\).png)
![](abc%23%E5%9B%BE.png#crop)
<img src="a &amp; b.png">""")
        self.assertFalse(scan(self.root).broken)
        self.assertFalse(scan(self.root).orphans)

    def test_paths_and_titles(self):
        file = "笔记.assets/图 1(新).png"
        self.put("sub/" + file)
        self.put("sub/笔记.md", f'''![a [b]](<./{file}> "title")
![b]({quote(file)} 'title')
![c](笔记.assets\\图%201(新).png "hey")
![d](../sub/{file})
![e](/sub/{file})
[ref]: <{file}> "caption"
![z][ref]
<IMG alt=">" data-src="missing.png" SRC='{file}'/>
![[图 1(新).png|300]]
![[sub/{file}#anchor]]
[[{file}]]
[download]({quote(file)})
''')
        audit = scan(self.root)
        self.assertEqual(len(audit.links), 11)
        self.assertEqual(audit.broken, [])
        self.assertEqual(audit.orphans, [])

    def test_ignore_literal_regions(self):
        self.put("x.md", """~~~html
<!--
![example](1.png)
~~~~
    `` ` ![[2.png]] ` ``
<!--
```
<img src='3.png'>
-->
````markdown
```
[ref]: foo.png
````
`code
![code](4.png)`
![live](5.png)
~~~
![open fence](6.png)""")
        self.assertEqual([b.raw for b in scan(self.root).broken], ["5.png"])

    def test_remote_and_data(self):
        self.put("note.md", """![](http://x/a)
![](https://x/b.png?q=foo)
<img src="data:image/png;base64,abc">
![](//cdn/img)
[docs](https://example.org)
![[Chapter#heading]]
![[manual.pdf]]
""")
        report = scan(self.root).report()
        self.assertEqual(report["summary"]["remote_images"], 4)
        self.assertFalse(report["broken"])

    def test_duplicates_and_threshold(self):
        payload = b"x" * (LIMIT + 1)
        for name in ("a.png", "b.jpg", "c.gif"):
            self.put(name, payload)
        self.put("small.png", payload[:-1])
        report = scan(self.root).report()
        self.assertEqual(report["summary"]["wasted_bytes"], 2 * len(payload))
        self.assertEqual(report["duplicates"][0]["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(len(report["oversized"]), 3)

    def test_scan_min_kb_is_inclusive(self):
        size = 150 * 1024
        self.put("small.jpg", b"x" * (size - 1))
        self.put("shot.png", b"x" * size)
        page = self.root / "audit.html"
        report = json.loads(self.cli("scan", self.root, "--min-kb", 150, "--json", "--report", page))
        self.assertEqual(report["min_bytes"], size)
        self.assertEqual(report["summary"]["local_images"], 2)
        self.assertEqual(report["oversized"], [{"path": "shot.png", "bytes": size}])
        self.assertIn("At least 150 KiB", page.read_text(encoding="utf-8"))
        self.assertIn("At least 150 KiB", self.cli("scan", self.root, "--min-kb", 150))

    def test_scan_min_bytes(self):
        self.put("empty.png", b"")
        self.put("tiny.jpg", b"abc")
        for minimum, count in ((0, 2), (3, 1), (4, 0)):
            with self.subTest(minimum=minimum):
                report = json.loads(self.cli("scan", self.root, "--min-bytes", minimum, "--json"))
                self.assertEqual(report["summary"]["oversized_images"], count)

    def test_negative_thresholds_rejected(self):
        for command in ("scan", "compress"):
            for flag in ("--min-kb", "--min-bytes"):
                with self.subTest(command=command, flag=flag):
                    err = self.cli(command, self.root, flag, -1, code=1)
                    self.assertIn("non-negative", err)

    def test_ignores(self):
        for folder in (".git", ".trash", "node_modules", ".obsidian", ".mdimg_backup",
                       ".mdimg_quarantine", "cache", "a/cache", "other"):
            self.put(folder + "/x.png")
            self.put(folder + "/n.md", "![[oops.png]]")
        self.put("ok.jpg")
        report = json.loads(self.cli("scan", self.root, "--json", "--ignore", "cache",
                                     "--ignore", "other/**"))
        self.assertEqual(report["orphans"], ["ok.jpg"])
        self.assertEqual(report["summary"]["notes"], 0)

    def test_traversal_is_never_repaired(self):
        self.put("a.png")
        source = self.put("foo.md", r"""![](../a.png)
![](%2e%2e%2fa.png)
![[../a.png]]
<img src="C:\temp\a.png">""")
        audit = scan(self.root)
        self.assertEqual([b.status for b in audit.broken], ["unsafe"] * 4)
        before = source.read_bytes()
        self.cli("fix-links", self.root, "--apply")
        self.assertEqual(source.read_bytes(), before)

    def test_ignore_does_not_retarget_existing_links(self):
        self.put("private/a.png")
        self.put("public/a.png")
        note = self.put("sub/n.md", "![](../private/a.png)")
        self.cli("fix-links", self.root, "--ignore", "private/**", "--apply")
        self.assertEqual(note.read_bytes(), b"![](../private/a.png)")

    def test_symlink_is_not_followed(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "x.jpg").write_bytes(b"outside")
        try:
            (self.root / "link").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Symlink creation unavailable")
        self.assertFalse(scan(self.root).assets)
        (self.root / ".mdimg_backup").symlink_to(outside, target_is_directory=True)
        self.put("img.png")
        self.put("ref.md", "![](missing/img.png)")
        self.cli("fix-links", self.root, "--apply", code=1)
        self.assertEqual(len(list(outside.iterdir())), 1)

    def test_json_and_html_are_safe(self):
        self.put("n.md", "![](%3Cscript%3E.png)\n<img src=\"<script>.png\">")
        report = self.root / "dashboard.html"
        result = json.loads(self.cli("scan", self.root, "--report", report, "--json"))
        self.assertEqual(result["summary"]["broken_links"], 2)
        page = report.read_text(encoding="utf-8")
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)
        self.cli("scan", self.root, "--report", report, code=1)


class ActionTests(Vault):
    def test_quarantine_and_rollback(self):
        orphan = self.put("sub/img.png")
        used = self.put("sub/keep.png")
        self.put("x.md", "![[keep.png|200]]")
        for args in ([], ["--dry-run"]):
            self.assertIn("DRY RUN", self.cli("quarantine", self.root, *args))
            self.assertTrue(orphan.exists())
            self.assertFalse((self.root / ".mdimg_quarantine").exists())
        manifest = self.apply("quarantine")
        self.assertTrue(used.exists())
        self.assertFalse(orphan.exists())
        self.assertEqual((manifest.parent / "files/sub/img.png").read_bytes(), b"png")
        self.assertEqual(scan(self.root).orphans, [])
        self.undo(manifest)
        self.assertEqual(orphan.read_bytes(), b"png")
        self.cli("rollback", manifest, code=1)

    def test_fix_multiple_formats_preserve_bom_crlf(self):
        self.put("新 图/图 1.png")
        self.put("assets/B.jpg")
        text = ('![x](old/图%201.png?x=1#tag "t")\r\n'
                '![[missing/B.png#anchor|300]]\r\n'
                '[id]: old/B.png "t"\r\n'
                '<img src="../gone/B.png">\r\n'
                '![missing](nowhere.jpg)')
        before = codecs.BOM_UTF8 + text.encode()
        note = self.put("sub/x.md", before)
        self.cli("fix-links", self.root)
        self.assertEqual(note.read_bytes(), before)
        manifest = self.apply("fix-links")
        expected = text.replace("old/图%201.png", quote("../新 图/图 1.png")).replace(
            "missing/B.png", "assets/B.jpg").replace("old/B.png", "../assets/B.jpg").replace(
            "../gone/B.png", "../assets/B.jpg")
        self.assertEqual(note.read_bytes(), codecs.BOM_UTF8 + expected.encode())
        self.undo(manifest)
        self.assertEqual(note.read_bytes(), before)

    def test_utf16_and_backslash(self):
        self.put("new/item.png")
        note = self.put("n.md", codecs.BOM_UTF16_BE + r"![](old\item.png)".encode("utf-16-be"))
        self.apply("fix-links")
        self.assertEqual(note.read_bytes().decode("utf-16"), r"![](new\item.png)")

    def test_invalid_encoding_blocks_quarantine(self):
        self.put("bad.md", b"\xff\x81")
        self.put("a.jpg")
        self.assertIn("UTF-8", self.cli("quarantine", self.root, "--apply", code=1))
        self.assertTrue((self.root / "a.jpg").exists())

    def test_ambiguous_and_repairable_are_protected(self):
        for path in ("one/img.png", "two/img.png", "three/test.jpg"):
            self.put(path)
        note = self.put("note.md", "![[img.png]] ![](lost/img.png) ![](lost/test.png)")
        self.assertEqual(scan(self.root).orphans, [])
        self.assertIn("ambiguous", self.cli("fix-links", self.root, "--apply"))
        self.assertEqual(note.read_bytes(), b"![[img.png]] ![](lost/img.png) ![](three/test.jpg)")

    def test_rollback_conflict_preflights_all(self):
        self.put("photo.png")
        first = self.put("a.md", "![](old/photo.png)")
        last = self.put("z.md", "![](old/photo.png)")
        manifest = self.apply("fix-links")
        first.write_text("user edits", encoding="utf-8")
        self.cli("rollback", manifest, code=1)
        self.assertEqual(first.read_bytes(), b"user edits")
        self.assertEqual(last.read_bytes(), b"![](photo.png)")

    def test_rollback_rejects_corrupt_archive_and_collision(self):
        file = self.put("a.png")
        manifest = self.apply("quarantine")
        file.write_bytes(b"new")
        self.cli("rollback", manifest, code=1)
        self.assertEqual(file.read_bytes(), b"new")
        file.unlink()
        (manifest.parent / "files/a.png").write_bytes(b"tampered")
        self.cli("rollback", manifest, code=1)
        self.assertFalse(file.exists())

    def test_malicious_manifest_paths(self):
        self.put("a.png")
        manifest = self.apply("quarantine")
        doc = json.loads(manifest.read_bytes())
        for bad in ("../escape.png", "/var/x.png", "C:/x.png", r"..\x.png", ".git/x.png"):
            doc["changes"][0]["path"] = bad
            manifest.write_text(json.dumps(doc), encoding="utf-8")
            self.assertIn("Unsafe", self.cli("rollback", manifest, code=1))

    def test_transaction_recovers_mid_write_failure(self):
        self.put("new/img.png")
        for name in ("a.md", "b.md"):
            self.put(name, "![](img.png)")
        publish = transaction.publish

        def fail_second(path, data, **kwargs):
            if path.name == "b.md":
                raise OSError("simulated write error")
            publish(path, data, **kwargs)

        with patch.object(transaction, "publish", side_effect=fail_second):
            self.assertIn("Rolled back", self.cli("fix-links", self.root, "--apply", code=1))
        for name in ("a.md", "b.md"):
            self.assertEqual((self.root / name).read_bytes(), b"![](img.png)")

    def test_lock_refuses_second_writer(self):
        lock = self.put(".mdimg.lock", b"other process")
        self.cli("quarantine", self.root, "--apply", code=1)
        self.assertEqual(lock.read_bytes(), b"other process")

    def test_prepared_transaction_recovers_partial_changes(self):
        first = self.put("one.png", b"one")
        second = self.put("two.jpg", b"two")
        manifest = self.apply("quarantine")
        doc = json.loads(manifest.read_bytes())
        doc["state"] = "prepared"
        manifest.write_text(json.dumps(doc), encoding="utf-8")
        first.write_bytes(b"one")
        self.undo(manifest)
        self.assertEqual(first.read_bytes(), b"one")
        self.assertEqual(second.read_bytes(), b"two")

    def test_reparse_point_refused_even_without_symlink_privileges(self):
        self.put("img.jpg")
        self.put("n.md", "![](bad/img.jpg)")
        with patch("mdimg_janitor.paths.redirected", side_effect=lambda p: p.name == ".mdimg_backup"):
            err = self.cli("fix-links", self.root, "--apply", code=1)
        self.assertIn("junction", err)
        self.assertFalse((self.root / ".mdimg_backup").exists())


class DedupeTests(Vault):
    def test_preview_apply_and_rollback_multiple_formats(self):
        keep = self.put("a.png")
        copy = self.put("copies/old image.jpg")
        extra = self.put("unused.gif")
        source = ('![x](../copies/old%20image.jpg?q=1#crop "title")\r\n'
                  '![[old image.jpg#anchor|300]] [[copies/old image.jpg]]\r\n'
                  '<img src="/copies/old image.jpg" alt="demo">\r\n'
                  '`![[old image.jpg]]` <!-- ![](../copies/old image.jpg) -->\r\n')
        before = codecs.BOM_UTF8 + source.encode()
        note = self.put("sub/x.md", before)
        other = self.put("y.markdown", '![](a.png)\n[ref]: <./copies/old image.jpg> "title"')
        original = other.read_bytes()
        for args in ([], ["--dry-run"]):
            out = self.cli("dedupe", self.root, *args)
            self.assertIn("DRY RUN", out)
            self.assertIn("Keep  a.png", out)
            self.assertEqual(out.count("Rewrite  "), 5)
            self.assertIn("sub/x.md:1  ../copies/old%20image.jpg -> ../a.png", out)
            self.assertIn("y.markdown:2", out)
            for path in ("copies/old image.jpg", "unused.gif"):
                self.assertIn(f".mdimg_quarantine/<run>/files/{path}", out)
            self.assertEqual(note.read_bytes(), before)
            self.assertEqual(other.read_bytes(), original)
            self.assertTrue(copy.exists() and extra.exists())
            self.assertFalse((self.root / ".mdimg_quarantine").exists())
            self.assertFalse((self.root / ".mdimg.lock").exists())

        manifest = self.apply("dedupe")
        self.assertEqual(manifest.parents[1], self.root / ".mdimg_quarantine")
        doc = json.loads(manifest.read_bytes())
        self.assertEqual(doc["action"], "dedupe")
        self.assertEqual({c["path"] for c in doc["changes"]},
                         {"sub/x.md", "y.markdown", "copies/old image.jpg", "unused.gif"})
        self.assertEqual((manifest.parent / "files/copies/old image.jpg").read_bytes(), b"png")
        self.assertEqual(keep.read_bytes(), b"png")
        self.assertFalse(copy.exists() or extra.exists())
        expected = ('![x](../a.png?q=1#crop "title")\r\n'
                    '![[a.png#anchor|300]] [[a.png]]\r\n'
                    '<img src="/a.png" alt="demo">\r\n'
                    '`![[old image.jpg]]` <!-- ![](../copies/old image.jpg) -->\r\n')
        self.assertEqual(note.read_bytes(), codecs.BOM_UTF8 + expected.encode())
        self.assertEqual(other.read_bytes(), b'![](a.png)\n[ref]: <./a.png> "title"')
        self.assertFalse(scan(self.root).broken)
        self.assertNotIn("Manifest", self.cli("dedupe", self.root, "--apply"))
        self.undo(manifest)
        self.assertEqual(note.read_bytes(), before)
        self.assertEqual(other.read_bytes(), original)
        self.assertEqual(copy.read_bytes(), extra.read_bytes())
        self.assertEqual(copy.read_bytes(), keep.read_bytes())

    def test_shortest_referenced_then_lexical_and_orphan_fallback(self):
        for name in ("a.png", "aa/long.png", "zz.png", "yy.png"):
            self.put(name)
        self.put("unused.png", b"other")
        self.put("b.jpg", b"other")
        note = self.put("links.md", "![](zz.png) ![[aa/long.png]] [file](yy.png)")
        self.apply("dedupe")
        self.assertEqual(set(scan(self.root).assets), {"yy.png", "b.jpg"})
        self.assertEqual(note.read_bytes(), b"![](yy.png) ![[yy.png]] [file](yy.png)")

    def test_readonly_preferred_and_all_protected_copies_survive(self):
        for name in ("a.png", "assets/board.png", "assets/cover-long.png"):
            self.put(name)
        self.put("b.jpg", b"banner")
        self.put("assets/banner.jpg", b"banner")
        board = self.put("map.canvas", '{"nodes":[{"type":"file","file":"assets/board.png"}]}')
        header = ('---\ncover: "[[assets/cover-long.png]]"\n'
                  'images:\n  - ./assets/banner.jpg\n---\n')
        note = self.put("note.md", header + "![](a.png) ![[b.jpg]]")
        original = board.read_bytes()
        manifest = self.apply("dedupe")
        self.assertEqual(set(scan(self.root).assets),
                         {"assets/board.png", "assets/cover-long.png", "assets/banner.jpg"})
        self.assertEqual(board.read_bytes(), original)
        self.assertEqual(note.read_bytes(), (header + "![](assets/board.png) ![[assets/banner.jpg]]").encode())
        self.assertNotIn("Manifest", self.cli("dedupe", self.root, "--apply"))
        self.undo(manifest)
        self.assertEqual(note.read_bytes(), (header + "![](a.png) ![[b.jpg]]").encode())

    def test_frontmatter_embeds_in_custom_fields_stay_readonly(self):
        self.put("assets/header.png")
        self.put("a.png")
        note = self.put("n.md", '---\ncustom: "![[assets/header.png]]"\n---\n![](a.png)')
        self.apply("dedupe")
        self.assertEqual(note.read_bytes(), b'---\ncustom: "![[assets/header.png]]"\n---\n![](assets/header.png)')

    def test_only_protected_duplicates_make_no_transaction(self):
        for name in ("a.png", "b.png", "c.png", "one/x.png", "two/x.png"):
            self.put(name)
        header = '---\ncover: "a.png" # main\nimages:\n- b.png\n- c.png\n---\n'
        note = self.put("note.md", header)
        self.put("map.canvas", '{"nodes":[{"type":"file","file":"x.png"}]}')
        out = self.cli("dedupe", self.root, "--apply")
        self.assertNotIn("Manifest", out)
        self.assertIn("Skip (read-only reference)", out)
        self.assertIn("Skip (unresolved reference)", out)
        self.assertEqual(note.read_bytes(), header.encode())
        self.assertEqual(len(scan(self.root).assets), 5)
        self.assertFalse((self.root / ".mdimg_quarantine").exists())

    def test_wiki_basename_collision_and_unquoted_html(self):
        self.put("a b.png")
        self.put("other/a b.png", b"different")
        self.put("duplicate.png")
        self.put("map.canvas", '{"nodes":[{"type":"file","file":"/a b.png"}]}')
        note = self.put("sub/n.md", "![[duplicate.png]] ![[../duplicate.png]] <img src=../duplicate.png>")
        self.apply("dedupe")
        self.assertEqual(note.read_bytes(), b"![[/a b.png]] ![[../a b.png]] <img src=../a%20b.png>")
        self.assertEqual([link.targets for link in scan(self.root).links], [("a b.png",)] * 3)

    def test_no_abbreviated_apply(self):
        self.put("a.png")
        self.put("b.png")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            main(["dedupe", str(self.root), "--app"])
        self.assertEqual(exc.exception.code, 2)
        self.assertTrue((self.root / "b.png").exists())

    def test_broken_and_ambiguous_candidates_untouched(self):
        for path in ("one/x.png", "two/x.png", "three/test.jpg", "a.png", "duplicate.png"):
            self.put(path)
        note = self.put("note.md", "![[x.png]] ![](lost/test.png) ![](three/test.jpg) ![](a.png)")
        before = note.read_bytes()
        broken = scan(self.root).broken
        self.assertEqual([link.status for link in broken], ["ambiguous", "repairable"])
        out = self.cli("dedupe", self.root, "--apply")
        self.assertIn("Skip (unresolved reference)", out)
        audit = scan(self.root)
        self.assertEqual(audit.broken, broken)
        self.assertEqual(set(audit.assets), {"one/x.png", "two/x.png", "three/test.jpg", "a.png"})
        self.assertEqual(note.read_bytes(), before)

    def test_unparsed_canvas_refuses_entire_batch(self):
        self.put("a.png")
        self.put("copy.png")
        note = self.put("note.md", "![](a.png) ![](copy.png)")
        self.put("broken.canvas", "{bad")
        for args in ([], ["--apply"]):
            self.assertIn("broken.canvas", self.cli("dedupe", self.root, *args, code=1))
        self.assertTrue((self.root / "copy.png").exists())
        self.assertEqual(note.read_bytes(), b"![](a.png) ![](copy.png)")
        self.assertFalse((self.root / ".mdimg_quarantine").exists())
        self.assertFalse((self.root / ".mdimg.lock").exists())

    def test_different_bytes_and_ignored_files_no_transaction(self):
        self.put("a.png", b"ab")
        self.put("other/a.png", b"ac")
        self.put("unique.png", b"abc")
        copy = self.put("private/copy.png", b"ab")
        self.put("bad.canvas", "{")
        out = self.cli("dedupe", self.root, "--ignore", "private/**", "--ignore", "*.canvas", "--apply")
        self.assertNotIn("Manifest", out)
        self.assertFalse((self.root / ".mdimg_quarantine").exists())
        self.assertEqual(copy.read_bytes(), b"ab")
        self.assertEqual(len(scan(self.root).assets), 4)

    def test_changed_survivor_aborts_before_commit(self):
        keep = self.put("a.png")
        copy = self.put("copy.png")
        note = self.put("note.md", "![](a.png) ![](copy.png)")
        audit = scan(self.root)
        keep.write_bytes(b"new")
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "Integrity conflict"):
            operations.dedupe(audit, apply=True)
        self.assertEqual(copy.read_bytes(), b"png")
        self.assertEqual(note.read_bytes(), b"![](a.png) ![](copy.png)")
        self.assertFalse((self.root / ".mdimg_quarantine").exists())

    def test_rollback_conflict_does_not_partially_restore(self):
        self.put("a.png")
        copy = self.put("b.png")
        note = self.put("note.md", "![](a.png) ![](b.png)")
        manifest = self.apply("dedupe")
        note.write_bytes(b"user edits")
        self.assertIn("Integrity conflict", self.cli("rollback", manifest, code=1))
        self.assertEqual(note.read_bytes(), b"user edits")
        self.assertFalse(copy.exists())

    def test_failure_during_quarantine_recovers_note_and_first_copy(self):
        self.put("a.png")
        first = self.put("b.png")
        second = self.put("c.png")
        note = self.put("note.md", "![](a.png) ![](b.png) ![](c.png)")
        before = note.read_bytes()
        unlink = Path.unlink

        def fail_second(path, *args, **kwargs):
            if path == second:
                self.assertFalse(first.exists())
                self.assertNotEqual(note.read_bytes(), before)
                raise OSError("simulated quarantine error")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_second):
            err = self.cli("dedupe", self.root, "--apply", code=1)
        self.assertIn("simulated quarantine error", err)
        self.assertIn("Rolled back", err)
        self.assertEqual(note.read_bytes(), before)
        self.assertEqual(first.read_bytes(), second.read_bytes())


class CompressionTests(Vault):
    def test_unparsed_canvas_blocks_compress(self):
        self.put("shot.png", b"x" * (1024 * 1024 + 1))
        note = self.put("note.md", "![](shot.png)")
        self.put("broken.canvas", "{bad")
        for args in ([], ["--apply"]):
            self.assertIn("broken.canvas", self.cli("compress", self.root, *args, code=1))
        self.assertTrue((self.root / "shot.png").exists())
        self.assertEqual(note.read_bytes(), b"![](shot.png)")
        self.assertFalse((self.root / ".mdimg_quarantine").exists())
        self.assertFalse((self.root / ".mdimg.lock").exists())

    def test_compress_min_kb_and_bytes(self):
        size = 150 * 1024
        small = self.put("small.jpg", b"x" * (size - 1))
        shot = self.put("shot.png", b"x" * size)
        note = self.put("n.md", "![](small.jpg) ![](shot.png)")
        encode = Mock(return_value=b"RIFF1234WEBPdata")
        with patch("mdimg_janitor.operations.encoder", return_value=("mock", encode)):
            self.cli("compress", self.root)
            encode.assert_not_called()
            self.cli("compress", self.root, "--min-bytes", size)
            encode.assert_called_once_with(shot, 82, None)
            self.assertTrue(shot.exists())
            manifest = self.apply("compress", "--min-kb", 150)
        self.assertTrue(small.exists())
        self.assertTrue(shot.with_suffix(".webp").exists())
        self.assertEqual(note.read_bytes(), b"![](small.jpg) ![](shot.webp)")
        self.undo(manifest)
        self.assertTrue(shot.exists())

    def test_new_webp_ambiguity_aborts_batch(self):
        self.put("left/x.jpg", b"j" * (LIMIT + 1))
        self.put("right/x.webp")
        self.put("both.md", "![[x.webp]] ![](left/x.jpg)")
        with patch("mdimg_janitor.operations.encoder", return_value=("mock", lambda *a: b"RIFF1234WEBPdata")):
            self.assertIn("Unsafe rewrite", self.cli("compress", self.root, "--apply", code=1))
        self.assertFalse((self.root / "left/x.webp").exists())
        self.assertTrue((self.root / "left/x.jpg").exists())

    def test_changed_webp_prevents_any_restore(self):
        self.put("a.jpg", b"a" * (LIMIT + 1))
        self.put("b.jpg", b"b" * (LIMIT + 1))
        note = self.put("n.md", "![](a.jpg) ![](b.jpg)")
        with patch("mdimg_janitor.operations.encoder",
                   return_value=("mock", lambda p, *a: b"RIFF1234WEBP" + p.name.encode())):
            manifest = self.apply("compress")
        self.assertEqual((self.root / "b.webp").read_bytes(), b"RIFF1234WEBPb.jpg")
        self.put("a.webp", b"changed")
        self.cli("rollback", manifest, code=1)
        self.assertEqual(note.read_bytes(), b"![](a.webp) ![](b.webp)")
        self.assertFalse((self.root / "b.jpg").exists())

    @unittest.skipUnless(WEBP, "Pillow WebP unavailable")
    def test_real_conversion_and_round_trip(self):
        photo = self.put("media/图 1.png")
        Image.new("RGB", (800, 500), "blue").save(photo, compress_level=0)
        before = photo.read_bytes()
        self.assertGreater(len(before), LIMIT)
        source = ('![x](media/%E5%9B%BE%201.png "t")\r\n'
                  '![[图 1.png#x|300]]\r\n<img src="media/图 1.png">')
        note = self.put("note.md", source)
        other = self.put("sub/other.md", "[x]: ../media/图%201.png")
        self.cli("compress", self.root, "--format", "webp", "--quality", "82")
        self.assertTrue(photo.exists())
        self.assertFalse(photo.with_suffix(".webp").exists())
        manifest = self.apply("compress", "--to", "webp", "--resize", "400")
        webp = photo.with_suffix(".webp")
        self.assertFalse(photo.exists())
        self.assertLess(webp.stat().st_size, len(before))
        with Image.open(webp) as image:
            self.assertEqual(image.size, (400, 250))
        self.assertEqual(note.read_bytes(), source.replace(".png", ".webp").encode())
        self.assertTrue(other.read_bytes().endswith(b".webp"))
        self.assertFalse(scan(self.root).broken)
        self.undo(manifest)
        self.assertFalse(webp.exists())
        self.assertEqual(photo.read_bytes(), before)
        self.assertEqual(note.read_bytes(), source.encode())
        self.assertTrue(other.read_bytes().endswith(b".png"))

    def test_collisions_and_non_smaller_outputs(self):
        for name in ("a.png", "a.JPG", "b.jpeg", "c.png"):
            self.put(name, b"0" * (LIMIT + 1))
        existing = self.put("b.webp")
        encode = Mock(return_value=b"RIFF1234WEBP" + b"0" * (LIMIT - 11))
        with patch("mdimg_janitor.operations.encoder", return_value=("mock", encode)):
            out = self.cli("compress", self.root, "--apply")
        self.assertIn("no savings", out)
        self.assertEqual(encode.call_count, 1)
        self.assertEqual(existing.read_bytes(), b"png")
        self.assertFalse((self.root / "c.webp").exists())

    def test_missing_backend(self):
        with patch.dict("sys.modules", {"PIL": None}), patch("os.get_exec_path", return_value=[]):
            self.assertIn("cwebp", self.cli("compress", self.root, code=1))

    def test_cwebp_fallback(self):
        exe = self.put("cwebp.exe" if os.name == "nt" else "cwebp")
        exe.chmod(0o755)
        with patch.dict("sys.modules", {"PIL": None}), patch("os.get_exec_path", return_value=[str(self.root)]):
            name, encode = encoder()
        self.assertEqual(name, "cwebp")
        with patch("subprocess.run", return_value=Mock(returncode=0, stdout=b"webp")) as run:
            self.assertEqual(encode(self.root / "x.png", 71, 300), b"webp")
            self.assertEqual(run.call_args.args[0][:7], [str(exe), "-quiet", "-q", "71", "-resize", "300", "0"])
