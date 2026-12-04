"""All writes stay within this standalone project; never mount the corpus root."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = PROJECT_ROOT.parent
DEFAULT_SPLIT = PROJECT_ROOT / "author_split.json"
DEFAULT_PILOT = PROJECT_ROOT / "pilot_samples"
SECRETS: set[str] = set()


def inside(base: Path, path: Path) -> Path:
    base, path = base.resolve(), path.resolve()
    if not path.is_relative_to(base):
        raise ValueError("Path escapes allowed directory")
    return path


def writable(path: Path) -> Path:
    return inside(PROJECT_ROOT, path)


def identifier(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", value) or ".." in value:
        raise ValueError("Invalid identifier")
    return value


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def reject_secrets(text: str) -> None:
    if any(secret in text for secret in SECRETS if secret):
        raise ValueError("Credential detected in output; refused")


def write_text(path: Path, text: str) -> None:
    path = writable(path)
    reject_secrets(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = writable(path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp"))
    try:
        for attempt in range(5):
            try:
                tmp.write_text(text, encoding="utf-8", newline="\n")
                tmp.replace(path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.15 * (attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def write_json(path: Path, value) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def write_jsonl(path: Path, rows) -> None:
    write_text(path, "".join(json.dumps(r, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n" for r in rows))


@contextmanager
def temporary_directory(parent: Path, prefix: str = "tmp_"):
    """Windows inherits workspace ACL; POSIX uses 0700. Never touches OS temp."""
    parent = writable(parent)
    parent.mkdir(parents=True, exist_ok=True)
    folder = writable(parent / (prefix + uuid.uuid4().hex))
    # Python 3.12 tempfile's Windows 0700 ACL excludes sandbox identities.
    folder.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        yield folder
    finally:
        shutil.rmtree(writable(folder))
