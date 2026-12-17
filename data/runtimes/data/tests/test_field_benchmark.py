"""Unit and tamper-safety tests for Stage 0B stratified independent field benchmark (`mq-field-benchmark`)."""
from __future__ import annotations

import json
from pathlib import Path
import re
import yaml

import pytest

from miaoqia.sdk import Document
from miaoqia.runtime_data.field_benchmark import (
    BENCHMARK_FIELDS,
    NoticeAnnotationPayload,
    _FieldLabelItem,
    _adjudicate_single_slot,
    _document_plain_text,
    _load_source_family_map,
    _verify_benchmark_quote_on_document,
    classify_cms_family,
    extract_system_fields,
    main as cli_main,
    run_adjudicate,
    run_eval,
    run_sample,
    score_annotations_against_system,
    select_equivalence_stratified_candidates,
    verify_annotation_item,
    wilson_ci_95,
)

REPO = Path(__file__).resolve().parents[4]
PACKS_DIR = REPO / "packs"


def _doc_from_paragraphs(lines: list[str]) -> Document:
    return Document({
        "snapshot_ref": "snp_01TEST000000000000000000001",
        "pipeline_version": "doc.html@1.0.0",
        "blocks": [
            {"index": idx, "kind": "paragraph", "text": txt}
            for idx, txt in enumerate(lines)
        ],
    })


def test_classify_cms_family_covers_all_active_sources():
    sources_yaml = PACKS_DIR / "information_domains" / "procurement" / "sources.yaml"
    data = yaml.safe_load(sources_yaml.read_text(encoding="utf-8"))
    families = set()
    for entry in data["sources"]:
        sid = entry["source_id"]
        fam = classify_cms_family(sid, PACKS_DIR)
        assert fam in {"zcy_json", "epoint_table", "national_ggzy", "ccgp_provincial", "soe_portal", "other"}
        families.add(fam)
    assert families == {"zcy_json", "epoint_table", "national_ggzy", "ccgp_provincial", "soe_portal", "other"}
    assert classify_cms_family("zhejiang-government-procurement", PACKS_DIR) == "zcy_json"
    assert classify_cms_family("jiangsu-ggzy-construction", PACKS_DIR) == "epoint_table"
    assert classify_cms_family("national-public-resources", PACKS_DIR) == "national_ggzy"
    assert classify_cms_family("beijing-ccgp", PACKS_DIR) == "ccgp_provincial"
    assert classify_cms_family("china-tender-soe", PACKS_DIR) == "soe_portal"


def test_wilson_ci_95_bounds():
    assert wilson_ci_95(0, 0) is None
    lo, hi = wilson_ci_95(0, 10)
    assert lo == 0.0 and 0.25 < hi < 0.35
    lo2, hi2 = wilson_ci_95(10, 10)
    assert 0.68 < lo2 < 0.78 and hi2 == 1.0
    lo3, hi3 = wilson_ci_95(50, 100)
    assert 0.40 <= lo3 < 0.41 and 0.59 < hi3 <= 0.605


def test_equivalence_group_dedup_and_golden_bench_exclusion():
    candidates = [
        # Group A shares cluster_id -> touches excluded fact_2 -> ENTIRE group dropped
        {
            "snp_id": "snp_1", "fact_id": "ntc_1", "cms_family": "zcy_json", "notice_type": "tender",
            "track": "medical_equipment", "cluster_id": "pcl_A", "project_id": "pp_A", "normalized_hash": "h1",
        },
        {
            "snp_id": "snp_2", "fact_id": "ntc_excluded_golden", "cms_family": "epoint_table", "notice_type": "tender",
            "track": "medical_equipment", "cluster_id": "pcl_A", "project_id": None, "normalized_hash": "h2",
        },
        # Group B has 2 duplicates across project_id & normalized_hash -> keep strictly 1
        {
            "snp_id": "snp_3", "fact_id": "ntc_3", "cms_family": "zcy_json", "notice_type": "award",
            "track": "it_software", "cluster_id": "pcl_B", "project_id": "pp_B", "normalized_hash": "h3",
        },
        {
            "snp_id": "snp_4", "fact_id": "ntc_4", "cms_family": "ccgp_provincial", "notice_type": "award",
            "track": "it_software", "cluster_id": None, "project_id": "pp_B", "normalized_hash": "h4",
        },
        # Group C distinct
        {
            "snp_id": "snp_5", "fact_id": "ntc_5", "cms_family": "national_ggzy", "notice_type": "contract",
            "track": "works_epc", "cluster_id": "pcl_C", "project_id": "pp_C", "normalized_hash": "h5",
        },
    ]
    selected, meta = select_equivalence_stratified_candidates(
        candidates,
        sample_size=10,
        seed=42,
        excluded_fact_ids={"ntc_excluded_golden"},
    )
    sel_fids = {c["fact_id"] for c in selected}
    assert "ntc_1" not in sel_fids
    assert "ntc_excluded_golden" not in sel_fids
    assert len(sel_fids & {"ntc_3", "ntc_4"}) == 1
    assert "ntc_5" in sel_fids
    assert len(selected) == 2
    assert meta["excluded_equivalence_groups"] == 1
    assert meta["eligible_equivalence_groups"] == 2


def test_verify_annotation_item_grounding_and_numeric_sanity():
    doc = _doc_from_paragraphs([
        "采购人：安徽省立医院",
        "项目编号：AHCG-2026-0099",
        "预算金额：120.5万元",
        "最高限价：1,180,000元",
        "投标截止时间：2026年12月28日09点30分",
    ])
    good_budget = _FieldLabelItem(
        state="present",
        number_value=1205000.0,
        quote_spans=["预算金额：120.5万元"],
    )
    chk_good = verify_annotation_item(doc, "budget_cny", good_budget, notice_type="tender")
    assert chk_good["grounding_ok"] is True
    assert chk_good["numeric_sanity_ok"] is True
    assert chk_good["needs_review"] is False

    # 10x unit error on 万元 must fail numeric_sanity_ok
    bad_unit = _FieldLabelItem(
        state="present",
        number_value=120.5,
        quote_spans=["预算金额：120.5万元"],
    )
    chk_bad_unit = verify_annotation_item(doc, "budget_cny", bad_unit, notice_type="tender")
    assert chk_bad_unit["grounding_ok"] is True
    assert chk_bad_unit["numeric_sanity_ok"] is False
    assert chk_bad_unit["needs_review"] is True

    # Fabricated quote not in document must fail grounding_ok
    bad_quote = _FieldLabelItem(
        state="present",
        text_value="合肥市人民医院",
        quote_spans=["采购人：合肥市人民医院"],
    )
    chk_bad_quote = verify_annotation_item(doc, "buyer_name", bad_quote, notice_type="tender")
    assert chk_bad_quote["grounding_ok"] is False
    assert chk_bad_quote["needs_review"] is True

    # Pre-award winner_names tagged undisclosed instead of not_applicable triggers rubric flag
    bad_rubric = _FieldLabelItem(state="undisclosed")
    chk_rubric = verify_annotation_item(doc, "winner_names", bad_rubric, notice_type="tender")
    assert chk_rubric["rubric_ok"] is False and chk_rubric["needs_review"] is True


def test_score_annotations_honest_denominator_and_tamper_guard(tmp_path: Path):
    def _empty_fields():
        return {f: {"state": "not_applicable"} for f in BENCHMARK_FIELDS}

    ann1_fields = _empty_fields()
    ann1_fields["buyer_name"] = {"state": "present", "text_value": "深圳市人民医院"}
    ann1_fields["budget_cny"] = {"state": "present", "number_value": 500000.0}
    ann1_fields["max_price_cny"] = {"state": "undisclosed"}
    ann1_fields["brands"] = {"state": "undisclosed"}
    ann1_fields["unit_price_cny"] = {"state": "unreadable_or_attachment_only"}

    ann2_fields = _empty_fields()
    ann2_fields["buyer_name"] = {"state": "present", "text_value": "广州医科大学附属第一医院"}
    ann2_fields["budget_cny"] = {"state": "present", "number_value": 800000.0}
    ann2_fields["max_price_cny"] = {"state": "undisclosed"}
    ann2_fields["project_code"] = {"state": "source_conflict"}

    annotations = [
        {
            "snp_id": "snp_1", "cms_family": "zcy_json", "notice_type": "tender", "status": "ok",
            "fields": ann1_fields,
        },
        {
            "snp_id": "snp_2", "cms_family": "epoint_table", "notice_type": "award", "status": "ok",
            "fields": ann2_fields,
        },
    ]
    system_by_snp = {
        "snp_1": {
            "buyer_name": "深圳市人民医院",
            "project_code": None,
            "budget_cny": None,        # missed on present
            "max_price_cny": 500000.0, # ungrounded fill on undisclosed!
            "bid_submission_at": None,
            "winner_names": ["错误中标人有限公司"],  # na_false_fill!
            "award_amount_cny": None,
            "brands": [],              # unknown_recognized on undisclosed!
            "model_specs": [],
            "unit_price_cny": [],
        },
        "snp_2": {
            "buyer_name": "广州市第二医院",  # wrong_value on present!
            "project_code": "X-1",
            "budget_cny": 800000.0,          # correct on present!
            "max_price_cny": None,           # unknown_recognized on undisclosed!
            "bid_submission_at": None,
            "winner_names": [],
            "award_amount_cny": None,
            "brands": [],
            "model_specs": [],
            "unit_price_cny": [],
        },
    }

    report = score_annotations_against_system(annotations, system_by_snp, min_stratum_n=2)
    buyer_m = report["overall_by_field"]["buyer_name"]
    assert buyer_m["n_present"] == 2
    assert buyer_m["correct"] == 1 and buyer_m["wrong_value"] == 1 and buyer_m["missed"] == 0
    assert buyer_m["present_recall"] == 0.5
    assert buyer_m["present_value_precision"] == 0.5
    assert buyer_m["unverified"] is False

    mp_m = report["overall_by_field"]["max_price_cny"]
    assert mp_m["n_undisclosed"] == 2
    assert mp_m["unknown_recognition_rate"] == 0.5
    assert mp_m["ungrounded_fill_rate"] == 0.5

    wn_m = report["overall_by_field"]["winner_names"]
    assert wn_m["n_not_applicable"] == 2 and wn_m["na_false_fill"] == 1

    up_m = report["overall_by_field"]["unit_price_cny"]
    assert up_m["n_unreadable_or_attachment_only"] == 1

    stratum = report["by_cms_family_notice_type_field"]["zcy_json|tender|buyer_name"]
    assert stratum["n_present"] == 1 and stratum["unverified"] is True

    # Extract system fields smoke test with awarded_items unit_price
    sys_ext = extract_system_fields(
        {
            "buyer_name": "测试医院",
            "project_code": "P-1",
            "budget_cny": "100000",
            "award_amount_cny": "90000",
            "winner_names": ["某医疗公司"],
            "brands": ["迈瑞"],
        },
        {
            "max_price": {"value": "95000", "currency": "CNY"},
            "lots": [
                {
                    "lot_key": "1",
                    "bid_results": [
                        {
                            "awarded_items": [
                                {"model": {"value": "SV300"}, "unit_price": {"value": "45000", "currency": "CNY"}}
                            ]
                        }
                    ],
                }
            ],
        },
    )
    assert sys_ext["max_price_cny"] == 95000.0
    assert sys_ext["model_specs"] == ["SV300"]
    assert sys_ext["unit_price_cny"] == [45000.0]

    # Tampered annotations.jsonl must fail SHA-256 check in eval
    bdir = tmp_path / "bench"
    bdir.mkdir()
    (bdir / "annotations.jsonl").write_text('{"status":"ok"}\n', encoding="utf-8")
    (bdir / "manifest.json").write_text(
        json.dumps({"annotations_file": "annotations.jsonl", "annotations_sha256": "sha256:" + "0" * 64}),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        run_eval(bench_dir=bdir, dom_dsn="postgresql://u:p@127.0.0.1:5432/dom")
    assert cli_main(["eval", "--bench-dir", str(bdir), "--dom-dsn", "postgresql://u:p@127.0.0.1:5432/dom"]) == 1


def test_cms_family_cache_truncation_quarantine_and_adjudication(tmp_path: Path):
    from compression import zstd
    import hashlib

    # 1) lru_cache hits on classify_cms_family
    _load_source_family_map.cache_clear()
    for _ in range(1000):
        assert classify_cms_family("zhejiang-government-procurement", PACKS_DIR) == "zcy_json"
    info = _load_source_family_map.cache_info()
    assert info.misses == 1 and info.hits == 999

    # 2) >120k doc preserves head + tables + tail + marks doc_truncated=True; full Document rescues undisclosed system hit
    long_doc_dict = {
        "snapshot_ref": "snp_long1",
        "pipeline_version": "doc.html@1.0.0",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "采购人：安徽省立医院"},
            {"index": 1, "kind": "paragraph", "text": "正文填充" * 20000},  # ~80k chars
            {"index": 2, "kind": "table", "rows": [[{"text": "中标单位：安徽迈瑞医疗科技有限公司"}, {"text": "中标金额：350万元"}]]},
            {"index": 3, "kind": "paragraph", "text": "补充说明" * 20000},  # pushes >120k
            {"index": 4, "kind": "paragraph", "text": "项目编号：AHCG-2026-8888"},
        ],
    }
    plain, trunc = _document_plain_text(long_doc_dict, max_chars=120_000)
    assert trunc is True and len(plain) <= 120_000
    assert "安徽迈瑞医疗科技有限公司" in plain
    assert "AHCG-2026-8888" in plain

    # 3) Quarantine unverified needs_review slots & rescue truncated doc system value via full Document
    long_doc = Document(long_doc_dict)
    fields = {f: {"state": "not_applicable"} for f in BENCHMARK_FIELDS}
    fields["buyer_name"] = {"state": "present", "text_value": "安徽省立医院", "verification": {"needs_review": False}}
    fields["project_code"] = {"state": "present", "text_value": "WRONG", "verification": {"needs_review": True, "reasons": ["unverified_quote_span"]}}
    fields["award_amount_cny"] = {"state": "undisclosed", "verification": {"needs_review": False}}
    rep_q = score_annotations_against_system(
        [{
            "snp_id": "snp_long1", "cms_family": "zcy_json", "notice_type": "award", "status": "ok",
            "doc_truncated": True, "fields": fields,
        }],
        {
            "snp_long1": {
                "buyer_name": "安徽省立医院",
                "project_code": None,
                "award_amount_cny": 3500000.0,
            }
        },
        docs_by_snp={"snp_long1": long_doc},
    )
    assert rep_q["quarantined_unverified_slots"] == 1
    assert rep_q["truncated_doc_system_grounded_slots"] == 1
    assert "project_code" not in rep_q["overall_by_field"] or rep_q["overall_by_field"]["project_code"]["n_present"] == 0
    assert rep_q["overall_by_field"]["award_amount_cny"]["ungrounded_fill"] == 0

    # 4) run_adjudicate repairs stage-rubric, unit scaling (万元), and demotes ungrounded guesses -> 0 remaining
    bdir = tmp_path / "adj"
    bdir.mkdir()
    adj_doc = {
        "snapshot_ref": "snp_adj1",
        "pipeline_version": "doc.html@1.0.0",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "采购人：苏州大学附属第一医院"},
            {"index": 1, "kind": "paragraph", "text": "预算金额：85万元"},
        ],
    }
    corpus_line = json.dumps({
        "snp_id": "snp_adj1", "fact_id": "ntc_adj1", "source_id": "jiangsu-ggzy-construction",
        "cms_family": "epoint_table", "notice_type": "tender", "track": "medical_equipment",
        "document_dict": adj_doc,
    }, ensure_ascii=False) + "\n"
    comp = zstd.compress(corpus_line.encode("utf-8"))
    (bdir / "corpus.jsonl.zst").write_bytes(comp)

    adj_fields = {f: {"state": "not_applicable", "verification": {"needs_review": False, "reasons": []}} for f in BENCHMARK_FIELDS}
    adj_fields["buyer_name"] = {
        "state": "present", "text_value": "苏州大学附属第一医院", "quote_spans": ["采购人：苏州大学附属第一医院"],
        "verification": {"grounding_ok": True, "numeric_sanity_ok": True, "rubric_ok": True, "needs_review": False, "reasons": []},
    }
    adj_fields["budget_cny"] = {
        "state": "present", "number_value": 85.0, "quote_spans": ["预算金额：85万元"],
        "verification": {"grounding_ok": True, "numeric_sanity_ok": False, "rubric_ok": True, "needs_review": True, "reasons": ["numeric_quote_mismatch"]},
    }
    adj_fields["winner_names"] = {
        "state": "undisclosed", "list_values": [], "quote_spans": [],
        "verification": {"grounding_ok": True, "numeric_sanity_ok": True, "rubric_ok": False, "needs_review": True, "reasons": ["expected_not_applicable_on_preaward"]},
    }
    adj_fields["project_code"] = {
        "state": "present", "text_value": "FAKE-999", "quote_spans": ["项目编号：FAKE-999"],
        "verification": {"grounding_ok": False, "numeric_sanity_ok": True, "rubric_ok": True, "needs_review": True, "reasons": ["unverified_quote_span"]},
    }
    ann_line = json.dumps({
        "snp_id": "snp_adj1", "fact_id": "ntc_adj1", "source_id": "jiangsu-ggzy-construction",
        "cms_family": "epoint_table", "notice_type": "tender", "track": "medical_equipment",
        "status": "ok", "fields": adj_fields,
    }, ensure_ascii=False) + "\n"
    (bdir / "annotations.jsonl").write_text(ann_line, encoding="utf-8")
    (bdir / "manifest.json").write_text(json.dumps({
        "seed": 123,
        "corpus_file": "corpus.jsonl.zst",
        "corpus_sha256": "sha256:" + hashlib.sha256(comp).hexdigest(),
        "annotations_file": "annotations.jsonl",
        "annotations_sha256": "sha256:" + hashlib.sha256(ann_line.encode("utf-8")).hexdigest(),
    }), encoding="utf-8")

    adj_res = run_adjudicate(bench_dir=bdir, min_audit_samples=1)
    assert adj_res["needs_review_before"] == 3
    assert adj_res["resolved_needs_review"] == 3
    assert adj_res["quarantined_remaining"] == 0
    rows_after = [json.loads(x) for x in (bdir / "annotations.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    f_after = rows_after[0]["fields"]
    assert f_after["budget_cny"]["number_value"] == 850000.0
    assert f_after["winner_names"]["state"] == "not_applicable"
    assert f_after["project_code"]["state"] == "undisclosed"


def test_run_sample_real_pg_attachments_receipts_and_golden_exclusion(tmp_path: Path):
    import os
    import random
    import time
    from urllib.parse import urlsplit, urlunsplit
    import psycopg
    from compression import zstd
    from miaoqia import domain_intelligence, evidence
    from miaoqia.kernel import db, ids
    from miaoqia.kernel.objectstore import open_object_store

    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")

    def _dsn(u_name: str, db_name: str) -> str:
        u = urlsplit(admin)
        return urlunsplit((u.scheme, f"{u_name}:pw@{u.hostname}:{u.port or 5432}", f"/{db_name}", u.query, ""))

    created: list[str] = []

    def _make():
        name = f"fbench{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
            c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
        created.append(name)
        return _dsn(f"{name}_owner", name)

    try:
        dom_dsn, evd_dsn = _make(), _make()
        db.migrate(dom_dsn, domain_intelligence.MIGRATIONS)
        db.migrate(evd_dsn, evidence.MIGRATIONS)

        obj_dir = tmp_path / "objects"
        obj_dir.mkdir()
        store = open_object_store(str(obj_dir))
        snp_id = ids.new("snp")
        doc_ref = f"normalized/doc.html@1.0.0/{snp_id}.json"
        doc_bytes = json.dumps({
            "snapshot_ref": snp_id,
            "pipeline_version": "doc.html@1.0.0",
            "blocks": [{"index": 0, "kind": "paragraph", "text": "采购人：合肥市第一人民医院"}],
        }, ensure_ascii=False).encode("utf-8")
        store.put(doc_ref, doc_bytes)
        store.put(f"raw/{snp_id}.html", b"<html>ok</html>")

        with psycopg.connect(evd_dsn, autocommit=True) as ec:
            ec.execute(
                """
                INSERT INTO evd_snapshots
                    (id, source_id, source_key, seq, normalized_hash, raw_sha256, body_sha256,
                     artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at)
                VALUES (%s, %s, %s, 1, %s, %s, %s, %s, %s, 'text/html', 'doc.html@1.0.0', '["public:zhejiang-zcy"]'::jsonb, now())
                """,
                (snp_id, "zhejiang-zcy", "k1", "sha256:" + "a" * 64, "sha256:" + "b" * 64, "sha256:" + "c" * 64, f"raw/{snp_id}.html", doc_ref),
            )
            ec.execute(
                "INSERT INTO evd_snapshot_attachments (snapshot_id, receipts) VALUES (%s, %s::jsonb)",
                (snp_id, json.dumps([{"part_key": "att1", "required": False, "status": "stored", "name": "boq.xlsx", "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}])),
            )

        fact_id = ids.new("ntc")
        rev_id = ids.new("exr")
        fact_content = {
            "id": fact_id,
            "version": 1,
            "info_domain": "INF-PROC",
            "classification": "public",
            "notice_type": "tender",
            "title": {"value": "医院CT采购招标公告"},
            "rights_tags": ["public:zhejiang-zcy"],
            "observed_at": "2026-12-01T00:00:00Z",
        }
        with psycopg.connect(dom_dsn, autocommit=True) as dc:
            dc.execute(
                "INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version) VALUES (%s, 'INF-PROC', 'tendering.notice', 'zhejiang-zcy', 'k1', 1, 1)",
                (fact_id,),
            )
            dc.execute(
                """
                INSERT INTO dom_fact_versions
                    (fact_id, version, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, content, observed_at, recorded_at)
                VALUES (%s, 1, %s, '1.0.0', %s, %s, '["title"]'::jsonb, '["public:zhejiang-zcy"]'::jsonb, %s::jsonb, now(), now())
                """,
                (fact_id, "sha256:" + "d" * 64, snp_id, rev_id, json.dumps(fact_content, ensure_ascii=False)),
            )
            dc.execute(
                """
                INSERT INTO dom_proc_notices_current
                    (fact_id, current_version, source_id, notice_type, title, region_code,
                     observed_at, published_at, published_at_source, published_at_estimated, first_observed_at, recorded_at)
                VALUES (%s, 1, 'zhejiang-zcy', 'tender', '医院CT采购招标公告', '330100', now(), now(), 'notice_body', false, now(), now())
                """,
                (fact_id,),
            )

        excl_path = tmp_path / "golden_excl.json"
        excl_path.write_text(json.dumps({"sample_ids": ["ntc_01TESTFB000000000000000999"]}), encoding="utf-8")

        out_dir = tmp_path / "out"
        manifest = run_sample(
            out_dir=out_dir,
            dom_dsn=dom_dsn,
            evd_dsn=evd_dsn,
            object_store_dir=str(obj_dir),
            packs_dir=PACKS_DIR,
            sample_size=1,
            seed=2026121701,
            exclude_ids_from=excl_path,
        )
        assert manifest["sample_size"] == 1
        assert manifest["golden_bench_overlap_count"] == 0
        assert manifest["golden_bench_exclusion_count"] == 1
        rows = [
            json.loads(line)
            for line in zstd.decompress((out_dir / "corpus.jsonl.zst").read_bytes()).decode("utf-8").splitlines()
            if line.strip()
        ]
        assert len(rows) == 1
        assert rows[0]["attachments"] == [{"filename": "boq.xlsx", "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}]

        # Also exercise the inline single-pass golden_stratified_select exclusion path (without exclude_ids_from)
        out_dir2 = tmp_path / "out2"
        manifest2 = run_sample(
            out_dir=out_dir2,
            dom_dsn=dom_dsn,
            evd_dsn=evd_dsn,
            object_store_dir=str(obj_dir),
            packs_dir=PACKS_DIR,
            sample_size=1,
            seed=2026121701,
        )
        assert manifest2["golden_bench_exclusion_count"] == 1
        assert manifest2["sample_size"] == 0  # single record in DB was picked by golden_bench (size 200) and cleanly excluded
        assert manifest2["golden_bench_overlap_count"] == 0
    finally:
        for name in created:
            with psycopg.connect(admin, autocommit=True) as c:
                c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
                c.execute(f"DROP ROLE IF EXISTS {name}_owner")


def test_cross_block_and_cross_cell_quote_verification_with_locality():
    blocks = [
        {"index": 0, "kind": "paragraph", "text": "某采购项目招标公告"},
        {"index": 1, "kind": "paragraph", "text": "预算金额："},
        {"index": 2, "kind": "paragraph", "text": "1539456.48"},
        {
            "index": 3,
            "kind": "table",
            "rows": [
                [{"text": "序号"}, {"text": "供应商名称"}, {"text": "中标价（万元）"}],
                [{"text": "1"}, {"text": "深圳某某科技有限公司"}, {"text": "31.614562"}],
            ],
        },
        *({"index": idx, "kind": "paragraph", "text": f"填充段落 {idx}"} for idx in range(4, 28)),
        {"index": 28, "kind": "paragraph", "text": "远端段落目标"},
    ]
    doc = Document({"snapshot_ref": "snp_CROSS01", "pipeline_version": "doc.html@1.0.0", "blocks": blocks})

    assert len(_verify_benchmark_quote_on_document(doc, "预算金额：\n1539456.48")) == 2
    assert len(_verify_benchmark_quote_on_document(doc, "深圳某某科技有限公司 | 31.614562")) == 2
    assert _verify_benchmark_quote_on_document(doc, "某采购项目招标公告\n远端段落目标") == []

    chk_budget = verify_annotation_item(
        doc,
        "budget_cny",
        _FieldLabelItem(state="present", number_value=1539456.48, quote_spans=["预算金额：\n1539456.48"]),
        notice_type="tender",
    )
    assert chk_budget["grounding_ok"] and chk_budget["numeric_sanity_ok"] and not chk_budget["needs_review"]

    chk_award = verify_annotation_item(
        doc,
        "award_amount_cny",
        _FieldLabelItem(state="present", number_value=316145.62, quote_spans=["31.614562"]),
        notice_type="award",
    )
    assert chk_award["grounding_ok"] and chk_award["numeric_sanity_ok"] and not chk_award["needs_review"]


def test_money_parsing_prefix_fullwidth_commas_and_subset_sum():
    doc = Document({
        "snapshot_ref": "snp_MONEY01",
        "pipeline_version": "doc.html@1.0.0",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "5. 预算金额（万元）：290"},
            {"index": 1, "kind": "paragraph", "text": "单价更正为：¥2，200.00。"},
            {"index": 2, "kind": "paragraph", "text": "最高限价（元）：216086,285673,71266"},
            {
                "index": 3,
                "kind": "table",
                "rows": [
                    [{"text": "序号"}, {"text": "分包"}, {"text": "标的预算"}, {"text": "采购项目最高限价"}],
                    [{"text": "1"}, {"text": "包1"}, {"text": "280000.00元"}, {"text": "280000.00元"}],
                    [{"text": "2"}, {"text": "包2"}, {"text": "560000.00元"}, {"text": "560000.00元"}],
                    [{"text": "3"}, {"text": "包3"}, {"text": "300000.00元"}, {"text": "300000.00元"}],
                ],
            },
        ],
    })

    chk1 = verify_annotation_item(
        doc,
        "budget_cny",
        _FieldLabelItem(state="present", number_value=2_900_000.0, quote_spans=["5. 预算金额（万元）：290"]),
        notice_type="tender",
    )
    assert chk1["numeric_sanity_ok"] and not chk1["needs_review"]

    chk2 = verify_annotation_item(
        doc,
        "unit_price_cny",
        _FieldLabelItem(state="present", number_list=[2200.0], quote_spans=["单价更正为：¥2，200.00。"]),
        notice_type="amendment",
    )
    assert chk2["numeric_sanity_ok"] and not chk2["needs_review"]

    chk3 = verify_annotation_item(
        doc,
        "max_price_cny",
        _FieldLabelItem(state="present", number_value=573025.0, quote_spans=["最高限价（元）：216086,285673,71266"]),
        notice_type="tender",
    )
    assert chk3["numeric_sanity_ok"] and not chk3["needs_review"]

    chk4 = verify_annotation_item(
        doc,
        "max_price_cny",
        _FieldLabelItem(
            state="present",
            number_value=1_140_000.0,
            quote_spans=[
                "1 | 包1 | 280000.00元 | 280000.00元",
                "2 | 包2 | 560000.00元 | 560000.00元",
                "3 | 包3 | 300000.00元 | 300000.00元",
            ],
        ),
        notice_type="tender",
    )
    assert chk4["numeric_sanity_ok"] and not chk4["needs_review"]


def test_unit_price_table_block_grounding_and_hallucination_rejection():
    rows = [[{"text": c} for c in ("序号", "品名", "品牌", "数量", "单价(元)")]]
    for i in range(1, 25):
        rows.append([{"text": str(i)}, {"text": f"耗材{i}"}, {"text": "XX"}, {"text": "10"}, {"text": str(100 + i)}])
    doc = Document({
        "snapshot_ref": "snp_UNIT01",
        "pipeline_version": "doc.html@1.0.0",
        "blocks": [{"index": 0, "kind": "table", "rows": rows}],
    })

    ok_item = _FieldLabelItem(
        state="present",
        number_list=[101.0, 102.0, 120.0, 124.0],
        quote_spans=["单价(元)", "1 | 耗材1 | XX | 10 | 101"],
    )
    chk_ok = verify_annotation_item(doc, "unit_price_cny", ok_item, notice_type="award")
    assert chk_ok["grounding_ok"] and chk_ok["numeric_sanity_ok"] and not chk_ok["needs_review"]

    bad_item = _FieldLabelItem(
        state="present",
        number_list=[101.0, 999999.0],
        quote_spans=["单价(元)", "1 | 耗材1 | XX | 10 | 101"],
    )
    chk_bad = verify_annotation_item(doc, "unit_price_cny", bad_item, notice_type="award")
    assert not chk_bad["numeric_sanity_ok"] and chk_bad["needs_review"]
    assert "numeric_quote_mismatch(val=999999.0)" in chk_bad["reasons"]


def test_adjudicate_recovers_missing_date_quote_reconciles_list_and_never_demotes():
    doc = _doc_from_paragraphs([
        "采购人：某某中心",
        "6.1响应文件递交截止时间为：【2026年12月24日09时00分】。",
        "最高限价（元）：216086,285673,71266",
        "本项目未写品牌型号。",
    ])

    slot_date = {
        "state": "present",
        "text_value": "2026-12-24T09:00:00+08:00",
        "number_value": None,
        "list_values": [],
        "number_list": [],
        "quote_spans": [],
        "notes": "",
        "verification": {"grounding_ok": False, "numeric_sanity_ok": True, "rubric_ok": True, "needs_review": True, "reasons": ["missing_quote_span"]},
    }
    res_date = _adjudicate_single_slot(doc, "bid_submission_at", slot_date, notice_type="tender")
    assert res_date["state"] == "present"
    assert not res_date["verification"]["needs_review"]
    assert res_date["quote_spans"] == ["6.1响应文件递交截止时间为：【2026年12月24日09时00分】。"]

    slot_max = {
        "state": "present",
        "text_value": None,
        "number_value": None,
        "list_values": [],
        "number_list": [216086.0, 285673.0, 71266.0],
        "quote_spans": ["最高限价（元）：216086,285673,71266"],
        "notes": "",
        "verification": {"grounding_ok": True, "numeric_sanity_ok": False, "rubric_ok": True, "needs_review": True, "reasons": ["missing_or_nonpos_number"]},
    }
    res_max = _adjudicate_single_slot(doc, "max_price_cny", slot_max, notice_type="tender")
    assert res_max["state"] == "present"
    assert res_max["number_value"] == 573025.0
    assert not res_max["verification"]["needs_review"]

    # Must NEVER blindly demote unverified `present` to `undisclosed`
    slot_ungrounded = {
        "state": "present",
        "text_value": "完全不存在的虚构厂商",
        "number_value": None,
        "list_values": [],
        "number_list": [],
        "quote_spans": ["完全不存在的引用片段"],
        "notes": "",
        "verification": {"grounding_ok": False, "numeric_sanity_ok": True, "rubric_ok": True, "needs_review": True, "reasons": ["unverified_quote_span"]},
    }
    res_ungrounded = _adjudicate_single_slot(doc, "buyer_name", slot_ungrounded, notice_type="tender")
    assert res_ungrounded["state"] == "present"
    assert res_ungrounded["text_value"] == "完全不存在的虚构厂商"
    assert res_ungrounded["verification"]["needs_review"] is True

    slot_num_mismatch = {
        "state": "present",
        "text_value": None,
        "number_value": 999999.0,
        "list_values": [],
        "number_list": [],
        "quote_spans": ["最高限价（元）：216086,285673,71266"],
        "notes": "",
        "verification": {"grounding_ok": True, "numeric_sanity_ok": False, "rubric_ok": True, "needs_review": True, "reasons": ["numeric_quote_mismatch(val=999999.0)"]},
    }
    res_num = _adjudicate_single_slot(doc, "budget_cny", slot_num_mismatch, notice_type="tender")
    assert res_num["state"] == "present"
    assert res_num["number_value"] == 999999.0
    assert res_num["verification"]["needs_review"] is True


def test_stage0b_manifest_yaml_hashes_and_zero_quarantine():
    manifest_path = REPO / "contracts" / "reviews" / "stage0b-field-benchmark-v1.yaml"
    assert manifest_path.is_file(), f"Missing frozen Stage 0B review manifest: {manifest_path}"
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    files = data["artifacts"]["files"]
    assert set(files.keys()) == {
        "corpus.jsonl.zst",
        "annotations.jsonl",
        "manifest.json",
        "sample_summary.json",
        "annotate_summary.json",
        "adjudicate_summary.json",
        "baseline_report.json",
    }
    for name, digest in files.items():
        assert isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest), f"Bad sha256 for {name}: {digest!r}"
    adj = data["annotation_and_adjudication"]["adjudication"]
    assert adj["quarantined_remaining"] == 0
    assert adj["present_verbatim_verified_pct"] == 100.0
    assert data["evaluation_summary"]["quarantined_unverified_slots"] == 0


