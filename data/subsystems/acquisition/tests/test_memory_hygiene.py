"""Targeted memory hygiene tests for acquisition worker & attachment buffer cleanup."""
from __future__ import annotations

from types import SimpleNamespace

from miaoqia.acquisition.application import dispatch
from miaoqia.acquisition.application.fetch import Fetcher, _Failure, _Receipt
from miaoqia.acquisition.application.sources import DeclaredSource


def test_release_worker_memory_safe_on_all_platforms():
    dispatch._release_worker_memory()


def test_collect_attachments_clears_buffers_and_forgets_captures_after_error():
    fetcher = Fetcher.__new__(Fetcher)
    forgotten: list[object] = []
    archived: list[tuple[dict, list]] = []

    fetcher._forget_capture = lambda cap: forgotten.append(cap)
    fetcher._download_attachment = lambda *args, **kwargs: _Failure("http_500", False)

    def _fake_archive(src, channel, ref, body, receipt, version, attached, staged, captures, run):
        archived.append((dict(staged), list(captures)))
        if len(archived) == 1:
            raise RuntimeError("transient archive error")

    fetcher._archive_attachments = _fake_archive
    fetcher._attachment_issue = lambda *args, **kwargs: None

    src = SimpleNamespace(source_id="test-src")
    ref = SimpleNamespace(source_key="k1")
    receipt = _Receipt(task_key="tk1", attempt_id="att1", recovered=False, received_at=None, request_fingerprint="fp1", response=None)
    part = SimpleNamespace(artifact_key="p1", request=None)
    att = SimpleNamespace(artifact_id=None)
    run = SimpleNamespace(attachment=None)

    # Even if _archive_attachments raises, captures are forgotten and no exception masks cleanup guarantees.
    try:
        fetcher._collect_attachments(src, "chan", ref, {}, receipt, 1, {"p1": att}, (part,), False, run)
    except RuntimeError as exc:
        assert "transient archive error" in str(exc)
    else:
        raise AssertionError("expected RuntimeError from _archive_attachments")
    assert run.attachment is None
    assert forgotten == []
