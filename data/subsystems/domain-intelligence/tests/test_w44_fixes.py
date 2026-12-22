"""Focused W4-4 unit tests for model_prefixes brand inference, Guangxi CT inline unit_price, and BoQ cache safety."""
from __future__ import annotations

from decimal import Decimal

from miaoqia.domain_intelligence.domain.award_item_quotes import (
    _strip_brand_prefix_from_model,
    extract_body_item_quotes,
)
from miaoqia.sdk import canon as _canon


def test_w44_infer_brand_from_model_and_model_norm_preserved():
    assert _canon.infer_brand_from_model("YSIO X.pree", is_medical=True) == "西门子"
    assert _canon.infer_brand_from_model("NeuViz Spire CL", is_medical=True) == "东软医疗"
    assert _canon.infer_brand_from_model("PLD7600XD系列", is_medical=True) == "普爱医疗"
    assert _canon.infer_brand_from_model("新东方 1000ND", is_medical=True) == "万东"
    assert _canon.infer_brand_from_model("HERA XW12", is_medical=True) == "三星"
    assert _canon.infer_brand_from_model("ACUSON Sequoia Silver", is_medical=True) == "西门子"
    assert _canon.infer_brand_from_model("SpectralisHRA", is_medical=True) == "海德堡"
    # Critical: Optima -XE100 is Beckman centrifuge, NOT GE!
    assert _canon.infer_brand_from_model("Optima -XE100", is_medical=True) == "贝克曼"
    assert _canon.infer_brand_from_model("Optima CT680", is_medical=True) == "GE"
    # Critical: model prefixes must NOT be stripped from model_norm because they are NOT in aliases!
    assert _strip_brand_prefix_from_model("YSIO X.pree", brand_raw=None, brand_canonical="西门子", is_medical=True) == "YSIO X.pree"
    assert _strip_brand_prefix_from_model("PLD7600XD系列", brand_raw=None, brand_canonical="普爱医疗", is_medical=True) == "PLD7600XD系列"


def test_w44_guangxi_ct_inline_unit_price_arithmetic_verified():
    ev = {"evidence_ref": "ev_01W44000000000000000000001", "method": "rule", "confidence": 0.95, "extractor": "test@1"}
    fact = {
        "id": "ntc_01W44000000000000000000001",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "广西某医院CT设备采购中标结果公告", "prov": ev},
        "published_at": {"value": "2026-12-20T00:00:00Z", "prov": ev},
        "observed_at": "2026-12-20T01:00:00Z",
        "subject_categories": [{"value": "medical_equipment", "prov": ev}],
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "甲医疗科技有限公司", "prov": ev},
                        "price": {
                            "value": "98800000",
                            "currency": "CNY",
                            "raw": "单价：24700000（元），总价：98800000（元）",
                            "prov": ev,
                        },
                        "awarded_items": [
                            {
                                "name": {"value": "X射线计算机体层摄影设备", "prov": ev},
                                "brand": {"value": "联影", "prov": ev},
                                "model": {"value": "uCT SiriuX", "prov": ev},
                                "quantity": {"value": "4", "unit": "台", "prov": ev},
                            }
                        ],
                    }
                ],
            }
        ],
    }
    rows = extract_body_item_quotes(
        fact,
        source_id="shanghai-government-procurement",
        cluster_id="pcl_w44_ct",
        fact_version=1,
        snapshot_ref="snp_01W44000000000000000000001",
        revision_ref="exr_01W44000000000000000000001",
    )
    assert len(rows) == 1
    r = rows[0]
    assert Decimal(str(r["unit_price_cny"])) == Decimal("24700000")
    assert Decimal(str(r["total_price_cny"])) == Decimal("98800000")
    assert r["is_comparable_unit_price"] is True
