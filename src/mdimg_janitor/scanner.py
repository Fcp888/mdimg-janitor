"""Build an indexed, read-only snapshot of a local vault."""

import codecs
import html
import json
import os
import posixpath
import re
import sys
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from .paths import CANVAS, IMAGES, LIMIT, NOTES, Exclusions, digest, sha, walk
from .syntax import tokens

REMOTE_IMAGE = re.compile(r"\.(?:" + "|".join(ext[1:] for ext in sorted(IMAGES)) + r")(?:[?#]|$)", re.I)
REMOTE_SCHEME = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.I)
WINDOWS_DRIVE = re.compile(r"^[a-z]:[\\/]", re.I)
FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
IMAGE_KEYS = frozenset({
    "cover", "image", "images", "banner", "thumbnail",
    "social_image", "og_image", "featured_image", "hero",
    "header_image", "attachments",
})
WIKI_EXTRACT = re.compile(r"!?\[\[([^\]|#]+)")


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


def fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def key(path: str) -> str:
    norm = unicodedata.normalize("NFC", path)
    return norm.casefold() if os.name == "nt" or sys.platform == "darwin" else norm


def is_remote_ref(raw: str) -> bool:
    return bool(REMOTE_SCHEME.match(raw) and not WINDOWS_DRIVE.match(raw))


class Index:
    def __init__(self, names, exclusions):
        self.exclusions = exclusions
        self.exact = defaultdict(list)
        self.by_name = defaultdict(list)
        self.by_stem = defaultdict(list)
        for rel in sorted(names):
            self.exact[key(rel)].append(rel)
            file = PurePosixPath(rel)
            self.by_name[fold(file.name)].append(rel)
            self.by_stem[fold(file.stem)].append(rel)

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
        matches = self.by_name.get(fold(name.name), [])
        found = self.exact.get(key(rel), [])
        if short and ("/" not in rel or not found):
            found = [p for p in matches if key("/" + p).endswith(key("/" + rel))]
        if len(found) == 1:
            return "ok", tuple(found)
        if found:
            return "ambiguous", tuple(found)
        candidates = matches or self.by_stem.get(fold(name.stem), [])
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
        if is_remote_ref(raw):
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


def _strip_quotes(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1].strip()
    return s


def _frontmatter_values(body: str):
    current_key: str | None = None
    for offset, line_text in enumerate(body.splitlines(), start=2):
        stripped = line_text.strip()
        if not stripped or stripped.startswith("#"):
            continue
        values: list[str] = []
        if stripped.startswith("- ") and current_key in IMAGE_KEYS:
            values.append(stripped[2:].strip())
        else:
            key_match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", stripped)
            if key_match:
                current_key = key_match.group(1).casefold()
                rhs = key_match.group(2).strip()
                if current_key in IMAGE_KEYS and rhs:
                    inline = re.fullmatch(r"\[(?!\[)(.*)\](?:\s+#.*)?", rhs)
                    if inline:
                        values.extend(part.strip() for part in inline[1].split(",") if part.strip())
                    else:
                        values.append(rhs)
            else:
                current_key = None
        for val in values:
            yield offset, val


def frontmatter_links(note: str, text: str, index: Index) -> list[Link]:
    match = FRONTMATTER_RE.match(text)
    if not match:
        return []
    found: list[Link] = []
    for offset, val in _frontmatter_values(match.group(1)):
        item = _strip_quotes(re.split(r"\s+#", val, maxsplit=1)[0])
        wiki = False
        wiki_match = WIKI_EXTRACT.search(item)
        if wiki_match:
            item = wiki_match.group(1).strip()
            wiki = True
        if not item or is_remote_ref(item):
            continue
        item_clean = re.split(r"[?#]", item, maxsplit=1)[0]
        path = unquote(item_clean).replace("\\", "/")
        if PurePosixPath(path).suffix.lower() not in IMAGES:
            continue
        status, targets = index.resolve(note, path, wiki=wiki)
        if status == "ignored":
            continue
        found.append(Link(note, offset, "frontmatter", 0, 0, item_clean, path, status, targets))
    return found


def canvas_links(rel: str, raw_text: str, index: Index) -> tuple[list[Link], bool]:
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return [], False
    if not isinstance(data, dict) or not isinstance(data.get("nodes", []), list):
        return [], False
    found: list[Link] = []
    for idx, node in enumerate(data.get("nodes", []), start=1):
        if not isinstance(node, dict) or node.get("type") != "file":
            continue
        file_ref = node.get("file")
        if not isinstance(file_ref, str) or not file_ref.strip():
            continue
        path = file_ref.replace("\\", "/")
        if PurePosixPath(path).suffix.lower() not in IMAGES:
            continue
        status, targets = index.resolve(rel, path, wiki=True)
        if status == "ignored":
            continue
        found.append(Link(rel, idx, "canvas", 0, 0, file_ref, path, status, targets))
    return found, True


@dataclass
class Audit:
    root: Path
    exclusions: Exclusions
    notes: dict[str, Note] = field(default_factory=dict)
    assets: dict[str, Asset] = field(default_factory=dict)
    canvases: dict[str, str] = field(default_factory=dict)
    unparsed_canvases: list[str] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    readonly_refs: list[Link] = field(default_factory=list)
    min_bytes: int | None = None

    def is_oversized(self, asset: Asset) -> bool:
        return asset.size > LIMIT if self.min_bytes is None else asset.size >= self.min_bytes

    @property
    def broken(self):
        return [link for link in self.links if link.status not in ("ok", "remote")]

    @property
    def protected_readonly(self):
        return {p for link in self.readonly_refs for p in link.targets}

    @property
    def orphans(self):
        protected = {p for link in self.links for p in link.targets} | self.protected_readonly
        return sorted(self.assets.keys() - protected)

    def duplicate_groups(self):
        groups = defaultdict(list)
        for name, asset in sorted(self.assets.items()):
            groups[asset.hash].append(name)
        for digest, paths in groups.items():
            if len(paths) > 1:
                yield digest, paths

    def report(self):
        duplicates = [
            dict(sha256=h, paths=paths, wasted_bytes=self.assets[paths[0]].size * (len(paths) - 1))
            for h, paths in self.duplicate_groups()
        ]
        oversized = [dict(path=p, bytes=a.size) for p, a in sorted(self.assets.items()) if self.is_oversized(a)]
        readonly_broken = [link for link in self.readonly_refs if link.status not in ("ok", "remote")]
        broken = [link.describe() for link in [*self.broken, *readonly_broken]]
        orphans = self.orphans
        report = dict(
            root=str(self.root),
            summary=dict(notes=len(self.notes), local_images=len(self.assets),
                         canvas_files=len(self.canvases),
                         unparsed_canvases=len(self.unparsed_canvases),
                         frontmatter_images=sum(1 for r in self.readonly_refs if r.kind == "frontmatter"),
                         remote_images=sum(link.status == "remote" for link in self.links),
                         broken_links=len(broken), orphan_images=len(orphans),
                         duplicate_groups=len(duplicates),
                         wasted_bytes=sum(d["wasted_bytes"] for d in duplicates),
                         oversized_images=len(oversized)),
            broken=broken, orphans=orphans, duplicates=duplicates, oversized=oversized,
        )
        if self.unparsed_canvases:
            report["unparsed_canvases"] = list(self.unparsed_canvases)
        if self.min_bytes is not None:
            report["min_bytes"] = self.min_bytes
        return report


def scan(root: Path, ignore=(), *, min_bytes: int | None = None) -> Audit:
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(
            f"Expected a vault folder, got a file: {root}\n"
            "Pass the root folder of your Markdown vault instead."
        )
    audit = Audit(root, Exclusions(ignore), min_bytes=min_bytes)
    for rel in walk(root, audit.exclusions):
        path = root / rel
        ext = path.suffix.lower()
        if ext in NOTES:
            audit.notes[rel] = Note.read(path)
        elif ext in CANVAS:
            audit.canvases[rel] = Note.read(path).text
        else:
            audit.assets[rel] = Asset(path.stat().st_size, digest(path))
    index = Index(audit.assets, audit.exclusions)
    for rel, note in audit.notes.items():
        audit.links.extend(links(rel, note.text, index))
        audit.readonly_refs.extend(frontmatter_links(rel, note.text, index))
    for rel, text in sorted(audit.canvases.items()):
        refs, ok = canvas_links(rel, text, index)
        if not ok:
            audit.unparsed_canvases.append(rel)
        else:
            audit.readonly_refs.extend(refs)
    return audit
