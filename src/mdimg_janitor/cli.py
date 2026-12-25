"""Command line entry point."""

import argparse
import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

from . import __version__, operations
from .report import dashboard, format_command, next_steps, plain
from .scanner import scan
from .transaction import lock, rollback

EXAMPLES = """\
Examples:
  # 1. Read-only scan (never modifies your vault)
  mdimg-janitor scan ./vault

  # 2. Save an offline HTML report flagging screenshots >= 150 KiB
  mdimg-janitor scan ./vault --min-kb 150 --report audit.html

  # 3. Preview unused images, then safely move them to .mdimg_quarantine
  mdimg-janitor quarantine ./vault
  mdimg-janitor quarantine ./vault --apply

  # 4. Undo the last applied run using the exact manifest path it printed
  mdimg-janitor rollback "./vault/.mdimg_quarantine/<run>/manifest.json"

All maintenance commands preview by default; nothing is changed without --apply."""

SUBCOMMAND_EXAMPLES = {
    "scan": "Example:\n  mdimg-janitor scan ./vault --min-kb 150 --report audit.html",
    "fix-links": "Example:\n  mdimg-janitor fix-links ./vault          # preview first\n  mdimg-janitor fix-links ./vault --apply  # apply with backup",
    "quarantine": "Example:\n  mdimg-janitor quarantine ./vault          # preview first\n  mdimg-janitor quarantine ./vault --apply  # move orphans safely",
    "dedupe": "Example:\n  mdimg-janitor dedupe ./vault          # preview first\n  mdimg-janitor dedupe ./vault --apply  # keep one copy, quarantine rest",
    "compress": "Example:\n  mdimg-janitor compress ./vault --min-kb 150 --to webp --quality 82",
    "rollback": 'Example:\n  mdimg-janitor rollback "./vault/.mdimg_quarantine/<run>/manifest.json"',
}


def _apply_hint(args) -> str:
    parts = ["mdimg-janitor", args.command, str(args.root)]
    for pattern in args.ignore:
        parts.extend(["--ignore", pattern])
    if args.command == "compress":
        if args.min_kb is not None:
            parts.extend(["--min-kb", str(args.min_kb)])
        elif args.min_bytes is not None:
            parts.extend(["--min-bytes", str(args.min_bytes)])
        parts.extend(["--to", args.format, "--quality", str(args.quality)])
        if args.resize is not None:
            parts.extend(["--resize", str(args.resize)])
    parts.append("--apply")
    return format_command(*parts)


def parser():
    cli = argparse.ArgumentParser(
        prog="mdimg-janitor",
        description="Audit, repair, deduplicate, quarantine, and shrink local images in Markdown vaults.",
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = cli.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("scan", "Audit a vault without changing it"),
        ("fix-links", "Repair unambiguous broken links"),
        ("quarantine", "Archive unreferenced images"),
        ("dedupe", "Redirect links and quarantine exact SHA-256 duplicates"),
        ("compress", "Convert large PNG/JPEG files to WebP"),
    ):
        cmd = commands.add_parser(
            name,
            help=help_text,
            description=help_text,
            epilog=SUBCOMMAND_EXAMPLES[name],
            formatter_class=argparse.RawDescriptionHelpFormatter,
            allow_abbrev=False,
        )
        cmd.add_argument("root", type=Path, help="Vault root folder containing Markdown notes and images")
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
    undo = commands.add_parser(
        "rollback",
        help="Restore one transaction after integrity checks",
        description="Restore one applied run using its original manifest.json after integrity checks.",
        epilog=SUBCOMMAND_EXAMPLES["rollback"],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    undo.add_argument("manifest", type=Path, help="Path to .mdimg_backup/<run>/manifest.json or .mdimg_quarantine/<run>/manifest.json")
    return cli


def _write_report(path: Path, report: dict):
    if path.suffix.lower() not in (".html", ".htm"):
        raise ValueError("Expected an .html or .htm report path (e.g. --report audit.html)")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(dashboard(report))
    except FileExistsError as exc:
        raise FileExistsError(
            f"Report file already exists: {path}\n"
            "--report only creates a new file; pick another filename or remove the old report first."
        ) from exc


def run(args):
    if args.command == "rollback":
        rollback(args.manifest)
        print(f"Restored from {args.manifest}")
        print("Archives were kept in place as a safety copy.")
        return
    min_bytes = None
    if args.command in ("scan", "compress"):
        min_bytes = args.min_kb * 1024 if args.min_kb is not None else args.min_bytes
        if min_bytes is not None and min_bytes < 0:
            raise ValueError("--min-kb and --min-bytes must be non-negative")
    if args.command == "compress":
        if not 0 <= args.quality <= 100 or (args.resize is not None and args.resize <= 0):
            raise ValueError("Expected quality 0–100 and positive resize width")
    try:
        root = args.root.resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"Vault path not found: {args.root}\n"
            "Check the folder path (wrap paths containing spaces in quotes)."
        ) from exc
    writing = getattr(args, "apply", False)
    hint = None if writing or args.command == "scan" else _apply_hint(args)
    with lock(root) if writing else nullcontext():
        audit = scan(root, args.ignore, min_bytes=min_bytes)
        if args.command == "scan":
            report = audit.report()
            if args.report:
                _write_report(args.report, report)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(plain(report))
                print(next_steps(report, str(args.root), args.ignore, min_bytes, report_path=args.report))
            return
        if not writing:
            print("DRY RUN  ·  preview only (no files will be changed).")
        if args.command == "compress":
            manifest = operations.compress(audit, writing, args.quality, args.resize, hint=hint)
        elif args.command == "fix-links":
            manifest = operations.fix_links(audit, writing, hint=hint)
        elif args.command == "dedupe":
            manifest = operations.dedupe(audit, writing, hint=hint)
        else:
            manifest = operations.quarantine(audit, writing, hint=hint)
        if writing:
            if manifest:
                print(f"\nChanges applied. To undo this batch safely:\n  {format_command('mdimg-janitor', 'rollback', str(manifest))}")
                print(f"Manifest  {manifest}")
            else:
                print("\nNo files were changed — nothing to apply.")


def main(argv=None):
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        run(parser().parse_args(argv))
    except PermissionError as exc:
        target = f": {exc.filename}" if exc.filename else ""
        print(
            f"mdimg-janitor: Permission denied{target}.\n"
            "Close editors or sync clients using this folder, then check read/write permissions.",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"mdimg-janitor: {exc}", file=sys.stderr)
        return 1
    return 0
