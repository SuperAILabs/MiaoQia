"""Unit and tamper-safety tests for Stage 0B stratified independent field benchmark (`mq-field-benchmark`)."""
from __future__ import annotations

import json
from pathlib import Path
import yaml

import pytest

from miaoqia.sdk import Document
from miaoqia.runtime_data.field_benchmark import (
    BENCHMARK_FIELDS,
    NoticeAnnotationPayload,
    _FieldLabelItem,
    _document_plain_text,
    _load_source_family_map,
    classify_cms_family,
    extract_system_fields,
    main as cli_main,
    run_adjudicate,
    run_eval,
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

