"""End-to-end public search generation build orchestrator (`mq-search-build`).

Orchestrates the audited public-search generation build pipeline defined in
`deploy/platform/public-search.md` without bypassing any authority, rights, or
replay-barrier gate:
  1. Sample Kafka end offsets via `platform -role public-search-workflow-worker search-build sample-replay-start`.
  2. Capture the MVCC owner snapshot manifest (procurement + optional organizations) via `search_snapshot._capture`.
  3. Register a fresh OpenSearch generation via `platform ... search-build begin`.
  4. Stream every snapshot page through a single reused `_assembly(environ)` owner projection
     (confirming current versions & rights on each page) and pipe to `load` / `seal`.
  5. Atomically persist all receipts (`replay-start.json`, `owner-snapshot.json`, `basis.json`,
     `generation.json`, `build-receipt.json`) in `--work-dir`.

Never auto-publishes the read alias: operators verify `replay-status` and relevance
comparison before running `platform ... search-build publish`.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from miaoqia.domain_intelligence.api.search_projection import ProjectionUnavailable
from miaoqia.domain_intelligence.application.search_snapshot import (
    DEFAULT_SECONDS,
    MAX_BATCH,
    MAX_HANDLES,
    MAX_SECONDS,
)
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.jsoncodec import MAX_BODY

from .heavy_disk_lock import acquire_heavy_disk_lock
from .search_projection import SEARCH_EXPORT_MAX_BODY, SNAPSHOT_CALLER, _assembly
from .search_snapshot import _capture

DEFAULT_PAGE_TIMEOUT_SECONDS = 15.0
DEFAULT_CMD_TIMEOUT_SECONDS = 30.0

CommandRunner = Callable[[list[str], bytes | None, float], bytes]


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _default_run_platform(platform_bin: str, environ: dict[str, str]) -> CommandRunner:
    def run(subargs: list[str], stdin_bytes: bytes | None, timeout: float) -> bytes:
        cmd = [platform_bin, "-role", "public-search-workflow-worker", "search-build", *subargs]
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            env=environ,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
            raise RuntimeError(f"search-build {' '.join(subargs)} failed (rc={proc.returncode}): {err}")
        return proc.stdout

    return run


def _verify_manifest(manifest: Any) -> tuple[str, str, int, list[list[dict[str, Any]]]]:
    """Fail-closed validation of owner snapshot manifest structure, handle_count, and snapshot_id digest."""
    if not isinstance(manifest, dict):
        raise ValueError("owner snapshot manifest must be a JSON object")
    snapshot_id = manifest.get("snapshot_id")
    as_of = manifest.get("as_of")
    handle_count = manifest.get("handle_count")
    pages = manifest.get("pages")
    if not isinstance(snapshot_id, str) or not snapshot_id.startswith("sha256:") or len(snapshot_id) != 71:
        raise ValueError("owner snapshot manifest has invalid snapshot_id")
    if not isinstance(as_of, str) or not as_of.strip():
        raise ValueError("owner snapshot manifest has invalid as_of")
    if type(handle_count) is not int or handle_count < 0:
        raise ValueError("owner snapshot manifest has invalid handle_count")
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise ValueError("owner snapshot manifest pages must be a list of handle lists")
    actual_handles = sum(len(page) for page in pages)
    if actual_handles != handle_count:
        raise ValueError(
            f"owner snapshot manifest handle_count mismatch: declared={handle_count} actual={actual_handles}"
        )
    body = {k: v for k, v in manifest.items() if k != "snapshot_id"}
    expected_id = "sha256:" + sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if snapshot_id != expected_id:
        raise ValueError("owner snapshot manifest snapshot_id digest mismatch")
    return snapshot_id, as_of, handle_count, pages


def run_build(
    *,
    work_dir: Path,
    environ: dict[str, str],
    run_platform: CommandRunner,
    page_size: int = MAX_BATCH,
    max_handles: int = MAX_HANDLES,
    snapshot_timeout_seconds: int = DEFAULT_SECONDS,
    page_timeout_seconds: float = DEFAULT_PAGE_TIMEOUT_SECONDS,
    cmd_timeout_seconds: float = DEFAULT_CMD_TIMEOUT_SECONDS,
    resume_work_dir: Path | None = None,
    projection_factory: Callable[[dict[str, str]], Any] = _assembly,
    snapshot_capturer: Callable[..., dict[str, Any]] | None = None,
    heavy_disk_lock_path: str | Path | None = None,
) -> dict[str, Any]:
    """Execute steps 1-4 of a public search generation build and return the build receipt."""
    started = time.monotonic()
    with acquire_heavy_disk_lock("mq-search-build", lock_path=heavy_disk_lock_path, environ=environ):
        return _run_build_locked(
            work_dir=work_dir,
            environ=environ,
            run_platform=run_platform,
            page_size=page_size,
            max_handles=max_handles,
            snapshot_timeout_seconds=snapshot_timeout_seconds,
            page_timeout_seconds=page_timeout_seconds,
            cmd_timeout_seconds=cmd_timeout_seconds,
            resume_work_dir=resume_work_dir,
            projection_factory=projection_factory,
            snapshot_capturer=snapshot_capturer,
            started=started,
        )


def _run_build_locked(
    *,
    work_dir: Path,
    environ: dict[str, str],
    run_platform: CommandRunner,
    page_size: int,
    max_handles: int,
    snapshot_timeout_seconds: int,
    page_timeout_seconds: float,
    cmd_timeout_seconds: float,
    resume_work_dir: Path | None,
    projection_factory: Callable[[dict[str, str]], Any],
    snapshot_capturer: Callable[..., dict[str, Any]] | None,
    started: float,
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)

    if resume_work_dir is not None:
        replay_start = json.loads((resume_work_dir / "replay-start.json").read_bytes())
        manifest = json.loads((resume_work_dir / "owner-snapshot.json").read_bytes())
        if not isinstance(replay_start, dict) or not replay_start:
            raise ValueError("resumed replay-start.json must be a non-empty JSON object")
        snapshot_id, as_of, handle_count, pages = _verify_manifest(manifest)
        if resume_work_dir.resolve() != work_dir.resolve():
            _atomic_write_json(work_dir / "replay-start.json", replay_start)
            _atomic_write_json(work_dir / "owner-snapshot.json", manifest)
    else:
        raw_offsets = run_platform(["sample-replay-start"], None, cmd_timeout_seconds)
        replay_start = json.loads(raw_offsets.decode("utf-8"))
        if not isinstance(replay_start, dict) or not replay_start:
            raise ValueError("sample-replay-start returned an invalid offsets map")
        _atomic_write_json(work_dir / "replay-start.json", replay_start)

        if snapshot_capturer is not None:
            manifest = snapshot_capturer(
                environ,
                page_size=page_size,
                max_handles=max_handles,
                timeout_seconds=snapshot_timeout_seconds,
            )
        else:
            raw_dsn = environ.get("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN", "")
            if not raw_dsn:
                raise ValueError("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN is required")
            try:
                url = make_url(raw_dsn).update_query_dict(
                    {"connect_timeout": str(max(2, min(5, snapshot_timeout_seconds)))}
                )
            except (ArgumentError, ValueError) as exc:
                raise ValueError("invalid MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN") from exc
            if url.drivername not in {"postgres", "postgresql", "postgresql+psycopg"}:
                raise ValueError("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN requires a PostgreSQL psycopg DSN")
            database = db.Database(url.render_as_string(hide_password=False), pool_size=1, pool_timeout=0.5)
            try:
                manifest = _capture(
                    database,
                    environ,
                    page_size=page_size,
                    max_handles=max_handles,
                    timeout_seconds=snapshot_timeout_seconds,
                )
            finally:
                database.close()
        snapshot_id, as_of, handle_count, pages = _verify_manifest(manifest)
        _atomic_write_json(work_dir / "owner-snapshot.json", manifest)

    basis = {
        "snapshot_id": snapshot_id,
        "as_of": as_of,
        "replay_start": replay_start,
    }
    _atomic_write_json(work_dir / "basis.json", basis)

    raw_begin = run_platform(
        ["begin"],
        json.dumps(basis, separators=(",", ":")).encode("utf-8"),
        cmd_timeout_seconds,
    )
    gen_payload = json.loads(raw_begin.decode("utf-8"))
    generation = str(gen_payload["generation"])
    _atomic_write_json(work_dir / "generation.json", {"generation": generation, "snapshot_id": snapshot_id})

    pages_loaded = 0
    mutations_loaded = 0

    if not pages:
        run_platform(["seal", generation, snapshot_id], b'{"mutations":[]}\n', cmd_timeout_seconds)
    else:
        with projection_factory(environ) as projection, reqctx.use(SNAPSHOT_CALLER):
            total_pages = len(pages)
            for idx, handles in enumerate(pages):
                deadline = time.monotonic() + page_timeout_seconds
                prepared = projection.prepare_snapshot_page(handles, deadline=deadline)
                body = json.dumps(
                    {"mutations": prepared.mutations},
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                if len(body) > SEARCH_EXPORT_MAX_BODY:
                    raise ProjectionUnavailable(f"snapshot page {idx} exceeds SEARCH_EXPORT_MAX_BODY ({len(body)} bytes)")
                prepared.confirm(deadline=deadline)
                cmd = "seal" if idx == total_pages - 1 else "load"
                run_platform([cmd, generation, snapshot_id], body, cmd_timeout_seconds)
                pages_loaded += 1
                mutations_loaded += len(prepared.mutations)

    receipt = {
        "generation": generation,
        "snapshot_id": snapshot_id,
        "as_of": as_of,
        "handle_count": int(manifest["handle_count"]),
        "pages_loaded": pages_loaded,
        "mutations_loaded": mutations_loaded,
        "sealed": True,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
        "work_dir": str(work_dir),
    }
    _atomic_write_json(work_dir / "build-receipt.json", receipt)
    return receipt


def main(argv: list[str] | None = None) -> int:
    default_page_size = 1 if os.environ.get("MIAOQIA_PUBLIC_SEARCH_NOTICE_CHUNKS") == "1" else MAX_BATCH
    ap = argparse.ArgumentParser(prog="mq-search-build", description=__doc__)
    ap.add_argument("--work-dir", required=True, help="Directory to persist build receipts and manifests")
    ap.add_argument("--platform-bin", default=os.environ.get("MIAOQIA_PLATFORM_BIN", "platform"),
                    help="Path to the Go platform binary (default: MIAOQIA_PLATFORM_BIN or 'platform')")
    ap.add_argument("--page-size", type=int, default=default_page_size,
                    help=f"Handles per snapshot page (1..{MAX_BATCH}; must be 1 when notice chunks are enabled)")
    ap.add_argument("--max-handles", type=int, default=MAX_HANDLES,
                    help=f"Maximum handles to capture (1..{MAX_HANDLES}, default: {MAX_HANDLES})")
    ap.add_argument("--snapshot-timeout-seconds", type=int, default=max(DEFAULT_SECONDS, 120),
                    help=f"Snapshot MVCC capture timeout in seconds (1..{MAX_SECONDS})")
    ap.add_argument("--page-timeout-seconds", type=float, default=DEFAULT_PAGE_TIMEOUT_SECONDS,
                    help="Per-page owner prepare/confirm deadline in seconds (1..60)")
    ap.add_argument("--cmd-timeout-seconds", type=float, default=DEFAULT_CMD_TIMEOUT_SECONDS,
                    help="Timeout for each Go search-build CLI invocation in seconds (5..120)")
    ap.add_argument("--resume-from", help="Optional existing work-dir with replay-start.json and owner-snapshot.json")
    ap.add_argument("--heavy-disk-lock-path", default=None, help="Override single-disk heavy job flock path")
    args = ap.parse_args(argv)

    if default_page_size == 1 and args.page_size != 1:
        ap.error("notice chunk projection requires --page-size 1")
    if not 1 <= args.page_size <= MAX_BATCH:
        ap.error(f"--page-size must be in 1..{MAX_BATCH}")
    if not 1 <= args.max_handles <= MAX_HANDLES:
        ap.error(f"--max-handles must be in 1..{MAX_HANDLES}")
    if not 1 <= args.snapshot_timeout_seconds <= MAX_SECONDS:
        ap.error(f"--snapshot-timeout-seconds must be in 1..{MAX_SECONDS}")
    if not 1.0 <= args.page_timeout_seconds <= 60.0:
        ap.error("--page-timeout-seconds must be in 1..60")
    if not 5.0 <= args.cmd_timeout_seconds <= 120.0:
        ap.error("--cmd-timeout-seconds must be in 5..120")

    environ = dict(os.environ)
    try:
        receipt = run_build(
            work_dir=Path(args.work_dir),
            environ=environ,
            run_platform=_default_run_platform(args.platform_bin, environ),
            page_size=args.page_size,
            max_handles=args.max_handles,
            snapshot_timeout_seconds=args.snapshot_timeout_seconds,
            page_timeout_seconds=args.page_timeout_seconds,
            cmd_timeout_seconds=args.cmd_timeout_seconds,
            resume_work_dir=Path(args.resume_from) if args.resume_from else None,
            heavy_disk_lock_path=args.heavy_disk_lock_path,
        )
    except SQLAlchemyError:
        print("mq-search-build failed: owner database unavailable", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"mq-search-build failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
