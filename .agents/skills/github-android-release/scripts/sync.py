"""Verify or install a reviewed local copy at a known digest, without Git or network."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile

REL = Path(".agents/skills/github-android-release")
LOCK = Path(".agents/github-android-release.lock")
SOURCE = Path(__file__).resolve().parents[1]


def snapshot(root):
    files = {}
    if root.is_symlink() or not root.is_dir():
        raise ValueError("invalid skill root")
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("unsafe entry")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    if "SKILL.md" not in files:
        raise ValueError("missing skill")
    return files


def fingerprint(files):
    table = {p: hashlib.sha256(data).hexdigest() for p, data in files.items()}
    return hashlib.sha256(json.dumps(table, sort_keys=True).encode()).hexdigest()


def install(root, expected, write):
    files = snapshot(SOURCE)
    actual = fingerprint(files)
    if actual != expected:
        raise ValueError("untrusted source")
    dest = root / REL
    lock = root / LOCK
    if any(p.is_symlink() for p in (dest, dest.parent, dest.parent.parent, lock)):
        raise ValueError("symlink refused")
    if dest.exists() or lock.exists():
        old = snapshot(dest)
        if fingerprint(old) != lock.read_text().strip():
            raise ValueError("local changes or invalid lock")
        if old == files:
            return "verified"
        if set(old) - set(files):
            raise ValueError("review obsolete paths manually")
    if not write:
        return "change required"
    dest.mkdir(parents=True, exist_ok=True)
    for path, data in [*((dest / rel, data) for rel, data in files.items()),
                       (lock, (actual + "\n").encode())]:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(data)
        os.replace(tmp.name, path)
    if fingerprint(snapshot(dest)) != expected:
        raise ValueError("copy failed")
    return "installed"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--expect")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    try:
        if not args.root and not args.write:
            print(fingerprint(snapshot(SOURCE)))
        elif args.root and args.root.is_dir() and args.expect:
            print(install(args.root.resolve(), args.expect, args.write))
        else:
            parser.error("supply existing --root and --expect SHA256")
    except (ValueError, OSError) as exc:
        parser.exit(2, "BLOCKED: " + (str(exc) if type(exc) is ValueError else type(exc).__name__) + "\n")
