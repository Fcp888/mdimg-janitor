"""Command line entry point."""

import argparse
import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

from . import operations
from .report import dashboard, plain
from .scanner import scan
from .transaction import lock, rollback


def parser():
    cli = argparse.ArgumentParser(prog="mdimg-janitor", description="Local Markdown image maintenance")
    commands = cli.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("scan", "Audit a vault without changing it"),
        ("fix-links", "Repair unambiguous broken links"),
        ("quarantine", "Archive unreferenced images"),
        ("dedupe", "Redirect links and quarantine exact SHA-256 duplicates"),
        ("compress", "Convert large PNG/JPEG files to WebP"),
    ):
        cmd = commands.add_parser(name, help=help_text, allow_abbrev=name != "dedupe")
        cmd.add_argument("root", type=Path)
        cmd.add_argument("--ignore", action="append", default=[], metavar="GLOB",
                         help="Exclude a vault-relative path or basename (repeatable)")
        if name in ("scan", "compress"):
            size = cmd.add_mutually_exclusive_group()
            size.add_argument("--min-kb", type=int, metavar="N",
                              help="Include images at least N KiB (default: over 1 MiB)")
            size.add_argument("--min-bytes", type=int, metavar="N",
                              help="Include images at least N bytes (default: over 1 MiB)")
        if name == "scan":
            cmd.add_argument("--json", action="store_true", help="Write JSON to stdout")
            cmd.add_argument("--report", type=Path, metavar="FILE.html", help="Create a new offline HTML report")
        else:
            group = cmd.add_mutually_exclusive_group()
            group.add_argument("--apply", action="store_true", help="Write changes and a recovery manifest")
            group.add_argument("--dry-run", action="store_true", help="Preview only (default)")
        if name == "compress":
            cmd.add_argument("--format", "--to", choices=["webp"], default="webp")
            cmd.add_argument("--quality", type=int, default=82, help="WebP quality, 0–100 (default 82)")
            cmd.add_argument("--resize", type=int, metavar="WIDTH", help="Resize to pixel width, preserving aspect ratio")
    undo = commands.add_parser("rollback", help="Restore one transaction after integrity checks")
    undo.add_argument("manifest", type=Path)
    return cli


def run(args):
    if args.command == "rollback":
        rollback(args.manifest)
        print(f"Restored from {args.manifest}")
        return
    min_bytes = None
    if args.command in ("scan", "compress"):
        min_bytes = args.min_kb * 1024 if args.min_kb is not None else args.min_bytes
        if min_bytes is not None and min_bytes < 0:
            raise ValueError("--min-kb and --min-bytes must be non-negative")
    if args.command == "compress":
        if not 0 <= args.quality <= 100 or (args.resize is not None and args.resize <= 0):
            raise ValueError("Expected quality 0–100 and positive resize width")
    root = args.root.resolve(strict=True)
    writing = getattr(args, "apply", False)
    with lock(root) if writing else nullcontext():
        audit = scan(root, args.ignore, min_bytes=min_bytes)
        if args.command == "scan":
            report = audit.report()
            if args.report:
                if args.report.suffix.lower() not in (".html", ".htm"):
                    raise ValueError("Expected an .html or .htm report path")
                args.report.parent.mkdir(parents=True, exist_ok=True)
                with args.report.open("x", encoding="utf-8") as file:
                    file.write(dashboard(report))
            print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else plain(report))
            return
        if not writing:
            print("DRY RUN  ·  no files changed. Pass --apply to write.")
        if args.command == "compress":
            manifest = operations.compress(audit, writing, args.quality, args.resize)
        elif args.command == "fix-links":
            manifest = operations.fix_links(audit, writing)
        elif args.command == "dedupe":
            manifest = operations.dedupe(audit, writing)
        else:
            manifest = operations.quarantine(audit, writing)
        if manifest:
            print(f"Manifest  {manifest}")


def main(argv=None):
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        run(parser().parse_args(argv))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"mdimg-janitor: {exc}", file=sys.stderr)
        return 1
    return 0
