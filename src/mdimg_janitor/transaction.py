"""Prepare recovery data before writes. Each file is published atomically."""

import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from .paths import IMAGES, NOTES, checked, digest, redirected, sha
from .scanner import Audit

STORES = {
    "quarantine": ".mdimg_quarantine",
    "dedupe": ".mdimg_quarantine",
    "fix-links": ".mdimg_backup",
    "compress": ".mdimg_backup",
}


@dataclass(frozen=True)
class Staged:
    """Index one output in a shared spool, bounding memory and open file count."""

    stream: BinaryIO
    offset: int
    size: int
    hash: str

    @classmethod
    def write(cls, stream, data):
        offset = stream.tell()
        stream.write(data)
        return cls(stream, offset, len(data), sha(data))

    def read(self):
        self.stream.seek(self.offset)
        data = self.stream.read(self.size)
        if sha(data) != self.hash:
            raise ValueError("Staged WebP failed integrity check")
        return data


@contextmanager
def lock(root):
    path = root / ".mdimg.lock"
    try:
        stream = path.open("x")
    except FileExistsError as exc:
        raise ValueError(f"Vault locked. Check for active writers before removing {path}") from exc
    try:
        with stream:
            stream.write(str(os.getpid()))
        yield
    finally:
        path.unlink()


def publish(path, data, *, replace=False, mode_from=None):
    """Use a same-directory hard link for no-clobber publication of new files."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink()
            raise
    try:
        if mode_from:
            shutil.copymode(mode_from, temp)
        if replace:
            shutil.copymode(path, temp)
            os.replace(temp, path)
        else:
            os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def current(path):
    if redirected(path):
        raise ValueError(f"Unexpected redirect at {path}")
    try:
        return digest(path)
    except FileNotFoundError:
        return None


def require(path, expected):
    if current(path) != expected:
        raise ValueError(f"Integrity conflict at {path}. No overwrite allowed.")


def save(manifest, doc):
    data = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    publish(manifest, data, replace=manifest.exists())


def commit(audit: Audit, action: str, edits: dict[str, bytes], remove: list[str],
           create: dict[str, Staged]) -> Path:
    root = audit.root
    if not (edits or remove or create):
        raise ValueError("Empty transaction")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:10]
    run = checked(root, f"{STORES[action]}/{stamp}", internal=True)
    manifest = run / "manifest.json"
    changes = []
    # Publish new images first, edit notes next, retire originals last.
    for rel in [*create, *edits, *remove]:
        old = None if rel in create else (audit.notes if rel in edits else audit.assets)[rel].hash
        new = create[rel].hash if rel in create else sha(edits[rel]) if rel in edits else None
        require(checked(root, rel), old)
        changes.append(dict(path=rel, before=old, after=new))
    doc = dict(version=1, action=action, state="prepared", root=str(root), changes=changes)
    run.mkdir(parents=True)
    for entry in changes:
        if entry["before"]:
            rel = entry["path"]
            backup = checked(run, "files/" + rel)
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(checked(root, rel), backup)
            require(backup, entry["before"])
    save(manifest, doc)
    try:
        for entry in changes:
            rel = entry["path"]
            path = checked(root, rel)
            require(path, entry["before"])
            if rel in create:
                publish(path, create[rel].read())
            elif rel in edits:
                publish(path, edits[rel], replace=True)
            else:
                path.unlink()
            require(path, entry["after"])
        doc["state"] = "applied"
        save(manifest, doc)
    except BaseException as exc:
        try:
            recover(root, manifest, dict(doc, state="prepared"))
        except Exception as conflict:
            raise RuntimeError(f"Recovery stopped ({conflict}). Check {manifest}") from exc
        raise RuntimeError(f"Write failed ({exc}). Rolled back via {manifest}") from exc
    return manifest


def validate(root, manifest, doc):
    if not isinstance(doc, dict) or doc.get("version") != 1 or doc.get("root") != str(root):
        raise ValueError("Unrecognized manifest or wrong vault root")
    action = doc.get("action")
    if not isinstance(action, str) or STORES.get(action) != manifest.parent.parent.name:
        raise ValueError("Wrong manifest location")
    state = doc.get("state")
    if state == "rolled_back":
        raise ValueError("This manifest was already rolled back — nothing else to undo.")
    if state not in ("applied", "prepared"):
        raise ValueError(f"Invalid manifest state {state!r}; expected 'applied' or 'prepared'.")
    changes = doc.get("changes")
    if not isinstance(changes, list) or not changes:
        raise ValueError("Empty or malformed manifest")
    seen = set()
    for entry in changes:
        if not isinstance(entry, dict) or set(entry) != {"path", "before", "after"}:
            raise ValueError("Malformed change")
        path = checked(root, entry["path"])
        old, new = entry["before"], entry["after"]
        for h in (old, new):
            if h is not None and (not isinstance(h, str) or not re.fullmatch("[a-f0-9]{64}", h)):
                raise ValueError("Invalid SHA-256")
        ext = path.suffix.lower()
        valid = ((old and new and action != "quarantine" and ext in NOTES)
                 or (old and not new and action != "fix-links" and ext in IMAGES)
                 or (not old and new and action == "compress" and ext == ".webp"))
        if not valid or path in seen:
            raise ValueError(f"Invalid change at {path}")
        seen.add(path)


def recover(root, manifest, doc):
    validate(root, manifest, doc)
    todo = []
    # Preflight the entire transaction, including archives, before touching a file.
    for entry in reversed(doc["changes"]):
        rel = entry["path"]
        path = checked(root, rel)
        old, new = entry["before"], entry["after"]
        backup = checked(manifest.parent, "files/" + rel)
        if old:
            require(backup, old)
        if doc["state"] == "prepared" and current(path) == old:
            continue
        require(path, new)
        todo.append((path, backup, old, new))
    if doc["state"] != "prepared":
        doc["state"] = "prepared"
        save(manifest, doc)
    for path, backup, old, new in todo:
        require(path, new)
        if old:
            data = backup.read_bytes()
            if sha(data) != old:
                raise ValueError(f"Backup changed at {backup}")
            path.parent.mkdir(parents=True, exist_ok=True)
            publish(path, data, replace=new is not None, mode_from=backup)
        else:
            path.unlink()
        require(path, old)
    doc["state"] = "rolled_back"
    save(manifest, doc)


def rollback(manifest: Path):
    manifest = Path(os.path.abspath(manifest))
    if manifest.name != "manifest.json" or len(manifest.parents) < 3:
        raise ValueError(
            "Expected a run's manifest.json path, e.g. "
            'vault/.mdimg_quarantine/<run>/manifest.json'
        )
    if not manifest.is_file():
        raise FileNotFoundError(
            f"Manifest file not found: {manifest}\n"
            "Use the exact manifest.json path printed by an --apply command."
        )
    root = manifest.parents[2].resolve(strict=True)
    store, stamp = manifest.parent.parent.name, manifest.parent.name
    if store not in STORES.values() or not re.fullmatch(r"\d{8}T\d{6}Z-[a-f0-9]{10}", stamp):
        raise ValueError(
            "Expected a Janitor run directory under .mdimg_backup/<run>/ "
            "or .mdimg_quarantine/<run>/"
        )
    manifest = checked(root, f"{store}/{stamp}/manifest.json", internal=True)
    with lock(root):
        try:
            doc = json.loads(manifest.read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"Manifest is corrupted or unreadable ({manifest}): {exc}\n"
                "No files were restored; keep your backups intact."
            ) from exc
        recover(root, manifest, doc)
