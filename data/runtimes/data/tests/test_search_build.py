"""Tests for the turnkey public search generation build orchestrator (`mq-search-build`)."""
from __future__ import annotations

import contextlib
from hashlib import sha256
import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from miaoqia.domain_intelligence.api.search_projection import ProjectionUnavailable
from miaoqia.runtime_data import search_build
from miaoqia.runtime_data.heavy_disk_lock import HeavyDiskLockError, acquire_heavy_disk_lock
from miaoqia.runtime_data.search_projection import SEARCH_EXPORT_MAX_BODY


def _signed_manifest(pages: list[list[dict]], *, as_of: str = "2026-11-25T08:00:00Z") -> dict:
    body = {
        "as_of": as_of,
        "handle_count": sum(len(p) for p in pages),
        "pages": pages,
    }
    digest = "sha256:" + sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {"snapshot_id": digest, **body}


@dataclass
class _FakePrepared:
    mutations: list[dict]
    fail_confirm: bool = False
    confirmed: bool = False

    def confirm(self, *, deadline: float) -> None:
        assert deadline > 0
        if self.fail_confirm:
            raise ProjectionUnavailable("rights changed before confirm")
        self.confirmed = True


class _FakeProjection:
    def __init__(self, *, fail_on_id: str | None = None, fail_confirm: bool = False, oversize: bool = False):
        self.fail_on_id = fail_on_id
        self.fail_confirm = fail_confirm
        self.oversize = oversize
        self.pages_seen: list[list[dict]] = []

    def prepare_snapshot_page(self, handles: list[dict], *, deadline: float) -> _FakePrepared:
        assert deadline > 0
        self.pages_seen.append(handles)
        if self.fail_on_id and any(h["id"] == self.fail_on_id for h in handles):
            raise RuntimeError("stale handle during build")
        muts = [
            {
                "ref": {"kind": "notice", "domain": "INF-PROC", "id": h["id"], "version": str(h["version"])},
                "revision": 1,
                "withdrawn": False,
                **({"title": "X" * (SEARCH_EXPORT_MAX_BODY + 16)} if self.oversize else {}),
            }
            for h in handles
        ]
        return _FakePrepared(mutations=muts, fail_confirm=self.fail_confirm)


def test_run_build_multi_page_and_resume(tmp_path):
    calls: list[tuple[list[str], dict | None]] = []
    offsets = {
        "public.acquisition": {"0": 1},
        "public.domain": {"0": 10},
        "public.entity": {"0": 0},
        "public.evidence": {"0": 5},
    }
    manifest = _signed_manifest([
        [{"id": "ntc_00000000000000000000000001", "version": 1}, {"id": "ntc_00000000000000000000000002", "version": 1}],
        [{"id": "ntc_00000000000000000000000003", "version": 2}],
    ])

    def fake_platform(subargs: list[str], stdin_bytes: bytes | None, _timeout: float) -> bytes:
        parsed = json.loads(stdin_bytes.decode("utf-8")) if stdin_bytes is not None else None
        calls.append((subargs, parsed))
        if subargs == ["sample-replay-start"]:
            return json.dumps(offsets).encode("utf-8")
        if subargs == ["begin"]:
            return json.dumps({"generation": "000000000000000000000000000000ab"}).encode("utf-8")
        return b""

    proj = _FakeProjection()

    @contextlib.contextmanager
    def fake_assembly(_environ):
        yield proj

    work_dir = tmp_path / "build-1"
    receipt = search_build.run_build(
        work_dir=work_dir,
        environ={},
        run_platform=fake_platform,
        projection_factory=fake_assembly,
        snapshot_capturer=lambda *_a, **_kw: manifest,
    )

    assert receipt["generation"] == "000000000000000000000000000000ab"
    assert receipt["snapshot_id"] == manifest["snapshot_id"]
    assert receipt["pages_loaded"] == 2
    assert receipt["mutations_loaded"] == 3
    assert receipt["sealed"] is True
    assert [c[0][0] for c in calls] == ["sample-replay-start", "begin", "load", "seal"]
    for fname in ("replay-start.json", "owner-snapshot.json", "basis.json", "generation.json", "build-receipt.json"):
        assert (work_dir / fname).exists()

    # Resume from work_dir skips sample-replay-start/capture AND copies audit bundle into work_dir_2.
    calls.clear()
    work_dir_2 = tmp_path / "build-2"
    receipt2 = search_build.run_build(
        work_dir=work_dir_2,
        environ={},
        run_platform=fake_platform,
        resume_work_dir=work_dir,
        projection_factory=fake_assembly,
    )
    assert receipt2["sealed"] is True
    assert [c[0][0] for c in calls] == ["begin", "load", "seal"]
    assert (work_dir_2 / "replay-start.json").exists()
    assert (work_dir_2 / "owner-snapshot.json").exists()


def test_run_build_empty_snapshot_and_fail_closed_guards(tmp_path):
    calls: list[list[str]] = []

    def fake_platform(subargs: list[str], stdin_bytes: bytes | None, _timeout: float) -> bytes:
        calls.append(subargs)
        if subargs == ["sample-replay-start"]:
            return b'{"public.domain":{"0":0}}'
        if subargs == ["begin"]:
            return b'{"generation":"000000000000000000000000000000cd"}'
        if subargs[0] == "seal":
            assert stdin_bytes == b'{"mutations":[]}\n'
        return b""

    empty_manifest = _signed_manifest([])
    res = search_build.run_build(
        work_dir=tmp_path / "empty",
        environ={},
        run_platform=fake_platform,
        snapshot_capturer=lambda *_a, **_kw: empty_manifest,
    )
    assert res["sealed"] is True and res["pages_loaded"] == 0
    assert [c[0] for c in calls] == ["sample-replay-start", "begin", "seal"]

    # 1. Tampered snapshot_id on --resume-from is rejected BEFORE calling begin.
    tampered_dir = tmp_path / "tampered-src"
    tampered_dir.mkdir()
    (tampered_dir / "replay-start.json").write_text('{"public.domain":{"0":0}}', encoding="utf-8")
    good = _signed_manifest([[{"id": "ntc_00000000000000000000000001", "version": 1}]])
    (tampered_dir / "owner-snapshot.json").write_text(
        json.dumps({**good, "snapshot_id": "sha256:" + "0" * 64}), encoding="utf-8"
    )
    calls.clear()
    with pytest.raises(ValueError, match="digest mismatch"):
        search_build.run_build(
            work_dir=tmp_path / "tampered-out",
            environ={},
            run_platform=fake_platform,
            resume_work_dir=tampered_dir,
        )
    assert calls == []

    # 2. Mismatched handle_count on --resume-from is rejected BEFORE calling begin.
    mismatch_dir = tmp_path / "mismatch-src"
    mismatch_dir.mkdir()
    (mismatch_dir / "replay-start.json").write_text('{"public.domain":{"0":0}}', encoding="utf-8")
    (mismatch_dir / "owner-snapshot.json").write_text(
        json.dumps({**good, "handle_count": 500}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="handle_count mismatch"):
        search_build.run_build(
            work_dir=tmp_path / "mismatch-out",
            environ={},
            run_platform=fake_platform,
            resume_work_dir=mismatch_dir,
        )
    assert calls == []

    # 3. confirm() raising prevents load/seal from ever being invoked.
    calls.clear()

    @contextlib.contextmanager
    def confirm_fail_assembly(_environ):
        yield _FakeProjection(fail_confirm=True)

    with pytest.raises(ProjectionUnavailable, match="rights changed"):
        search_build.run_build(
            work_dir=tmp_path / "confirm-fail",
            environ={},
            run_platform=fake_platform,
            projection_factory=confirm_fail_assembly,
            snapshot_capturer=lambda *_a, **_kw: good,
        )
    assert [c[0] for c in calls] == ["sample-replay-start", "begin"]

    # 4. Page exceeding MAX_BODY fails closed before confirm/load/seal.
    calls.clear()

    @contextlib.contextmanager
    def oversize_assembly(_environ):
        yield _FakeProjection(oversize=True)

    with pytest.raises(ProjectionUnavailable, match="MAX_BODY"):
        search_build.run_build(
            work_dir=tmp_path / "oversize",
            environ={},
            run_platform=fake_platform,
            projection_factory=oversize_assembly,
            snapshot_capturer=lambda *_a, **_kw: good,
        )
    assert [c[0] for c in calls] == ["sample-replay-start", "begin"]

    # 5. Stale page mid-build fails closed without calling seal.
    calls.clear()
    two_page = _signed_manifest([
        [{"id": "ntc_00000000000000000000000001", "version": 1}],
        [{"id": "ntc_00000000000000000000000099", "version": 1}],
    ])

    @contextlib.contextmanager
    def stale_assembly(_environ):
        yield _FakeProjection(fail_on_id="ntc_00000000000000000000000099")

    with pytest.raises(RuntimeError, match="stale handle"):
        search_build.run_build(
            work_dir=tmp_path / "stale",
            environ={},
            run_platform=fake_platform,
            projection_factory=stale_assembly,
            snapshot_capturer=lambda *_a, **_kw: two_page,
        )
    assert "seal" not in [c[0] for c in calls]


def test_run_build_rejects_when_heavy_disk_lock_held(tmp_path: Path):
    """Stage 0A Lock B: mq-search-build refuses concurrent execution while mq-version-compact holds lock."""
    lock_path = tmp_path / "heavy-disk.lock"
    good = _signed_manifest([[{"id": "ntc_00000000000000000000000001", "version": 1}]])
    calls: list[tuple] = []

    def fail_if_called(*_a, **_kw):
        calls.append(("called",))
        return good

    with acquire_heavy_disk_lock("mq-version-compact", lock_path=lock_path):
        with pytest.raises(HeavyDiskLockError, match="mq-version-compact"):
            search_build.run_build(
                work_dir=tmp_path / "blocked-build",
                environ={},
                run_platform=lambda *_a, **_kw: fail_if_called(),
                snapshot_capturer=fail_if_called,
                heavy_disk_lock_path=lock_path,
            )
    assert calls == []

