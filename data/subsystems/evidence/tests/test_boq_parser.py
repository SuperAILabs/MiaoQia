"""Tests for Stage 2 async idempotent BoQ attachment table parser."""
from __future__ import annotations

import hashlib
import io
import zipfile

from sqlalchemy import text

from miaoqia.evidence import MIGRATIONS
from miaoqia.evidence.application.boq_parser import (
    BOQ_PARSER_VERSION,
    BoQExtractionCandidate,
    BoQItemCandidate,
    parse_attachment_boq,
)
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.objectstore import FilesystemObjectStore


def _make_evd_db(pg_factory):
    dsns = pg_factory()
    db.migrate(dsns["owner"], MIGRATIONS)
    return db.Database(dsns["app"]), dsns


def _build_minimal_xlsx_bytes(rows: list[list[str]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="xml" ContentType="application/xml"/></Types>')
        zf.writestr("xl/workbook.xml", '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheets><sheet name="BoQ" sheetId="1" r:id="rId1" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/></sheets></workbook>')
        zf.writestr("xl/_rels/workbook.xml.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        row_xml = []
        for r_idx, row in enumerate(rows, start=1):
            cells = []
            for c_idx, val in enumerate(row, start=1):
                col = chr(ord("A") + c_idx - 1)
                cells.append(f'<c r="{col}{r_idx}" t="inlineStr"><is><t>{val}</t></is></c>')
            row_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>{"".join(row_xml)}</sheetData></worksheet>',
        )
    return buf.getvalue()


def _build_minimal_docx_bytes(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="xml" ContentType="application/xml"/></Types>')
        ps = "".join(f"<w:p><w:r><w:t>{ln}</w:t></w:r></w:p>" for ln in lines)
        zf.writestr("word/document.xml", f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>{ps}</w:body></w:document>')
    return buf.getvalue()


def test_boq_parser_xlsx_deterministic_and_idempotent(pg_factory, tmp_path) -> None:
    evd_db, _ = _make_evd_db(pg_factory)
    store = FilesystemObjectStore(tmp_path / "store")
    xlsx_bytes = _build_minimal_xlsx_bytes([
        ["序号", "货物名称", "品牌", "规格型号", "数量", "单位", "单价（元）", "总价（元）"],
        ["1", "便携式彩色多普勒超声系统", "迈瑞", "M9 Pro", "2", "台", "700000", "1400000"],
        ["2", "多导睡眠呼吸监测仪", "神踪", "PSM-E", "2", "台", "100000", "350000"],  # arithmetic mismatch
        ["合计", "", "", "", "", "", "", "1750000"],
    ])
    sha = hashlib.sha256(xlsx_bytes).hexdigest()
    art_ref = f"raw/{sha}"
    store.put(art_ref, xlsx_bytes)

    with reqctx.use(reqctx.service("test-boq")):
        res1 = parse_attachment_boq(
            evd_db,
            store,
            attachment_sha256=sha,
            artifact_ref=art_ref,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename="boq.xlsx",
            parent_source_id="zhejiang-ggzy",
            parent_rights_tags=["public:zhejiang-ggzy"],
            allow_llm=False,
        )
        assert res1.status == "parsed_deterministic"
        assert res1.cached_hit is False
        assert res1.attachment_snapshot_id is not None
        assert res1.revision_id is not None
        assert len(res1.extracted_items) == 2
        assert res1.extracted_items[0]["brand"]["value"] == "迈瑞"
        assert res1.extracted_items[0]["unit_price"]["value"] == "700000"
        assert res1.extracted_items[0]["unit_price_unit"]["value"] == "台"
        assert not res1.extracted_items[0].get("arithmetic_mismatch")
        assert res1.extracted_items[1].get("arithmetic_mismatch") is True

        # Idempotent second run hits evd_boq_parse_runs cache without creating a second snapshot.
        res2 = parse_attachment_boq(
            evd_db,
            store,
            attachment_sha256=sha,
            artifact_ref=art_ref,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename="boq.xlsx",
            parent_source_id="zhejiang-ggzy",
            parent_rights_tags=["public:zhejiang-ggzy"],
            allow_llm=False,
        )
        assert res2.cached_hit is True
        assert res2.attachment_snapshot_id == res1.attachment_snapshot_id

        with evd_db.tx() as econn:
            run_row = econn.execute(
                text("SELECT comparable_count, item_count FROM evd_boq_parse_runs WHERE attachment_sha256 = :s AND parser_version = :pv"),
                {"s": sha, "pv": BOQ_PARSER_VERSION},
            ).one()
            assert run_row == (1, 2)


def test_boq_parser_llm_fallback_runs_outside_pg_tx_and_caches(pg_factory, tmp_path) -> None:
    evd_db, _ = _make_evd_db(pg_factory)
    store = FilesystemObjectStore(tmp_path / "store")
    docx_bytes = _build_minimal_docx_bytes([
        "分项报价明细清单：",
        "品目1：便携式彩超 迈瑞 M9 Pro，数量 2台，单价 680000元/台，合价 1360000元",
    ])
    sha = hashlib.sha256(docx_bytes).hexdigest()
    art_ref = f"raw/{sha}"
    store.put(art_ref, docx_bytes)

    in_tx_calls: list[bool] = []
    orig_tx = evd_db.tx
    active_depth = {"n": 0}

    from contextlib import contextmanager

    @contextmanager
    def _tracked_tx(*args, **kwargs):
        active_depth["n"] += 1
        try:
            with orig_tx(*args, **kwargs) as conn:
                yield conn
        finally:
            active_depth["n"] -= 1

    evd_db.tx = _tracked_tx

    class _StubProposer:
        model = "gpt-6.1-terra"
        calls = 0

        def stream_structured(self, *, instructions, input_text, text_format, reasoning_effort=None):
            self.calls += 1
            in_tx_calls.append(active_depth["n"] > 0)
            cand = BoQExtractionCandidate(
                items=[
                    BoQItemCandidate(
                        name_quote="便携式彩超",
                        brand_quote="迈瑞",
                        model_quote="M9 Pro",
                        spec_quote=None,
                        manufacturer_quote=None,
                        quantity_quote="2",
                        unit_quote="台",
                        unit_price_quote="680000元",
                        unit_price_unit_quote="台",
                        total_price_quote="1360000元",
                        tax_regime_quote=None,
                        delivery_scope_quote=None,
                    )
                ]
            )
            return cand, {"input_tokens": 100, "output_tokens": 50, "reasoning_tokens": 10}, 120, None

    proposer = _StubProposer()
    with reqctx.use(reqctx.service("test-boq-llm")):
        res1 = parse_attachment_boq(
            evd_db,
            store,
            attachment_sha256=sha,
            artifact_ref=art_ref,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename="boq.docx",
            parent_source_id="sjtu-cg",
            parent_rights_tags=["public:sjtu-cg"],
            proposer=proposer,
            allow_llm=True,
        )
        assert res1.status == "parsed_llm"
        assert in_tx_calls == [False]  # ZERO LLM HTTP inside open PG transactions
        assert len(res1.extracted_items) == 1
        assert res1.extracted_items[0]["unit_price"]["value"] == "680000"

        # Second invocation hits cache with zero extra LLM call.
        res2 = parse_attachment_boq(
            evd_db,
            store,
            attachment_sha256=sha,
            artifact_ref=art_ref,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename="boq.docx",
            parent_source_id="sjtu-cg",
            parent_rights_tags=["public:sjtu-cg"],
            proposer=proposer,
            allow_llm=True,
        )
        assert res2.cached_hit is True
        assert proposer.calls == 1


def test_boq_parser_distinct_attachments_mint_distinct_ev_ids(pg_factory, tmp_path) -> None:
    evd_db, _ = _make_evd_db(pg_factory)
    store = FilesystemObjectStore(tmp_path / "store")
    rows_a = [
        ["序号", "货物名称", "品牌", "规格型号", "数量", "单位", "单价（元）", "总价（元）"],
        ["1", "彩色多普勒超声", "迈瑞", "Resona R9", "1", "台", "1200000", "1200000"],
    ]
    rows_b = [
        ["序号", "货物名称", "品牌", "规格型号", "数量", "单位", "单价（元）", "总价（元）"],
        ["1", "全自动生化分析仪", "联影", "BS-2000M", "1", "台", "850000", "850000"],
    ]
    bytes_a = _build_minimal_xlsx_bytes(rows_a)
    bytes_b = _build_minimal_xlsx_bytes(rows_b)
    sha_a = hashlib.sha256(bytes_a).hexdigest()
    sha_b = hashlib.sha256(bytes_b).hexdigest()
    store.put(f"raw/{sha_a}", bytes_a)
    store.put(f"raw/{sha_b}", bytes_b)

    with reqctx.use(reqctx.service("test-boq-distinct")):
        res_a = parse_attachment_boq(
            evd_db, store, attachment_sha256=sha_a, artifact_ref=f"raw/{sha_a}",
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename="a.xlsx", parent_source_id="zhejiang-ggzy",
            parent_rights_tags=["public:zhejiang-ggzy"], allow_llm=False,
        )
        res_b = parse_attachment_boq(
            evd_db, store, attachment_sha256=sha_b, artifact_ref=f"raw/{sha_b}",
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename="b.xlsx", parent_source_id="sjtu-cg",
            parent_rights_tags=["public:sjtu-cg"], allow_llm=False,
        )
        ev_a = res_a.extracted_items[0]["unit_price"]["prov"]["evidence_ref"]
        ev_b = res_b.extracted_items[0]["unit_price"]["prov"]["evidence_ref"]
        assert res_a.attachment_snapshot_id != res_b.attachment_snapshot_id
        assert ev_a != ev_b
        with evd_db.tx() as econn:
            snp_by_ev = dict(
                econn.execute(
                    text("SELECT id, snapshot_id FROM evd_evidence_refs WHERE id = ANY(CAST(:ids AS text[]))"),
                    {"ids": [ev_a, ev_b]},
                ).all()
            )
    assert snp_by_ev == {
        ev_a: res_a.attachment_snapshot_id,
        ev_b: res_b.attachment_snapshot_id,
    }
