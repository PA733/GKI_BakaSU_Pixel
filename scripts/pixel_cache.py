"""Local, repository-scoped caches for self-hosted Pixel builds."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager

MIB = 1024 * 1024
MAX_AGE = 30 * 86400


def root():
    if os.getenv("PIXEL_RUNNER_ENVIRONMENT") != "self-hosted":
        return None
    base = Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base.absolute() / "pixel-gki" / os.environ["GITHUB_REPOSITORY_ID"]


def key(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def report(label, result, start, directory=None):
    message = f"{label} · {result} · {time.monotonic() - start:.1f} s"
    if directory is not None:
        size = subprocess.run(["du", "-sm", directory], capture_output=True, text=True)
        if not size.returncode:
            message += f" · {size.stdout.split()[0]} MiB"
    print(message, flush=True)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as stream:
            print(f"- {message}", file=stream)


@contextmanager
def locked(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def prune(directory, limit_mib):
    """Called under the bucket lock. Only immutable entries we own are eligible."""
    entries = [p for p in directory.iterdir()
               if re.fullmatch("[0-9a-f]{64}", p.name) and p.is_dir() and not p.is_symlink()]
    cutoff = time.time() - MAX_AGE
    used = 0
    for path in sorted(entries, key=lambda p: p.stat().st_mtime, reverse=True):
        size = int(subprocess.check_output(["du", "-sb", path]).split()[0])
        if path.stat().st_mtime < cutoff or used + size > limit_mib * MIB:
            shutil.rmtree(path)
        else:
            used += size


def cached(directory, identity, limit_mib, restore, populate):
    """Restore a private copy or atomically publish a verified cold download.

    The lock covers both readers and eviction. Callbacks must not leave the
    build workspace dependent on files in the cache after returning.
    """
    if not re.fullmatch("[0-9a-f]{64}", identity):
        raise ValueError("Expected a SHA-256 cache key")
    entry = directory / identity
    with locked(directory):
        # No live writer can have a staging directory while we hold this lock.
        for pending in directory.glob(".pending-*"):
            if pending.is_dir() and not pending.is_symlink():
                shutil.rmtree(pending)
        if entry.is_symlink() or entry.is_file():
            entry.unlink()
        if entry.is_dir():
            expired = time.time() - entry.stat().st_mtime >= MAX_AGE
            if not expired and restore(entry):
                entry.touch()
                return True
            if not expired:
                print(f"::warning::Discarding invalid {directory.name} cache entry")
            shutil.rmtree(entry)
        with tempfile.TemporaryDirectory(dir=directory, prefix=".pending-") as staging:
            data = Path(staging) / "data"
            data.mkdir()
            populate(data)
            data.rename(entry)
        prune(directory, limit_mib)
        return False
