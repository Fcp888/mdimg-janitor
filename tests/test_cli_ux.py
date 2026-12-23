import io
import json
import sys
import tempfile
import unicodedata
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mdimg_janitor import __version__
from mdimg_janitor.cli import main
from mdimg_janitor.operations import convert, dedupe_destination
from mdimg_janitor.paths import Exclusions
from mdimg_janitor.scanner import Index, Link, scan


class CliUxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "my vault"
        self.root.mkdir()

    def put(self, rel: str, data: bytes | str = b"png") -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
        return path

    def run_cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err), redirect_stdout(out):
            actual = main([str(arg) for arg in args])
        self.assertEqual(actual, code, out.getvalue() + err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_help_has_copy_paste_examples(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as exc:
            main(["--help"])
        self.assertEqual(exc.exception.code, 0)
        text = out.getvalue()
        for snippet in (
            "mdimg-janitor scan ./vault",
            "--report audit.html",
            "mdimg-janitor quarantine ./vault --apply",
            'mdimg-janitor rollback "./vault/.mdimg_quarantine/<run>/manifest.json"',
        ):
            self.assertIn(snippet, text)

    def test_version_flag(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as exc:
            main(["--version"])
        self.assertEqual(exc.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f"mdimg-janitor {__version__}")

    def test_scan_plain_prints_zero_change_reminder_and_next_commands(self):
        self.put("keep.png", b"same")
        self.put("dup.png", b"same")
        self.put("orphan.png", b"unused")
        self.put("big.png", b"b" * (160 * 1024))
        self.put("note.md", "![](old/keep.png)\n![](dup.png)\n![](big.png)\n")
        report_file = self.root / "reports" / "audit.html"

        out, err = self.run_cli(
            "scan", self.root, "--min-kb", "150", "--ignore", "*.tmp.md", "--report", report_file
        )
        self.assertEqual(err, "")
        self.assertIn("No files were changed (read-only scan).", out)
        self.assertIn(f"HTML report saved to {report_file}", out)
        self.assertIn("mdimg-janitor fix-links", out)
        self.assertIn("mdimg-janitor dedupe", out)
        self.assertIn("mdimg-janitor quarantine", out)
        self.assertIn("mdimg-janitor compress", out)
        self.assertIn("--min-kb 150", out)
        self.assertIn("--ignore", out)
        self.assertIn("*.tmp.md", out)
        self.assertNotIn("Save HTML report", out)

        json_out, json_err = self.run_cli("scan", self.root, "--min-kb", "150", "--json")
        self.assertEqual(json_err, "")
        parsed = json.loads(json_out)
        self.assertEqual(parsed["summary"]["orphan_images"], 1)

    def test_clean_vault_scan_says_clean(self):
        self.put("img.png", b"ok")
        self.put("note.md", "![](img.png)")
        out, _ = self.run_cli("scan", self.root)
        self.assertIn("No files were changed (read-only scan).", out)
        self.assertIn("Vault looks clean", out)
        self.assertNotIn("Suggested next commands:", out)

    def test_unparsed_canvas_warns_in_scan_next_steps(self):
        self.put("orphan.png", b"x")
        self.put("broken.canvas", "{bad")
        out, _ = self.run_cli("scan", self.root)
        self.assertIn("unparsed .canvas file(s) block dedupe and quarantine", out)

    def test_dry_run_and_apply_print_copy_paste_commands(self):
        self.put("orphan.png", b"x")
        dry_out, _ = self.run_cli("quarantine", self.root, "--ignore", "exports/**")
        self.assertIn("DRY RUN", dry_out)
        self.assertIn("No files were changed. Run this to apply:", dry_out)
        self.assertIn("mdimg-janitor quarantine", dry_out)
        self.assertIn("--ignore", dry_out)
        self.assertIn("--apply", dry_out)
        self.assertNotIn("Manifest", dry_out)

        apply_out, _ = self.run_cli("quarantine", self.root, "--ignore", "exports/**", "--apply")
        self.assertIn("Changes applied. To undo this batch safely:", apply_out)
        self.assertIn("mdimg-janitor rollback", apply_out)
        manifest_line = apply_out.strip().splitlines()[-1]
        self.assertTrue(manifest_line.startswith("Manifest  "), apply_out)
        manifest = Path(manifest_line.split("Manifest  ", 1)[1].strip())
        self.assertTrue(manifest.is_file())

        noop_dry, _ = self.run_cli("quarantine", self.root)
        self.assertIn("Nothing to change", noop_dry)
        noop_apply, _ = self.run_cli("quarantine", self.root, "--apply")
        self.assertIn("No files were changed", noop_apply)
        self.assertNotIn("Manifest", noop_apply)

        undo_out, _ = self.run_cli("rollback", manifest)
        self.assertIn("Archives were kept in place as a safety copy.", undo_out)

    def test_friendly_error_messages_without_tracebacks(self):
        missing = self.root / "nope"
        _, err = self.run_cli("scan", missing, code=1)
        self.assertIn("Vault path not found:", err)
        self.assertNotIn("Traceback", err)

        note = self.put("single.md", "hi")
        _, err = self.run_cli("scan", note, code=1)
        self.assertIn("Expected a vault folder, got a file:", err)

        existing_report = self.put("audit.html", "<html></html>")
        _, err = self.run_cli("scan", self.root, "--report", existing_report, code=1)
        self.assertIn("Report file already exists:", err)

        missing_manifest = self.root / ".mdimg_quarantine" / "20260101T000000Z-0123456789" / "manifest.json"
        _, err = self.run_cli("rollback", missing_manifest, code=1)
        self.assertIn("Manifest file not found:", err)

        bad_manifest = self.put(".mdimg_quarantine/20260101T000000Z-0123456789/manifest.json", "{broken")
        _, err = self.run_cli("rollback", bad_manifest, code=1)
        self.assertIn("Manifest is corrupted or unreadable", err)

        bad_manifest.write_text(
            json.dumps({
                "version": 1,
                "action": "quarantine",
                "state": "rolled_back",
                "root": str(self.root),
                "changes": [{"path": "a.png", "before": "0" * 64, "after": None}],
            }),
            encoding="utf-8",
        )
        _, err = self.run_cli("rollback", bad_manifest, code=1)
        self.assertIn("already rolled back", err)

        with patch("mdimg_janitor.cli.scan", side_effect=PermissionError(13, "denied", str(self.root))):
            _, err = self.run_cli("scan", self.root, code=1)
        self.assertIn("Permission denied:", err)
        self.assertIn("Close editors or sync clients", err)

    def test_compress_labels_readonly_ref_separately(self):
        self.put("assets/cover.png", b"\x89PNG\r\n\x1a\n" + b"x" * 2048)
        self.put("note.md", "---\ncover: assets/cover.png\n---\n")
        audit = scan(self.root, min_bytes=100)
        out = io.StringIO()
        with redirect_stdout(out):
            convert(audit, lambda *a: b"RIFF\x10\x00\x00\x00WEBP" + b"0" * 16, 80, None, None)
        self.assertIn("Skip (read-only reference)  assets/cover.png", out.getvalue())
        self.assertNotIn("Skip (unresolved reference)  assets/cover.png", out.getvalue())

    def test_dedupe_destination_handles_nfd_basename_collision(self):
        nfc_name = unicodedata.normalize("NFC", "café.png")
        nfd_name = unicodedata.normalize("NFD", "café.png")
        index = Index([nfc_name, f"sub/{nfc_name}"], Exclusions())
        link = Link("sub/note.md", 1, "wiki", 0, 8, "old.png", "old.png", "ok", (nfd_name,))
        self.assertEqual(dedupe_destination(link, nfd_name, index, "![[old.png]]"), "/" + nfd_name)

    def test_compress_apply_hint_preserves_flags(self):
        self.put("shot.png", b"x" * (160 * 1024))
        with patch("mdimg_janitor.operations.encoder", return_value=("mock", lambda *a: b"RIFF1234WEBPdata")):
            out, _ = self.run_cli(
                "compress", self.root, "--min-kb", "150", "--quality", "75", "--resize", "1200", "--ignore", "*.bak"
            )
        self.assertIn("--min-kb 150", out)
        self.assertIn("--to webp --quality 75 --resize 1200", out)
        self.assertIn("--ignore", out)
        self.assertIn("--apply", out)
        if sys.platform == "win32":
            self.assertIn(f'"{self.root}"', out)


if __name__ == "__main__":
    unittest.main()
