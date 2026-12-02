import json
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path

RUN_ID = re.compile(r"[0-9a-f]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")
DEFAULT_DAYS = 7


def retention_days():
    try:
        days = int(os.environ.get("AI_RELAY_RETENTION_DAYS", DEFAULT_DAYS))
    except ValueError:
        days = DEFAULT_DAYS
    return max(1, days)


def _referenced(relay):
    hashes = set()
    db = sqlite3.connect(relay.directory / "relay.sqlite3")
    try:
        rows = list(db.execute("SELECT data FROM tasks"))
        rows += list(db.execute("SELECT data FROM events"))
    finally:
        db.close()
    for (data,) in rows:
        try:
            record = json.loads(data)
        except ValueError:
            continue
        stack = [record]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                sha = item.get("sha256")
                if isinstance(sha, str) and SHA256.fullmatch(sha):
                    hashes.add(sha)
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
    return hashes


def _projects_and_active(relay):
    db = sqlite3.connect(relay.directory / "relay.sqlite3")
    try:
        workflows = []
        for (data,) in db.execute("SELECT data FROM workflows"):
            try:
                workflows.append(json.loads(data))
            except ValueError:
                continue
        active = set()
        for (data,) in db.execute("SELECT data FROM tasks WHERE active=1"):
            try:
                draft = (json.loads(data).get("draft") or {}).get("id")
                if draft:
                    active.add(draft)
            except ValueError:
                continue
    finally:
        db.close()
    projects = {(item.get("cli") or {}).get("project") for item in workflows}
    projects = {path for path in projects if isinstance(path, str) and path.strip()}
    return projects, active



def _newest(root):
    newest = root.stat().st_mtime
    for path in root.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    return newest


def cleanup_staging(relay, days=None, now=None):
    days = retention_days() if days is None else max(1, days)
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    projects, protected = _projects_and_active(relay)
    removed = kept = 0
    for project in projects:
        root = Path(project)
        base = root / ".ai-relay"
        try:
            if base.is_symlink() or not base.is_dir() or base.resolve() != base:
                continue
        except OSError:
            continue
        for child in base.iterdir():
            if not child.is_dir() or child.is_symlink() or not RUN_ID.fullmatch(child.name):
                continue
            if child.name in protected or _newest(child) > cutoff:
                kept += 1
                continue
            try:
                shutil.rmtree(child)
                removed += 1
            except OSError:
                kept += 1
    return {"removed": removed, "kept": kept}


def cleanup_cache(relay, days=None, now=None):
    days = retention_days() if days is None else max(1, days)
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    root = relay.directory / "files"
    if not root.is_dir():
        return {"removed": 0, "kept": 0}
    referenced = _referenced(relay)
    removed = kept = 0
    for child in root.iterdir():
        if not child.is_dir() or child.is_symlink() or not SHA256.fullmatch(child.name):
            continue
        if child.name in referenced or _newest(child) > cutoff:
            kept += 1
            continue
        try:
            shutil.rmtree(child)
            removed += 1
        except OSError:
            kept += 1
    return {"removed": removed, "kept": kept}


def cleanup(relay, days=None):
    days = retention_days() if days is None else max(1, days)
    return {
        "days": days,
        "staging": cleanup_staging(relay, days),
        "cache": cleanup_cache(relay, days),
    }
