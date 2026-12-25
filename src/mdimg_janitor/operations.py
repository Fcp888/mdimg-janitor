"""Plan changes on a snapshot and validate new link destinations before commit."""

import html
import posixpath
import re
import tempfile
from collections import defaultdict
from contextlib import nullcontext
from pathlib import PurePosixPath
from urllib.parse import quote

from .compress import encoder
from .paths import checked
from .scanner import FRONTMATTER_RE, Audit, Index, Link, fold, links
from .transaction import Staged, commit, require


def destination(link: Link, target: str) -> str:
    wiki = link.kind.startswith("wiki")
    if link.path.startswith("/"):
        path = "/" + target
    elif wiki and not link.path.startswith(("./", "../")):
        path = target
    else:
        path = posixpath.relpath(target, posixpath.dirname(link.note) or ".")
        if link.path.startswith("./") and not path.startswith("../"):
            path = "./" + path
    if re.search(r"%[a-fA-F0-9]{2}", link.raw):
        path = quote(path, safe="/-._~")
    else:
        path = path.replace("%", "%25").replace("#", "%23").replace("?", "%3F")
        for ch in '\r\n\t<>"|[]':
            path = path.replace(ch, quote(ch))
        if not wiki and link.kind != "html":
            path = path.replace("(", "%28").replace(")", "%29")
            if " " not in link.raw:
                path = path.replace(" ", "%20")
        if link.kind == "html":
            path = html.escape(path.replace("'", "%27"), quote=True)
    if "\\" in link.raw and "/" not in link.raw:
        path = path.replace("/", "\\")
    return path


def dedupe_destination(link, target, index, text):
    path = destination(link, target)
    # A bare vault-root filename can also match nested Wiki assets.
    if (link.kind.startswith("wiki") and "/" not in target
            and not link.path.startswith(("/", "./", "../"))
            and len(index.by_name[fold(target)]) > 1):
        return "/" + path
    if link.kind == "html" and text[link.start - 1] not in "\"'":
        return path.replace(" ", "%20")
    return path


def rewrite(audit: Audit, fixes: dict[Link, str], moves: dict[str, str], *, webp=False):
    index = Index((audit.assets.keys() - moves.keys()) | set(moves.values()), audit.exclusions)
    grouped = defaultdict(list)
    for link in audit.links:
        grouped[link.note].append(link)
    edits = {}
    for rel, original in grouped.items():
        note = audit.notes[rel]
        pieces = []
        offset = 0
        expected = []
        for link in original:
            target = fixes.get(link)
            if link.status == "ok":
                target = moves.get(link.targets[0])
            if target:
                if webp and re.search(r"\.(png|jpe?g)$", link.raw, re.I):
                    # Preserve the exact spelling and escaping of an existing path.
                    replacement = link.raw.rsplit(".", 1)[0] + ".webp"
                elif not webp and link.status == "ok":
                    replacement = dedupe_destination(link, target, index, note.text)
                    print(f"Rewrite  {rel}:{link.line}  {link.raw} -> {replacement}")
                else:
                    replacement = destination(link, target)
                pieces.extend([note.text[offset:link.start], replacement])
                offset = link.end
                expected.append((target,))
            else:
                expected.append(link.targets if link.status == "ok" else None)
        if not pieces and not moves:
            continue
        updated = "".join([*pieces, note.text[offset:]])
        after = list(links(rel, updated, index))
        if len(after) != len(original):
            raise ValueError(f"Rewrite would change link count in {rel}")
        for old, new, wanted in zip(original, after, expected):
            if wanted is not None:
                safe = new.status == "ok" and new.targets == wanted
            else:
                safe = old.status == new.status and old.targets == new.targets
            if not safe:
                raise ValueError(f"Unsafe rewrite at {rel}:{old.line} ({old.raw})")
        if updated != note.text:
            edits[rel] = note.encode(updated)
    return edits


def require_parsed_canvases(audit, action):
    if audit.unparsed_canvases:
        names = ", ".join(audit.unparsed_canvases)
        raise ValueError(f"Refusing to {action} while canvas file(s) cannot be parsed: {names}")


def _preview_footer(has_work: bool, hint: str | None):
    if not hint:
        return
    if has_work:
        print(f"\nNo files were changed. Run this to apply:\n  {hint}")
    else:
        print("\nNothing to change — no --apply run is needed.")


def quarantine(audit, apply, *, hint: str | None = None):
    require_parsed_canvases(audit, "quarantine")
    paths = audit.orphans
    for path in paths:
        print(f"Quarantine  {path}")
    print(f"{len(paths)} orphan image(s)")
    if paths and apply:
        return commit(audit, "quarantine", {}, paths, {})
    if not apply:
        _preview_footer(bool(paths), hint)


def dedupe(audit: Audit, apply: bool, *, hint: str | None = None):
    require_parsed_canvases(audit, "dedupe")
    readonly = set()
    unresolved = {p for link in audit.broken for p in link.targets}
    for link in audit.readonly_refs:
        targets = readonly if link.status == "ok" else unresolved
        targets.update(link.targets)
    referenced = set()
    # The Markdown tokenizer also sees embeds in YAML, even under custom keys.
    headers = {rel: match.end() for rel, note in audit.notes.items()
               if (match := FRONTMATTER_RE.match(note.text))}
    for link in audit.links:
        if link.status == "ok":
            targets = readonly if link.start < headers.get(link.note, 0) else referenced
            targets.update(link.targets)

    def rank(path):
        tier = 0 if path in readonly else 1 if path in referenced else 2
        return tier, len(path), path

    moves = {}
    for digest, paths in audit.duplicate_groups():
        keep = min(paths, key=rank)
        print(f"Keep  {keep}  (SHA-256 {digest})")
        for path in paths:
            if path == keep:
                continue
            if path in readonly or path in unresolved:
                reason = "read-only reference" if path in readonly else "unresolved reference"
                print(f"Skip ({reason})  {path}")
                continue
            moves[path] = keep
            print(f"Quarantine  {path} -> .mdimg_quarantine/<run>/files/{path}")

    edits = rewrite(audit, {}, moves)
    print(f"{len(moves)} duplicate image(s), {len(edits)} note(s) to rewrite")
    if moves and apply:
        # Survivors are outside the transaction's changed-file integrity checks.
        for path in sorted(set(moves.values())):
            require(checked(audit.root, path), audit.assets[path].hash)
        return commit(audit, "dedupe", edits, list(moves), {})
    if not apply:
        _preview_footer(bool(moves), hint)


def fix_links(audit, apply, *, hint: str | None = None):
    fixes = {}
    for link in audit.broken:
        location = f"{link.note}:{link.line}  {link.raw}"
        if link.status == "repairable":
            fixes[link] = link.targets[0]
            print(f"Repair  {location} -> {destination(link, link.targets[0])}")
        else:
            print(f"Skip ({link.status})  {location}  {' | '.join(link.targets)}")
    edits = rewrite(audit, fixes, {})
    print(f"{len(fixes)} repair(s) in {len(edits)} note(s)")
    if edits and apply:
        return commit(audit, "fix-links", edits, [], {})
    if not apply:
        _preview_footer(bool(edits), hint)


def compress(audit, apply, quality, width, *, hint: str | None = None):
    require_parsed_canvases(audit, "compress")
    backend, encode = encoder()
    print(f"Encoder  {backend}  quality {quality}")
    with tempfile.TemporaryFile() if apply else nullcontext() as spool:
        manifest, has_work = _convert(audit, encode, quality, width, spool)
    if not apply:
        _preview_footer(has_work, hint)
    return manifest


def convert(audit, encode, quality, width, spool):
    return _convert(audit, encode, quality, width, spool)[0]


def _convert(audit, encode, quality, width, spool):
    unresolved = {path for link in audit.broken for path in link.targets}
    readonly = audit.protected_readonly
    conversions, create = {}, {}
    outputs = defaultdict(list)
    for rel, asset in audit.assets.items():
        path = PurePosixPath(rel)
        if path.suffix.lower() in (".png", ".jpg", ".jpeg") and audit.is_oversized(asset):
            outputs[fold(str(path.with_suffix(".webp")))].append(rel)
    existing = {fold(name) for name in audit.assets}
    saved = 0
    for key, names in outputs.items():
        if len(names) > 1 or key in existing:
            print(f"Skip (output collision)  {' | '.join(names)}")
            continue
        rel = names[0]
        target = str(PurePosixPath(rel).with_suffix(".webp"))
        if audit.exclusions.matches(target):
            print(f"Skip (excluded output)  {target}")
            continue
        if rel in unresolved or rel in readonly:
            reason = "unresolved reference" if rel in unresolved else "read-only reference"
            print(f"Skip ({reason})  {rel}")
            continue
        if checked(audit.root, target).exists():
            print(f"Skip (output exists)  {target}")
            continue
        try:
            data = encode(checked(audit.root, rel), quality, width)
        except (OSError, ValueError) as exc:
            print(f"Skip (encoder error)  {rel}  {exc}")
            continue
        if data[:4] != b"RIFF" or data[8:12] != b"WEBP" or len(data) <= 12:
            raise ValueError(f"Invalid WebP returned for {rel}")
        gain = audit.assets[rel].size - len(data)
        if gain <= 0:
            print(f"Skip (no savings)  {rel}")
            continue
        saved += gain
        conversions[rel] = target
        if spool is not None:
            create[target] = Staged.write(spool, data)
        print(f"Convert  {rel} -> {target}  (-{gain:,} B)")
    edits = rewrite(audit, {}, conversions, webp=True)
    print(f"{len(conversions)} conversion(s), {len(edits)} note(s), {saved:,} B saved before backups")
    manifest = commit(audit, "compress", edits, list(conversions), create) if create else None
    return manifest, bool(conversions)
