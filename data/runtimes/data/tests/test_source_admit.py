"""Unit and real-PostgreSQL tests for mq-source-admit (50-sample New-Source Admission Gate)."""
from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import random
import time
from urllib.parse import urlsplit, urlunsplit
import zipfile

import psycopg
import pytest
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject

from miaoqia import acquisition, evidence
from miaoqia.acquisition.api.handlers import AccessContract, FetchRequest, SourceBlocked, Window
from miaoqia.acquisition.application.sources import CatalogSource, DeclaredSource
from miaoqia.evidence.application.live import LiveIngest
from miaoqia.evidence.application.pipeline import Artifact, Attachment, Pipeline
from miaoqia.evidence.extensions import packs as evd_packs
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.objectstore import open_object_store
from miaoqia.runtime_data import source_admit
from miaoqia.runtime_data.source_admit import main as cli_main

REPO = Path(__file__).resolve().parents[4]
PACKS_DIR = REPO / "packs"


def _make_simple_pdf(lines: list[str]) -> bytes:
    w = PdfWriter()
    cmap = (
        "/CIDInit /ProcSet findresource begin\n12 dict begin begincmap\n/CMapType 2 def\n"
        "1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
        "1 beginbfrange <0000> <FFFF> <0000> endbfrange\nendcmap CMapName currentdict /CMap defineresource pop end end"
    )
    touni = DecodedStreamObject()
    touni.set_data(cmap.encode("ascii"))
    touni_ref = w._add_object(touni)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type0"),
        NameObject("/BaseFont"): NameObject("/STSong-Light"),
        NameObject("/Encoding"): NameObject("/Identity-H"),
        NameObject("/ToUnicode"): touni_ref,
        NameObject("/DescendantFonts"): ArrayObject([w._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/CIDFontType0"),
            NameObject("/BaseFont"): NameObject("/STSong-Light"),
            NameObject("/CIDSystemInfo"): DictionaryObject({}),
        }))]),
    })
    font_ref = w._add_object(font)
    page = w.add_blank_page(width=595, height=842)
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
    ops = ["BT /F1 12 Tf 50 750 Td"]
    for line in lines:
        ops.append(f"0 -20 Td <{line.encode('utf-16-be').hex()}> Tj")
    ops.append("ET")
    st = DecodedStreamObject()
    st.set_data("\n".join(ops).encode("ascii"))
    page[NameObject("/Contents")] = w._add_object(st)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _write_clean_samples(root: Path, count: int, *, include_attachment_at: int | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        sdir = root / f"s-{i:03d}"
        sdir.mkdir()
        if i == include_attachment_at:
            html = (
                f"<html><body><h1>第{i}医院医疗设备采购招标公告</h1>"
                "<p>项目编号：ADMIT-ATT-001</p>"
                "<p>采购人：请见附件</p>"
                "<p>预算金额：260万元</p>"
                "<p>投标截止时间：2026年12月28日 09:30</p>"
                "<p>发布时间：2026-12-08</p></body></html>"
            )
            (sdir / "raw.html").write_text(html, encoding="utf-8")
            att_dir = sdir / "attachments"
            att_dir.mkdir()
            pdf_bytes = _make_simple_pdf([f"采购人：山东省第{i}人民医院", "设备数量：10台"])
            (att_dir / "buyer.pdf").write_bytes(pdf_bytes)
        elif i % 2 == 0:
            html = (
                f"<html><body><h1>山东省第{i}医院彩超医疗设备采购招标公告</h1>"
                f"<p>项目编号：SD-T-{i:03d}</p>"
                f"<p>采购人：山东省第{i}人民医院</p>"
                "<p>预算金额：320万元</p>"
                "<p>投标截止时间：2026年12月28日 09:30</p>"
                "<p>发布时间：2026-12-08</p></body></html>"
            )
            (sdir / "raw.html").write_text(html, encoding="utf-8")
        else:
            html = (
                f"<html><body><h1>山东省第{i}小学教学楼建设施工总承包中标结果公告</h1>"
                f"<p>项目编号：SD-A-{i:03d}</p>"
                f"<p>招标人：山东省第{i}教育局</p>"
                f"<p>中标人名称：山东建工第{i}工程有限公司</p>"
                "<p>中标金额：480万元</p>"
                "<p>发布时间：2026-12-08</p></body></html>"
            )
            (sdir / "raw.html").write_text(html, encoding="utf-8")


def test_source_admit_50_clean_samples_with_attachment_admits(tmp_path):
    sdir = tmp_path / "clean_50"
    _write_clean_samples(sdir, 50, include_attachment_at=4)
    out = tmp_path / "admit_report.json"
    rc = cli_main([
        "--source", "shandong-test",
        "--from-dir", str(sdir),
        "--packs", str(PACKS_DIR),
        "--min-samples", "50",
        "--out", str(out),
    ])
    assert rc == 0, out.read_text(encoding="utf-8")
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["decision"] == "ADMIT"
    assert rep["metrics"]["sample_count"] == 50
    assert rep["metrics"]["procurement_category_yield"] == 1.0
    assert rep["metrics"]["buyer_yield"] == 1.0
    assert rep["metrics"]["award_priced_yield"] == 1.0
    assert rep["metrics"]["tender_budget_yield"] == 1.0


@pytest.mark.parametrize("mode,expected_rc,expected_decision", [
    ("nav", 1, "REJECT"),
    ("header_winner", 1, "REJECT"),
    ("low_yield", 1, "REJECT"),
    ("login_wall", 2, "DEFER_ACCESS_REVIEW"),
    ("invalid_content", 1, "REJECT"),
])
def test_source_admit_rejects_and_defers_failures(tmp_path, monkeypatch, mode, expected_rc, expected_decision, capsys):
    sdir = tmp_path / mode
    _write_clean_samples(sdir, 50)
    bad = sdir / "s-000"
    if mode == "nav":
        (bad / "raw.html").write_text(
            "<html><body><h1>首页 -> 交易信息 -> 政府采购</h1><p>内容</p></body></html>",
            encoding="utf-8",
        )
    elif mode == "header_winner":
        # Simulate a buggy new-source parser leaking table-header text "职务" into candidate bid_results
        from miaoqia.sdk import ExtractionResult
        class _LeakyExtractor:
            id = "leaky.test"
            version = "0.0.1"
            fact_types = ("tendering.notice",)
            def applies(self, doc, meta): return True
            def extract(self, doc, ctx):
                title = doc.block_span(0)
                return ExtractionResult(facts=[{
                    "notice_type": "candidate",
                    "title": ctx.text(title),
                    "lots": [{"lot_key": "1", "bid_results": [{"stage": "candidate", "rank": 1, "bidder": {"name_raw": "职务", "prov": ctx.prov(title, 0.9)}}]}],
                }])
        orig_load = evd_packs.load
        monkeypatch.setattr(evd_packs, "load", lambda packs_dir: [
            evd_packs.PackExtractor("INF-PROC", "1.0.0", _LeakyExtractor(), lambda d, f, e: [])
        ] if str(packs_dir) else orig_load(packs_dir))
    elif mode == "low_yield":
        for i in range(25):
            ((sdir / f"s-{i:03d}") / "raw.html").write_text(
                "<html><body><h1>某综合服务招标公告</h1>"
                "<p>具体采购需求内容较长但不含采购人与金额标签字段，仅作低覆盖率负向测试样本。</p>"
                "<p>发布时间：2026-12-08</p></body></html>",
                encoding="utf-8",
            )
    elif mode == "login_wall":
        (bad / "raw.html").write_text(
            "<html><body><p>请先登录后查看招标文件及公告详情，需输入验证码或进行滑块验证。</p></body></html>",
            encoding="utf-8",
        )
    elif mode == "invalid_content":
        shutil_dir = bad / "raw.pdf"
        (bad / "raw.html").unlink()
        shutil_dir.write_bytes(b"corrupt-non-pdf-payload")

    rc = cli_main([
        "--source", "shandong-test",
        "--from-dir", str(sdir),
        "--packs", str(PACKS_DIR),
        "--min-samples", "50",
    ])
    captured = capsys.readouterr()
    assert rc == expected_rc, (captured.out, captured.err)
    out = json.loads(captured.out)
    assert out["decision"] == expected_decision


@pytest.mark.parametrize("kind,expected_rc,expected_decision", [
    ("blocked", 2, "DEFER_ACCESS_REVIEW"),
    ("invalid_list", 1, "REJECT"),
])
def test_source_admit_from_live_handles_blocked_and_invalid_list(monkeypatch, kind, expected_rc, expected_decision, capsys):
    class _FakeHandler:
        channels = ("tender",)
        windowed = False
        def list_request(self, ch, win, page):
            return FetchRequest(method="GET", url="https://example.invalid/list")
        def parse_list(self, ch, resp):
            raise ValueError("unexpected list shape")

    class _FakeTransport:
        def send(self, *args, **kwargs):
            if kind == "blocked":
                raise SourceBlocked("http_403_waf")
            return type("Resp", (), {"status": 200, "body": b"bad", "media_type": "text/html", "url": "https://example.invalid"})()

    declared = DeclaredSource(
        source_id="live-test",
        handler_ref="m:C",
        handler=_FakeHandler(),
        access=AccessContract(min_interval_seconds=1, throttle_backoff_seconds=2, max_attempts=1, timeout_seconds=5),
    )
    entry = CatalogSource(
        source_id="live-test",
        readiness="ready",
        access_mode="http_html",
        declaration=declared,
        admission="staged",
    )
    monkeypatch.setattr(source_admit.acq_sources, "for_validation", lambda packs, sid: (entry, declared))
    monkeypatch.setattr(source_admit, "UrllibTransport", _FakeTransport)
    rc = cli_main(["--source", "live-test", "--from-live", "--packs", str(PACKS_DIR), "--min-samples", "5"])
    out = json.loads(capsys.readouterr().out)
    assert rc == expected_rc, out
    assert out["decision"] == expected_decision


def test_source_admit_from_live_preserves_since_until_for_windowed(monkeypatch, capsys):
    seen_windows: list[Window] = []

    class _WindowedHandler:
        channels = ("tender",)
        windowed = True

        def list_request(self, ch, win, page):
            seen_windows.append(win)
            return FetchRequest(method="GET", url="https://example.invalid/list")

        def parse_list(self, ch, resp):
            raise SourceBlocked("http_403_waf")

    class _FakeTransport:
        def send(self, *args, **kwargs):
            return type("Resp", (), {"status": 200, "body": b"", "media_type": "text/html", "url": "https://example.invalid/list"})()

    declared = DeclaredSource(
        source_id="win-test",
        handler_ref="m:C",
        handler=_WindowedHandler(),
        access=AccessContract(min_interval_seconds=1, throttle_backoff_seconds=2, max_attempts=1, timeout_seconds=5),
    )
    entry = CatalogSource(
        source_id="win-test",
        readiness="ready",
        access_mode="http_json",
        declaration=declared,
        admission="staged",
    )
    monkeypatch.setattr(source_admit.acq_sources, "for_validation", lambda packs, sid: (entry, declared))
    monkeypatch.setattr(source_admit, "UrllibTransport", _FakeTransport)
    rc = cli_main([
        "--source", "win-test",
        "--from-live",
        "--packs", str(PACKS_DIR),
        "--since", "2026-11-15",
        "--until", "2026-12-09",
        "--min-samples", "5",
    ])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["decision"] == "DEFER_ACCESS_REVIEW"
    assert seen_windows == [Window(date(2026, 11, 15), date(2026, 12, 9))]


def test_source_admit_reports_no_applicable_extractor():
    sample = source_admit.SampleInput(
        sample_id="non-proc-1",
        source_id="anhui-ggzy-construction",
        source_key="non-proc-1",
        media_type="text/html",
        raw=b"<html><body><h1>\xe4\xb8\x8e\xe6\x8b\x9b\xe9\x87\x87\xe6\x97\xa0\xe5\x85\xb3\xe7\x9a\x84\xe6\x99\xae\xe9\x80\x9a\xe5\x85\xac\xe5\x91\x8a</h1><p>\xe6\xad\xa3\xe6\x96\x87\xe5\x86\x85\xe5\xae\xb9</p></body></html>",
        observed_at=datetime(2026, 12, 9, tzinfo=timezone.utc),
        source_url="https://example.invalid/notice/1",
        published_on=date(2026, 12, 9),
    )
    report = source_admit.evaluate_admission(
        "anhui-ggzy-construction",
        [sample],
        packs_dir=PACKS_DIR,
        min_samples=1,
    )
    assert report["decision"] == "REJECT"
    assert report["metrics"]["validation_error_count"] == 1
    assert "validation_error_count=1" in report["failed_gates"]
    assert any(d.get("issue") == "no_applicable_extractor" for d in report["diagnostics"])


def _admin_dsn(admin: str, user: str, dbname: str) -> str:
    u = urlsplit(admin)
    return urlunsplit((u.scheme, f"{user}:pw@{u.hostname}:{u.port or 5432}", f"/{dbname}", u.query, ""))


def test_source_admit_from_db_with_phase5b_attachment(tmp_path):
    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    evd_name = f"sadme_{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
    acq_name = f"sadma_{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
    with psycopg.connect(admin, autocommit=True) as c:
        for nm in (evd_name, acq_name):
            c.execute(f"CREATE ROLE {nm}_owner LOGIN PASSWORD 'pw'")
            c.execute(f"CREATE DATABASE {nm} OWNER {nm}_owner")
    evd_owner = _admin_dsn(admin, f"{evd_name}_owner", evd_name)
    acq_owner = _admin_dsn(admin, f"{acq_name}_owner", acq_name)
    try:
        db.migrate(evd_owner, evidence.MIGRATIONS)
        db.migrate(acq_owner, acquisition.MIGRATIONS)
        with psycopg.connect(acq_owner, autocommit=True) as ac:
            ac.execute(
                "INSERT INTO acq_sources(source_id, handler, access) "
                "VALUES ('zhejiang-test', 'test:Handler', '{}'::jsonb)"
            )
            fp_ok = "sha256:" + hashlib.sha256(b"req-ok").hexdigest()
            ac.execute(
                "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, status, outcome, duration_ms, error) "
                "VALUES ('zhejiang-test', %s, 'GET', 'https://example.invalid/list', 200, 'ok', 15, NULL)",
                (fp_ok,),
            )

        evd_db = db.Database(evd_owner, pool_size=1)
        acq_db = db.Database(acq_owner, pool_size=1)
        obj_dir = tmp_path / "objects"
        store = open_object_store(obj_dir)
        pdf_bytes = _make_simple_pdf(["采购人：浙江省卫健委中心", "预算金额：180万元"])
        pdf_hash = "sha256:" + hashlib.sha256(pdf_bytes).hexdigest()
        att_ref = "raw/" + pdf_hash.removeprefix("sha256:")
        store.put(att_ref, pdf_bytes)
        pipeline = Pipeline(store, evd_packs.load(PACKS_DIR))
        live = LiveIngest(store, pipeline, adapters={})
        try:
            with reqctx.use(reqctx.service("test-admit-db")):
                for i in range(5):
                    raw = (
                        f"<html><body><h1>浙江省第{i}医疗设备采购招标公告</h1>"
                        "<p>采购人：请见附件</p>"
                        "<p>预算金额：详见附件</p>"
                        "<p>发布时间：2026-12-08</p></body></html>"
                    ).encode("utf-8")
                    raw_hash = "sha256:" + hashlib.sha256(raw).hexdigest()
                    raw_ref = "raw/" + raw_hash.removeprefix("sha256:")
                    store.put(raw_ref, raw)
                    env = {
                        "id": f"evt_test_{i}",
                        "type": "acquisition.notice.archived.v1",
                        "source": "miaoqia/acquisition",
                        "subject": raw_ref,
                        "miaoqiazone": reqctx.PUBLIC,
                        "data": {
                            "source_id": "zhejiang-test",
                            "notice_key": f"k-{i}",
                            "observation_version": 1,
                            "artifact_ref": raw_ref,
                            "content_hash": raw_hash,
                            "media_type": "text/html",
                            "rights_tags": ["public:zhejiang-test"],
                            "fetched_at": "2026-12-08T05:00:00Z",
                            "source_url": f"https://example.invalid/live/{i}",
                            "published_on": "2026-12-08",
                            "attachments": [
                                {
                                    "part_key": "buyer.pdf",
                                    "required": False,
                                    "status": "available",
                                    "name": "buyer.pdf",
                                    "artifact_ref": att_ref,
                                    "content_hash": pdf_hash,
                                    "media_type": "application/pdf",
                                    "size_bytes": len(pdf_bytes),
                                }
                            ],
                        },
                    }
                    with evd_db.tx() as conn:
                        live.on_archived(conn, env)

            loaded, inv_list, inv_content = source_admit._load_samples_from_db(
                "zhejiang-test", evd_db, str(obj_dir), 5, acq_db=acq_db
            )
            assert inv_list == 0
            assert inv_content == 0
            assert len(loaded) == 5
            assert all(s.source_url and s.source_url.startswith("https://example.invalid/live/") for s in loaded)
        finally:
            evd_db.close()
            acq_db.close()

        rc = cli_main([
            "--source", "zhejiang-test",
            "--from-db",
            "--evd-dsn", evd_owner,
            "--acq-dsn", acq_owner,
            "--object-store-dir", str(obj_dir),
            "--packs", str(PACKS_DIR),
            "--min-samples", "5",
            "--sample-limit", "5",
        ])
        assert rc == 0

        with psycopg.connect(acq_owner, autocommit=True) as ac:
            for idx, err_msg in enumerate(("invalid list payload", "invalid content body")):
                fp = "sha256:" + hashlib.sha256(f"req-bad-{idx}".encode()).hexdigest()
                ac.execute(
                    "INSERT INTO acq_fetch_attempts(source_id, fingerprint, method, url, status, outcome, duration_ms, error) "
                    "VALUES ('zhejiang-test', %s, 'GET', 'https://example.invalid/list', 200, 'invalid', 15, %s)",
                    (fp, err_msg),
                )
        evd_db2 = db.Database(evd_owner, pool_size=1)
        acq_db2 = db.Database(acq_owner, pool_size=1)
        try:
            _, bad_list, bad_content = source_admit._load_samples_from_db(
                "zhejiang-test", evd_db2, str(obj_dir), 5, acq_db=acq_db2
            )
            assert bad_list == 1
            assert bad_content == 1
        finally:
            evd_db2.close()
            acq_db2.close()
        rc_bad = cli_main([
            "--source", "zhejiang-test",
            "--from-db",
            "--evd-dsn", evd_owner,
            "--acq-dsn", acq_owner,
            "--object-store-dir", str(obj_dir),
            "--packs", str(PACKS_DIR),
            "--min-samples", "5",
            "--sample-limit", "5",
        ])
        assert rc_bad == 1
    finally:
        with psycopg.connect(admin, autocommit=True) as c:
            for nm in (evd_name, acq_name):
                c.execute(f"DROP DATABASE IF EXISTS {nm} WITH (FORCE)")
                c.execute(f"DROP ROLE IF EXISTS {nm}_owner")


def test_source_admit_from_live_fetches_dynamic_attachment_pdfs(monkeypatch):
    from miaoqia.acquisition.api.handlers import DetailFetch, DetailRef, FetchResponse, ListPage

    pdf_bytes = _make_simple_pdf(["采购人：上海交通大学测试采购人", "设备名称：高精度显微镜", "中标（成交）金额：1200000元"])

    class _DynAttHandler:
        source_id = "dyn-att-test"
        channels = ("gg",)
        windowed = False
        max_attachment_bytes = len(pdf_bytes) + 128

        def list_request(self, ch, win, page):
            return FetchRequest("GET", f"https://example.invalid/list?page={page}")

        def parse_list(self, ch, resp):
            ref = DetailRef("n1", "https://example.invalid/detail/n1", date(2026, 12, 11), "高精度显微镜中标公告")
            return ListPage((ref,), False)

        def detail_fetches(self, ch, ref):
            return (DetailFetch(ref.source_key, FetchRequest("GET", ref.source_url)),)

        def check_detail(self, resp):
            return None

        def attachment_fetches(self, ch, ref, body_resp):
            return (
                DetailFetch("notice-pdf", FetchRequest("GET", "https://example.invalid/att/n1.pdf"), kind="attachment", name="n1.pdf"),
                DetailFetch("bad-html", FetchRequest("GET", "https://example.invalid/att/err.html"), kind="attachment", name="err.html"),
            )

    class _FakeTransport:
        def send(self, req, timeout, **kwargs):
            if req.url.endswith(".pdf"):
                return FetchResponse(200, "application/pdf", pdf_bytes, req.url)
            if req.url.endswith("err.html"):
                return FetchResponse(200, "text/html", b"<html>404</html>", req.url)
            if "detail" in req.url:
                return FetchResponse(200, "text/html", b"<html><body><h1>\xe9\xab\x98\xe7\xb2\xbe\xe5\xba\xa6\xe6\x98\xbe\xe5\xbe\xae\xe9\x95\x9c\xe4\xb8\xad\xe6\xa0\x87\xe5\x85\xac\xe5\x91\x8a</h1></body></html>", req.url)
            return FetchResponse(200, "text/html", b"<html>list</html>", req.url)

    declared = DeclaredSource(
        source_id="dyn-att-test",
        handler_ref="m:D",
        handler=_DynAttHandler(),
        access=AccessContract(min_interval_seconds=1, throttle_backoff_seconds=2, max_attempts=1, timeout_seconds=5),
    )
    entry = CatalogSource(
        source_id="dyn-att-test",
        readiness="ready",
        access_mode="http_html",
        declaration=declared,
        admission="staged",
    )
    monkeypatch.setattr(source_admit.acq_sources, "for_validation", lambda packs, sid: (entry, declared))
    monkeypatch.setattr(source_admit, "UrllibTransport", _FakeTransport)

    samples, inv_list, inv_content, blocker = source_admit._load_samples_from_live(
        "dyn-att-test",
        PACKS_DIR,
        channel="gg",
        since=date(2026, 12, 11),
        until=date(2026, 12, 11),
        max_pages=1,
        limit=1,
    )
    assert blocker is None and inv_list == 0 and inv_content == 0
    assert len(samples) == 1
    assert [a.part_key for a in samples[0].attachments] == ["notice-pdf"]
    assert samples[0].attachment_bytes == {"notice-pdf": pdf_bytes}


def test_source_admit_from_live_balances_multi_channel_quota(monkeypatch):
    from miaoqia.acquisition.api.handlers import DetailFetch, DetailRef, FetchResponse, ListPage

    class _MultiChannelHandler:
        channels = ("works", "gp")
        windowed = False

        def list_request(self, ch, win, page):
            return FetchRequest(method="GET", url=f"https://example.invalid/list/{ch}?p={page}")

        def parse_list(self, ch, resp):
            refs = tuple(
                DetailRef(f"{ch}:{i}", f"https://example.invalid/detail/{ch}/{i}", date(2026, 12, 11), f"{ch} 招标公告 {i}")
                for i in range(1, 16)
            )
            return ListPage(refs, False)

        def detail_fetches(self, ch, ref):
            return (DetailFetch(ref.source_key, FetchRequest("GET", ref.source_url)),)

        def check_detail(self, resp):
            return None

    class _FakeTransport:
        def send(self, req, timeout, **kwargs):
            return FetchResponse(200, "text/html", b"<html><body><h1>\xe6\x8b\x9b\xe6\xa0\x87\xe5\x85\xac\xe5\x91\x8a</h1></body></html>", req.url)

    declared = DeclaredSource(
        source_id="multi-ch-test",
        handler_ref="m:M",
        handler=_MultiChannelHandler(),
        access=AccessContract(min_interval_seconds=1, throttle_backoff_seconds=2, max_attempts=1, timeout_seconds=5),
    )
    entry = CatalogSource(
        source_id="multi-ch-test",
        readiness="ready",
        access_mode="http_html",
        declaration=declared,
        admission="staged",
    )
    monkeypatch.setattr(source_admit.acq_sources, "for_validation", lambda packs, sid: (entry, declared))
    monkeypatch.setattr(source_admit, "UrllibTransport", _FakeTransport)

    samples, inv_list, inv_content, blocker = source_admit._load_samples_from_live(
        "multi-ch-test",
        PACKS_DIR,
        channel=None,
        since=date(2026, 12, 11),
        until=date(2026, 12, 11),
        max_pages=2,
        limit=10,
    )
    assert blocker is None and inv_list == 0 and inv_content == 0
    assert len(samples) == 10
    works_cnt = sum(1 for s in samples if s.source_key.startswith("works:"))
    gp_cnt = sum(1 for s in samples if s.source_key.startswith("gp:"))
    assert works_cnt == 5 and gp_cnt == 5
