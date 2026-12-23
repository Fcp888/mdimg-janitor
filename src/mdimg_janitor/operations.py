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
from .scanner import Audit, Index, Link, links
from .transaction import Staged, commit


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
            path = html.escape(path, quote=True)
    if "\\" in link.raw and "/" not in link.raw:
        path = path.replace("/", "\\")
    return path


def rewrite(audit: Audit, fixes: dict[Link, str], conversions: dict[str, str]):
    index = Index((audit.assets.keys() - conversions.keys()) | set(conversions.values()), audit.exclusions)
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
                target = conversions.get(link.targets[0])
            if target:
                if link in fixes or not re.search(r"\.(png|jpe?g)$", link.raw, re.I):
                    replacement = destination(link, target)
                else:
                    # Preserve the exact spelling and escaping of an existing path.
                    replacement = link.raw.rsplit(".", 1)[0] + ".webp"
                pieces.extend([note.text[offset:link.start], replacement])
                offset = link.end
                expected.append((target,))
            else:
                expected.append(link.targets if link.status == "ok" else None)
        if not pieces and not conversions:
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


def quarantine(audit, apply):
    if audit.unparsed_canvases:
        names = ", ".join(audit.unparsed_canvases)
        raise ValueError(f"Refusing to quarantine while canvas file(s) cannot be parsed: {names}")
    paths = audit.orphans
    for path in paths:
        print(f"Quarantine  {path}")
    print(f"{len(paths)} orphan image(s)")
    if paths and apply:
        return commit(audit, "quarantine", {}, paths, {})


def fix_links(audit, apply):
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


def compress(audit, apply, quality, width):
    backend, encode = encoder()
    print(f"Encoder  {backend}  quality {quality}")
    with tempfile.TemporaryFile() if apply else nullcontext() as spool:
        return convert(audit, encode, quality, width, spool)


def convert(audit, encode, quality, width, spool):
    protected = {path for link in audit.broken for path in link.targets} | audit.protected_readonly
    conversions, create = {}, {}
    outputs = defaultdict(list)
    for rel, asset in audit.assets.items():
        path = PurePosixPath(rel)
        if path.suffix.lower() in (".png", ".jpg", ".jpeg") and audit.is_oversized(asset):
            outputs[str(path.with_suffix(".webp")).casefold()].append(rel)
    existing = {name.casefold() for name in audit.assets}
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
        if rel in protected:
            print(f"Skip (unresolved reference)  {rel}")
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
    edits = rewrite(audit, {}, conversions)
    print(f"{len(conversions)} conversion(s), {len(edits)} note(s), {saved:,} B saved before backups")
    if create:
        return commit(audit, "compress", edits, list(conversions), create)
