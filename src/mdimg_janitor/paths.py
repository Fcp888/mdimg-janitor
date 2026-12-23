"""Filesystem boundaries shared by scanning and recovery."""

import hashlib
import os
import stat
from fnmatch import fnmatchcase
from pathlib import Path

IMAGES = frozenset(".png .jpg .jpeg .webp .gif .bmp .svg .avif .ico .tif .tiff .heic .heif .apng .jxl".split())
NOTES = {".md", ".markdown", ".mdown"}
CANVAS = {".canvas"}
HIDDEN = {".git", "node_modules", ".obsidian", ".trash", ".mdimg_quarantine", ".mdimg_backup", ".mdimg.lock"}
LIMIT = 1024 * 1024


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def redirected(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def checked(root: Path, rel: str, *, internal: bool = False) -> Path:
    """Reject non-canonical manifest paths and all links, including junctions."""
    bad = ("\\", ":", "\0") if os.name == "nt" else ("\\", "\0")
    if not isinstance(rel, str) or any(c in rel for c in bad):
        raise ValueError(f"Unsafe path {rel!r}")
    path = root
    for part in rel.split("/"):
        if (not part or part in (".", "..") or part.endswith((" ", "."))
                or (hasattr(os.path, "isreserved") and os.path.isreserved(part))
                or part.split(".")[0].rstrip().upper() in DEVICES
                or (not internal and part.casefold() in HIDDEN)):
            raise ValueError(f"Unsafe path {rel!r}")
        path = path / part
        if redirected(path):
            raise ValueError(f"Link or junction in {rel!r}")
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"Outside vault {rel!r}")
    return path


DEVICES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in "123456789¹²³"
}


class Exclusions:
    """Use the same scope for discovery, repair and proposed output names."""

    def __init__(self, patterns=()):
        self.patterns = [g.replace("\\", "/").rstrip("/") for g in patterns]
        self.redirects = set()

    def matches(self, rel):
        while rel:
            parent, _, name = rel.rpartition("/")
            if name.casefold() in HIDDEN or os.path.normcase(rel) in self.redirects:
                return True
            if any(fnmatchcase(rel, g) or fnmatchcase(name, g)
                   or (g.endswith("/**") and rel == g[:-3]) for g in self.patterns):
                return True
            rel = parent
        return False


def walk(root: Path, exclusions: Exclusions):
    def fail(exc):
        raise exc

    def allowed(path):
        rel = path.relative_to(root).as_posix()
        if exclusions.matches(rel):
            return False
        if redirected(path):
            exclusions.redirects.add(os.path.normcase(rel))
            return False
        return True

    for directory, dirs, files in os.walk(root, onerror=fail):
        parent = Path(directory)
        dirs[:] = sorted(d for d in dirs if allowed(parent / d))
        for name in sorted(files):
            path = parent / name
            if path.suffix.lower() in IMAGES | NOTES | CANVAS and allowed(path):
                if not stat.S_ISREG(path.stat().st_mode):
                    raise ValueError(f"Non-regular file {path}")
                yield path.relative_to(root).as_posix()
