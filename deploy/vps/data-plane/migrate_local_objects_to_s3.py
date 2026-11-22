"""Migrate local filesystem archive objects into a versioned S3-compatible bucket.

Safe, idempotent, and fail-closed:
  - Rejects symlinks, non-regular files, and keys outside miaoqia.kernel.objectstore.KEY.
  - Ignores .tmp-* staging files written by FilesystemObjectStore.
  - Verifies actual SHA-256 bytes against key digest for raw/<sha256> and projection/<sha256>
    BEFORE uploading, refusing to migrate corrupted local artifacts.
  - Never overwrites existing different content (raises ObjectConflict via conditional writes).
  - Performs byte-for-byte readback SHA-256 verification when verify_readback=True.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

from miaoqia.kernel.objectstore import KEY, MAX_KEY, ObjectConflict, ObjectStore, open_object_store

HEX64 = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_MAX_OBJECT_MIB = 64


class MigrationError(RuntimeError):
    def __init__(self, reason: str, key: str = ""):
        self.reason = reason
        self.key = key
        super().__init__(f"{reason}: {key}" if key else reason)


def _validate_digest_key(key: str, actual_hex: str) -> None:
    prefix, _, rest = key.partition("/")
    if prefix in {"raw", "projection"}:
        if not HEX64.fullmatch(rest) or rest != actual_hex:
            raise MigrationError("digest_mismatch", key)


def migrate_local_objects(
    source_dir: str | Path,
    target_store: ObjectStore | None = None,
    *,
    dry_run: bool = False,
    verify_readback: bool = True,
    max_object_bytes: int = DEFAULT_MAX_OBJECT_MIB * 1024 * 1024,
) -> dict:
    """Walk source_dir, verify keys/digests, and idempotently migrate objects into target_store."""
    if not dry_run and target_store is None:
        raise MigrationError("target_store_required")
    if type(max_object_bytes) is not int or max_object_bytes < 1:
        raise MigrationError("invalid_max_object_bytes")

    source_path = Path(source_dir)
    if source_path.is_symlink():
        raise MigrationError("symlink_rejected", str(source_path))
    if not source_path.is_dir():
        raise MigrationError("source_dir_missing", str(source_path))

    root = source_path.resolve()
    manifest_hash = hashlib.sha256()
    migrated = 0
    already_present = 0
    verified = 0
    skipped_temp = 0
    total_bytes = 0

    for dirpath_str, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirpath = Path(dirpath_str)
        dirnames.sort()
        filenames.sort()

        for dirname in dirnames:
            subdir = dirpath / dirname
            if subdir.is_symlink():
                rel = subdir.relative_to(root).as_posix()
                raise MigrationError("symlink_rejected", rel)

        for filename in filenames:
            if filename.startswith(".tmp-"):
                skipped_temp += 1
                continue

            full_path = dirpath / filename
            rel_key = full_path.relative_to(root).as_posix()

            if len(rel_key) > MAX_KEY or not KEY.fullmatch(rel_key):
                raise MigrationError("invalid_object_key", rel_key)

            open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(full_path, open_flags)
            except OSError as exc:
                if os.lstat(full_path).st_mode and stat.S_ISLNK(os.lstat(full_path).st_mode):
                    raise MigrationError("symlink_rejected", rel_key) from exc
                raise MigrationError("object_unreadable", rel_key) from exc
            with os.fdopen(fd, "rb") as stream:
                fst = os.fstat(stream.fileno())
                if not stat.S_ISREG(fst.st_mode):
                    raise MigrationError("non_regular_file", rel_key)
                if fst.st_size > max_object_bytes:
                    raise MigrationError("object_too_large", rel_key)
                data = stream.read(max_object_bytes + 1)
            if len(data) > max_object_bytes:
                raise MigrationError("object_too_large", rel_key)
            actual_hex = hashlib.sha256(data).hexdigest()
            _validate_digest_key(rel_key, actual_hex)

            manifest_hash.update(
                json.dumps([rel_key, len(data), f"sha256:{actual_hex}"], separators=(",", ":")).encode("ascii")
                + b"\n"
            )
            total_bytes += len(data)

            if dry_run:
                verified += 1
                continue

            assert target_store is not None
            exists_identical = False
            try:
                existing = target_store.get(rel_key, max_bytes=max_object_bytes)
            except FileNotFoundError:
                existing = None
            except ValueError:
                # Existing remote object exceeds max_object_bytes while local data fits -> different content.
                raise ObjectConflict(rel_key) from None

            if existing is not None:
                if existing != data:
                    raise ObjectConflict(rel_key)
                exists_identical = True
                already_present += 1
            else:
                target_store.put(rel_key, data)
                migrated += 1

            if verify_readback:
                if exists_identical:
                    readback = existing
                else:
                    try:
                        readback = target_store.get(rel_key, max_bytes=len(data))
                    except (FileNotFoundError, ValueError) as exc:
                        raise MigrationError("readback_mismatch", rel_key) from exc
                if readback != data or hashlib.sha256(readback).hexdigest() != actual_hex:
                    raise MigrationError("readback_mismatch", rel_key)
                verified += 1

    return {
        "schema_version": 1,
        "status": "ok",
        "dry_run": dry_run,
        "source_dir": str(source_path),
        "migrated": migrated,
        "already_present": already_present,
        "verified": verified,
        "skipped_temp": skipped_temp,
        "total_bytes": total_bytes,
        "sha256_manifest_digest": "sha256:" + manifest_hash.hexdigest(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", required=True, help="Local filesystem object store directory")
    parser.add_argument("--target-uri", help="Target object store URI (e.g. s3://bucket/prefix)")
    parser.add_argument("--s3-profile", default=None, help="Optional named AWS/S3 profile")
    parser.add_argument("--dry-run", action="store_true", help="Verify local keys and digests without uploading")
    parser.add_argument(
        "--verify-readback",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Read back uploaded objects and verify byte-for-byte SHA-256 match (default: enabled)",
    )
    parser.add_argument(
        "--max-object-mib",
        type=int,
        default=DEFAULT_MAX_OBJECT_MIB,
        choices=range(1, 257),
        metavar="1..256",
        help="Maximum single object size in MiB (default: 64)",
    )
    parser.add_argument("--receipt-out", default=None, help="Optional file path to write the JSON receipt")
    args = parser.parse_args(argv)

    try:
        target_store = None
        if not args.dry_run:
            if not args.target_uri:
                raise MigrationError("target_uri_required")
            target_store = open_object_store(args.target_uri, s3_profile=args.s3_profile)
        receipt = migrate_local_objects(
            args.source_dir,
            target_store,
            dry_run=args.dry_run,
            verify_readback=args.verify_readback,
            max_object_bytes=args.max_object_mib * 1024 * 1024,
        )
    except ObjectConflict as exc:
        print(json.dumps({"status": "failed", "reason": "object_conflict", "key": str(exc)}), file=sys.stderr)
        return 1
    except MigrationError as exc:
        print(json.dumps({"status": "failed", "reason": exc.reason, "key": exc.key}), file=sys.stderr)
        return 1
    except Exception as exc:
        print(json.dumps({"status": "failed", "reason": "migration_failed", "detail": str(exc)}), file=sys.stderr)
        return 1

    encoded = json.dumps(receipt, sort_keys=True, indent=2) + "\n"
    if args.receipt_out:
        Path(args.receipt_out).write_text(encoded, encoding="utf-8")
    else:
        sys.stdout.write(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
