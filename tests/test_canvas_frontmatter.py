import json
from pathlib import Path
import tempfile
import unittest

from mdimg_janitor.operations import convert, quarantine
from mdimg_janitor.scanner import scan


class CanvasAndFrontmatterTests(unittest.TestCase):
    def test_canvas_and_frontmatter_protect_from_quarantine_and_compression(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "assets"
            assets.mkdir()
            for name in ("board.png", "cover.png", "banner.jpg", "unused.png"):
                (assets / name).write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 2048)

            (root / "note.md").write_text(
                "---\n"
                "title: Demo\n"
                "cover: \"[[cover.png]]\"\n"
                "images:\n"
                "  - ./assets/banner.jpg\n"
                "---\n"
                "\n# Body without inline image\n",
                encoding="utf-8",
            )
            (root / "map.canvas").write_text(
                json.dumps({
                    "nodes": [
                        {"id": "1", "type": "file", "file": "assets/board.png"},
                        {"id": "2", "type": "file", "file": "assets/missing-card.png"},
                        {"id": "3", "type": "text", "text": "hello"},
                    ],
                    "edges": [],
                }),
                encoding="utf-8",
            )

            audit = scan(root, min_bytes=100)
            self.assertEqual(audit.orphans, ["assets/unused.png"])
            rep = audit.report()
            self.assertEqual(rep["summary"]["canvas_files"], 1)
            self.assertEqual(rep["summary"]["frontmatter_images"], 2)
            self.assertEqual(rep["summary"]["broken_links"], 1)
            self.assertEqual(rep["broken"][0]["kind"], "canvas")

            # Compression must skip assets referenced by read-only canvas/frontmatter refs.
            called = []

            def fake_encode(path, quality, width):
                called.append(path.name)
                return b"RIFF\x10\x00\x00\x00WEBP" + b"0" * 16

            convert(audit, fake_encode, 80, None, None)
            self.assertEqual(called, ["unused.png"])

    def test_malformed_canvas_blocks_quarantine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "orphan.png").write_bytes(b"123")
            (root / "broken.canvas").write_text("{not valid json", encoding="utf-8")
            audit = scan(root)
            self.assertEqual(audit.unparsed_canvases, ["broken.canvas"])
            with self.assertRaisesRegex(ValueError, "broken.canvas"):
                quarantine(audit, apply=False)


if __name__ == "__main__":
    unittest.main()
