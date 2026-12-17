"""Single-disk heavy-job mutual exclusion via non-blocking POSIX flock."""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import errno
import fcntl
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Iterator, Mapping

DEFAULT_HEAVY_DISK_LOCK_PATH = "/run/lock/miaoqia-heavy-disk.lock"
HEAVY_DISK_LOCK_ENV = "MIAOQIA_HEAVY_DISK_LOCK_PATH"


class HeavyDiskLockError(RuntimeError):
    """Raised fail-closed when another heavy single-disk task already holds the lock."""


def resolve_heavy_disk_lock_path(
    lock_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    if lock_path is not None and str(lock_path).strip():
        return Path(lock_path)
    env = environ if environ is not None else os.environ
    env_val = str(env.get(HEAVY_DISK_LOCK_ENV, "")).strip()
    if env_val:
        return Path(env_val)
    if Path("/run/lock").is_dir():
        return Path(DEFAULT_HEAVY_DISK_LOCK_PATH)
    return Path(tempfile.gettempdir()) / "miaoqia-heavy-disk.lock"


def _read_holder_metadata(fd: int) -> dict[str, Any] | None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"raw": raw}
    except Exception:
        return None


def _is_would_block(exc: OSError) -> bool:
    return isinstance(exc, BlockingIOError) or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES)


@contextlib.contextmanager
def acquire_heavy_disk_lock(
    owner: str,
    *,
    lock_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Iterator[Path]:
    """Acquire non-blocking exclusive flock across single-disk heavy jobs (VACUUM FULL vs OS rebuild)."""
    path = resolve_heavy_disk_lock_path(lock_path, environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if _is_would_block(exc):
                holder = _read_holder_metadata(fd)
                holder_desc = (
                    f"{holder.get('owner', 'unknown')}(pid={holder.get('pid', '?')},since={holder.get('acquired_at', '?')})"
                    if isinstance(holder, dict)
                    else "active-holder"
                )
                raise HeavyDiskLockError(
                    f"Refusing {owner}: heavy-disk lock {path} held by {holder_desc}"
                ) from exc
            raise
        payload = json.dumps(
            {
                "owner": owner,
                "pid": os.getpid(),
                "acquired_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, payload)
        try:
            os.fsync(fd)
        except OSError:
            pass
        yield path
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def is_heavy_disk_lock_held(
    *,
    lock_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Read-only probe indicating whether another process currently holds the heavy-disk flock."""
    path = resolve_heavy_disk_lock_path(lock_path, environ)
    if not path.exists():
        return False, None
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if _is_would_block(exc):
                return True, _read_holder_metadata(fd)
            raise
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False, None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
