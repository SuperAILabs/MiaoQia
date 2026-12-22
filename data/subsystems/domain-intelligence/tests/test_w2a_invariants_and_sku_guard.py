"""Unit tests for Milestone W2 Wave W2-A (strict grouped decimals, NoticeInvariantSpec, SKU guard, short query boundary)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from miaoqia.domain_intelligence.application.queries import Queries
from miaoqia.domain_intelligence.domain.award_item_quotes import build_item_quote_row
from miaoqia.sdk import Document
from miaoqia.sdk.document import Span
from miaoqia.sdk.sku_hygiene import ValidProductNameSpec, clean_sku_item_name_with_flags, is_org_name_column_shift
from miaoqia.sdk.zh import parse_money, parse_strict_grouped_decimal
from miaoqia_pack_procurement.invariants import NoticeInvariantSpec


def test_parse_strict_grouped_decimal_rejects_malformed_commas():
    assert parse_strict_grouped_decimal("1,234,567.89") == Decimal("1234567.89")
    assert parse_strict_grouped_decimal("160000") == Decimal("160000")
    assert parse_strict_grouped_decimal("￥3,200.50") == Decimal("3200.50")
    assert parse_strict_grouped_decimal("100000,60000") is None
    assert parse_strict_grouped_decimal("111331,68431.9") is None
    assert parse_strict_grouped_decimal(True) is None
    assert parse_money("100000,60000元") is None
    assert parse_money("111331,68431.9元") is None


def test_notice_invariant_spec_money_and_locality():
    assert NoticeInvariantSpec.check_max_price_vs_budget(Decimal("653636.5"), Decimal("6536365000")) == "max_price_10000x_wan_scale"
    assert NoticeInvariantSpec.check_max_price_vs_budget(Decimal("19600"), Decimal("5365400")) == "max_price_exceeds_budget_1_2x"
    assert NoticeInvariantSpec.check_max_price_vs_budget(Decimal("100000"), Decimal("115000")) is None

    fact = {
        "budget": {"value": "690316.5", "currency": "CNY"},
        "max_price": {"value": "6903165000", "currency": "CNY"},
        "lots": [
            {
                "lot_key": "1",
                "budget": {"value": "653636.5", "currency": "CNY"},
                "max_price": {"value": "6536365000", "currency": "CNY"},
            },
            {
                "lot_key": "2",
                "budget": {"value": "36680", "currency": "CNY"},
                "max_price": {"value": "36680", "currency": "CNY"},
            },
        ],
    }
    repairs = NoticeInvariantSpec.enforce_notice_money_invariants(fact)
    assert "max_price" not in fact
    assert "max_price" not in fact["lots"][0]
    assert fact["lots"][1]["max_price"]["value"] == "36680"
    assert any("dropped_lot_max_price:1:max_price_10000x_wan_scale" == r for r in repairs)
    assert any("dropped_notice_max_price:max_price_10000x_wan_scale" == r for r in repairs)

    assert NoticeInvariantSpec.check_lot_award_conservation(Decimal("1000"), [Decimal("600"), Decimal("440")]) is True
    assert NoticeInvariantSpec.check_lot_award_conservation(Decimal("1000"), [Decimal("600"), Decimal("500")]) is False
    assert NoticeInvariantSpec.check_item_price_arithmetic(Decimal("100"), Decimal("3"), Decimal("300")) is True
    assert NoticeInvariantSpec.check_item_price_arithmetic(Decimal("100"), Decimal("3"), Decimal("900")) is False

    doc = Document({
        "snapshot_ref": "snp_" + "0" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {
                "index": 0,
                "kind": "table",
                "rows": [
                    [{"text": "标包1"}, {"text": "100万元"}],
                    [{"text": "标包2"}, {"text": "200万元"}],
                ],
            }
        ],
    })
    sp_r0 = Span(text="标包1", block=0, char_start=0, char_end=3, row=0, col=0)
    sp_r0_amt = Span(text="100万元", block=0, char_start=0, char_end=5, row=0, col=1)
    sp_r1_amt = Span(text="200万元", block=0, char_start=0, char_end=5, row=1, col=1)
    assert NoticeInvariantSpec.check_table_row_locality(doc, {"lot": sp_r0, "amount": sp_r0_amt}) is True
    assert NoticeInvariantSpec.check_table_row_locality(doc, {"lot": sp_r0, "amount": sp_r1_amt}) is False


def test_sku_hygiene_and_build_item_quote_row():
    assert is_org_name_column_shift("浙江人民出版社有限公司") is True
    assert is_org_name_column_shift("中心供氧设备") is False
    assert is_org_name_column_shift("医院信息系统") is False

    cleaned, had_etc, rej = clean_sku_item_name_with_flags("▲监护仪等")
    assert cleaned == "监护仪"
    assert had_trailing_etc_ok(had_etc)
    assert rej is None

    ok, nm, reason = ValidProductNameSpec.validate("呼吸机", unit_norm="unknown", require_discrete_unit=True)
    assert ok is False and nm == "呼吸机" and reason == "non_discrete_or_unknown_unit"

    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    common = dict(
        fact_id="ntc_01TEST00000000000000000001",
        fact_version=1,
        snapshot_ref="snp_01TEST00000000000000000001",
        revision_ref="exr_01TEST00000000000000000001",
        source_id="zhejiang-government-procurement",
        notice_type="award",
        project_id="pp_01TEST00000000000000000001",
        cluster_id="pcl_01TEST00000000000000000001",
        lot_key_norm="1",
        quote_source="body_item",
        row_ordinal=0,
        winner_name="某供应商",
        winner_org_id=None,
        winner_evidence_ref=None,
        buyer_name="某医院",
        buyer_org_id=None,
        region_code="330100",
        province_code="33",
        categories=["medical_equipment"],
        published_at=now,
        observed_at=now,
        is_medical=True,
    )
    dropped = build_item_quote_row(item_dict={"name": {"value": "浙江人民出版社有限公司"}}, **common)
    assert dropped is None

    etc_row = build_item_quote_row(
        item_dict={
            "name": {"value": "心电监护仪等"},
            "unit_price": {"value": "25000", "currency": "CNY"},
            "unit_price_unit": {"value": "台"},
            "quantity": {"value": "2", "unit": "台"},
        },
        **common,
    )
    assert etc_row is not None
    assert etc_row["item_name"] == "心电监护仪"
    assert etc_row["is_comparable_unit_price"] is False
    assert etc_row["comparability_reason"] == "bundled_or_pro_rata_scope"


def had_trailing_etc_ok(val: bool) -> bool:
    return val is True


def test_queries_short_english_sku_boundary_excludes_model_prefix():
    sql, params = Queries._build_award_item_where(query="CT")
    assert params["q_re"] == "(^|[^A-Za-z0-9_-])CT([^A-Za-z0-9_-]|$)"
    assert "q.item_name_norm ~* :q_re" in sql
    assert "q.brand_canonical ~* :q_re" in sql
    assert "q.model_norm" not in sql
    assert "q.model_raw" not in sql
    assert "q.spec_raw" not in sql


def test_w2c2b_lot_sum_ceiling_and_sku_center_suffix():
    from miaoqia.sdk.sku_hygiene import is_org_name_column_shift
    from miaoqia_pack_procurement.invariants import NoticeInvariantSpec

    # 1. Summary/total lot row double-count: [188679.25, 188679.24, 377358.49] vs budget 377358.49
    fact_dup = {
        "budget": {"value": "377358.49", "currency": "CNY"},
        "lots": [
            {"lot_key": "1", "max_price": {"value": "188679.25", "currency": "CNY"}},
            {"lot_key": "2", "max_price": {"value": "188679.24", "currency": "CNY"}},
            {"lot_key": "3", "max_price": {"value": "377358.49", "currency": "CNY"}},
        ],
    }
    rep_dup = NoticeInvariantSpec.enforce_notice_money_invariants(fact_dup)
    assert "dropped_lot_summary_max_price_dup:3" in rep_dup
    assert "max_price" not in fact_dup["lots"][2]
    assert fact_dup["lots"][0]["max_price"]["value"] == "188679.25"
    assert fact_dup["lots"][1]["max_price"]["value"] == "188679.24"

    # 2. Top-level max_price exceeding single-lot budget sum (e.g. snp_01M86JA17)
    fact_lot_bgt = {
        "max_price": {"value": "3623900", "currency": "CNY"},
        "lots": [{"lot_key": "3", "budget": {"value": "165100", "currency": "CNY"}}],
    }
    rep_lb = NoticeInvariantSpec.enforce_notice_money_invariants(fact_lot_bgt)
    assert any(r.startswith("dropped_notice_max_price:") for r in rep_lb)
    assert "max_price" not in fact_lot_bgt

    # 3. Excessive multi-lot sum with no summary match drops all lot max_price
    fact_excess = {
        "budget": {"value": "100000", "currency": "CNY"},
        "lots": [
            {"lot_key": "1", "max_price": {"value": "70000", "currency": "CNY"}},
            {"lot_key": "2", "max_price": {"value": "80000", "currency": "CNY"}},
        ],
    }
    rep_ex = NoticeInvariantSpec.enforce_notice_money_invariants(fact_excess)
    assert "dropped_lot_max_price_sum_exceeds_budget:1" in rep_ex
    assert "dropped_lot_max_price_sum_exceeds_budget:2" in rep_ex
    assert "max_price" not in fact_excess["lots"][0] and "max_price" not in fact_excess["lots"][1]

    # 4. sku_hygiene: institutional centers rejected; machining/surgical centers preserved
    assert is_org_name_column_shift("上海铂仕医疗科技有限公司") is True
    assert is_org_name_column_shift("警察局") is True
    assert is_org_name_column_shift("某市疾控中心") is True
    assert is_org_name_column_shift("高速高精五轴联动加工中心") is False
    assert is_org_name_column_shift("骨科微创手术中心") is False
    assert is_org_name_column_shift("AI多模态资源中心") is False


def test_w2c2b_tender_notice_extracts_caigou_xiangmu_yusuan():
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    doc = Document({
        "snapshot_ref": "snp_01TEST00000000000000000001",
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "level": 1, "text": "某卫生院医疗设备采购项目公开招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某市卫生院"},
            {"index": 2, "kind": "paragraph", "text": "4、采购项目预算：960000元（其中包1：449600元 包2：510400元）"},
        ],
    })
    ext = TenderNoticeExtractor()
    ctx = ExtractionContext(doc, f"proc.tender-notice@{ext.version}")
    res = ext.extract(doc, ctx)
    assert len(res.facts) == 1
    assert res.facts[0]["budget"]["value"] == "960000"


def test_w3a_canonicalize_delivery_scope_zero_regex():
    import miaoqia.domain_intelligence.domain.award_item_quotes as aiq_mod

    for attr in dir(aiq_mod):
        assert not attr.startswith("_DELIVERY_SCOPE_") or not attr.endswith("_RE"), attr
    assert aiq_mod.canonicalize_delivery_scope("货物采购及安装") == "delivered_and_installed"
    assert aiq_mod.canonicalize_delivery_scope("含安装调试及免费质保") == "delivered_and_installed"
    assert aiq_mod.canonicalize_delivery_scope("交付验收") == "delivered_only"
    assert aiq_mod.canonicalize_delivery_scope("不含安装") == "equipment_only"
    assert aiq_mod.canonicalize_delivery_scope("免费质保期2年") == "delivered_with_warranty"
    assert aiq_mod.canonicalize_delivery_scope("不含质保") is None
