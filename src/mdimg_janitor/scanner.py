"""Build an indexed, read-only snapshot of a local vault."""

import codecs
import html
import os
import posixpath
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from .paths import IMAGES, LIMIT, NOTES, Exclusions, digest, sha, walk
from .syntax import tokens

REMOTE_IMAGE = re.compile(r"\.(?:" + "|".join(ext[1:] for ext in sorted(IMAGES)) + r")(?:[?#]|$)", re.I)


@dataclass(frozen=True)
class Note:
    text: str
    codec: str
    bom: bytes
    hash: str

    @classmethod
    def read(cls, path: Path):
        raw = path.read_bytes()
        codec, bom = "utf-8", b""
        for mark, name in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                           (codecs.BOM_UTF16_BE, "utf-16-be")):
            if raw.startswith(mark):
                codec, bom = name, mark
                break
        try:
            text = raw[len(bom):].decode(codec)
        except UnicodeError as exc:
            raise ValueError(f"Cannot decode {path} as {codec}. Convert to UTF-8 first.") from exc
        if "\0" in text:
            raise ValueError(f"Unexpected NUL in {path}. Check note encoding.")
        return cls(text, codec, bom, sha(raw))

    def encode(self, text):
        return self.bom + text.encode(self.codec)


@dataclass(frozen=True)
class Link:
    note: str
    line: int
    kind: str
    start: int
    end: int
    raw: str
    path: str
    status: str
    targets: tuple[str, ...] = ()

    def describe(self):
        return dict(note=self.note, line=self.line, kind=self.kind, path=self.raw,
                    status=self.status, candidates=list(self.targets))


@dataclass(frozen=True)
class Asset:
    size: int
    hash: str


def key(path):
    return path.casefold() if os.name == "nt" else path


class Index:
    def __init__(self, names, exclusions):
        self.exclusions = exclusions
        self.exact = defaultdict(list)
        self.by_name = defaultdict(list)
        self.by_stem = defaultdict(list)
        for rel in sorted(names):
            self.exact[key(rel)].append(rel)
            file = PurePosixPath(rel)
            self.by_name[file.name.casefold()].append(rel)
            self.by_stem[file.stem.casefold()].append(rel)

    def resolve(self, note, path, wiki):
        absolute = path.startswith("/")
        short = wiki and not absolute and not path.startswith(("./", "../"))
        base = "" if absolute or short else posixpath.dirname(note)
        rel = posixpath.normpath(posixpath.join(base, path.lstrip("/")))
        if rel == ".." or rel.startswith("../") or ":" in path or "\0" in path or path.startswith("//"):
            return "unsafe", ()
        if self.exclusions.matches(rel):
            return "ignored", ()
        name = PurePosixPath(rel)
        matches = self.by_name.get(name.name.casefold(), [])
        found = self.exact.get(key(rel), [])
        if short and ("/" not in rel or not found):
            found = [p for p in matches if key("/" + p).endswith(key("/" + rel))]
        if len(found) == 1:
            return "ok", tuple(found)
        if found:
            return "ambiguous", tuple(found)
        candidates = matches or self.by_stem.get(name.stem.casefold(), [])
        if len(candidates) > 1:
            return "ambiguous", tuple(candidates)
        return ("repairable" if candidates else "missing"), tuple(candidates)


def links(note: str, text: str, index: Index):
    previous, line = 0, 1
    for kind, start, end in tokens(text):
        line += text.count("\n", previous, start)
        previous = start
        raw = text[start:end]
        start += len(raw) - len(raw.lstrip())
        raw = raw.strip()
        wiki = kind.startswith("wiki")
        remote = re.match(r"^(?:[a-z][a-z0-9+.-]*:|//)", raw, re.I)
        if remote and not re.match(r"^[a-z]:[\\/]", raw, re.I):
            if (kind not in ("link", "wiki-link", "definition") or REMOTE_IMAGE.search(raw)
                    or raw.lower().startswith("data:image/")):
                yield Link(note, line, kind, start, end, raw[:160], "", "remote")
            continue

        # Split delimiters before decoding so %23 and %3F remain filename characters.
        raw = re.split(r"[?#]", raw, maxsplit=1)[0]
        decoded = html.unescape(raw) if kind == "html" else raw
        if not wiki and kind != "html":
            decoded = re.sub(r"\\([ ()\[\]<>])", r"\1", decoded)
        path = unquote(decoded).replace("\\", "/")
        if not path or (kind not in ("markdown", "html") and PurePosixPath(path).suffix.lower() not in IMAGES):
            continue
        status, targets = index.resolve(note, path, wiki)
        if status == "ignored":
            continue
        yield Link(note, line, kind, start, start + len(raw), raw, path, status, targets)


@dataclass
class Audit:
    root: Path
    exclusions: Exclusions
    notes: dict[str, Note] = field(default_factory=dict)
    assets: dict[str, Asset] = field(default_factory=dict)
    links: list[Link] = field(default_factory=list)
    min_bytes: int | None = None

    def is_oversized(self, asset: Asset) -> bool:
        return asset.size > LIMIT if self.min_bytes is None else asset.size >= self.min_bytes

    @property
    def broken(self):
        return [link for link in self.links if link.status not in ("ok", "remote")]

    @property
    def orphans(self):
        protected = {p for link in self.links for p in link.targets}
        return sorted(self.assets.keys() - protected)

    def report(self):
        groups = defaultdict(list)
        for name, asset in sorted(self.assets.items()):
            groups[asset.hash].append(name)
        duplicates = [
            dict(sha256=h, paths=paths, wasted_bytes=self.assets[paths[0]].size * (len(paths) - 1))
            for h, paths in groups.items() if len(paths) > 1
        ]
        oversized = [dict(path=p, bytes=a.size) for p, a in sorted(self.assets.items()) if self.is_oversized(a)]
        broken = [link.describe() for link in self.broken]
        orphans = self.orphans
        report = dict(
            root=str(self.root),
            summary=dict(notes=len(self.notes), local_images=len(self.assets),
                         remote_images=sum(link.status == "remote" for link in self.links),
                         broken_links=len(broken), orphan_images=len(orphans),
                         duplicate_groups=len(duplicates),
                         wasted_bytes=sum(d["wasted_bytes"] for d in duplicates),
                         oversized_images=len(oversized)),
            broken=broken, orphans=orphans, duplicates=duplicates, oversized=oversized,
        )
        if self.min_bytes is not None:
            report["min_bytes"] = self.min_bytes
        return report


def scan(root: Path, ignore=(), *, min_bytes: int | None = None) -> Audit:
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"Expected a vault directory, got {root}")
    audit = Audit(root, Exclusions(ignore), min_bytes=min_bytes)
    for rel in walk(root, audit.exclusions):
        path = root / rel
        if path.suffix.lower() in NOTES:
            audit.notes[rel] = Note.read(path)
        else:
            audit.assets[rel] = Asset(path.stat().st_size, digest(path))
    index = Index(audit.assets, audit.exclusions)
    for rel, note in audit.notes.items():
        audit.links.extend(links(rel, note.text, index))
    return audit
