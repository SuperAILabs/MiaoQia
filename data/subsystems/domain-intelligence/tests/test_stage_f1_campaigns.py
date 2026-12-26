"""Stage F1 regression tests covering Campaigns 1, 2, and 3 structural fixes."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from miaoqia.domain_intelligence.application.search_projection import _build_two_grain_search_entries
from miaoqia.domain_intelligence.domain.award_item_quotes import _resolve_brand_and_model, build_item_quote_row
from miaoqia.domain_intelligence.domain.award_lines import extract_award_lines
from miaoqia.domain_intelligence.domain.lifecycle import effective_member_type, is_award_amendment, stage_from_notice_type
from miaoqia.domain_intelligence.domain.notice_projection import (
    _derive_award_amount_cny,
    collect_canonical_brands_from_parts,
)
from miaoqia.domain_intelligence.domain.project_ledger_reducer import (
    ProjectLedgerReducer,
    apply_reduced_project_to_award_lines,
    build_cluster_org_uscc_map,
    canonical_db_lot_key,
    notice_fact_to_ledger_record,
)
from miaoqia.domain_intelligence.domain.project_lots import LotKeyCanonicalizer
from miaoqia.sdk import canon as _canon
from miaoqia.sdk.sku_hygiene import is_org_name_column_shift

_EV = "ev_01F10000000000000000000001"
_PROV = {"evidence_ref": _EV}


def _money(val: str, *, currency: str = "CNY") -> dict:
    return {"value": val, "currency": currency, "prov": _PROV}


def test_campaign1_cluster_uscc_bijection_and_no_winner_lot_key():
    """Same org with USCC on one notice and name-only on another must unify and never emit A:L1: keys."""
    uscc = "914403007084678371"
    n1 = {
        "fid": "ntc_01F1A000000000000000000001",
        "sid": "src-a",
        "nt": "award",
        "t": "某医疗设备采购项目中标公告",
        "pub": "2026-12-01T00:00:00Z",
        "lots": [{
            "k": "1",
            "aw": "1000000",
            "br": [{"b": {"n": "深圳迈瑞生物医疗电子股份有限公司", "u": uscc}, "p": "1000000", "iw": True, "st": "award"}],
        }],
        "ck": {"tier": 1},
    }
    n2 = {
        "fid": "ntc_01F1A000000000000000000002",
        "sid": "src-b",
        "nt": "award",
        "t": "某医疗设备采购项目中标结果公告",
        "pub": "2026-12-02T00:00:00Z",
        "lots": [{
            "k": "1",
            "aw": "1000000",
            "br": [{"b": {"n": "深圳迈瑞生物医疗电子股份有限公司", "u": None}, "p": "1000000", "iw": True, "st": "award"}],
        }],
        "ck": {"tier": 2},
    }
    umap = build_cluster_org_uscc_map([n1, n2])
    assert uscc in umap.values()
    red = ProjectLedgerReducer().reduce("pcl_f1_uscc", [n1, n2])
    assert len(red.active_winner_lines) == 1
    assert not any(k.startswith("A:L") for k in red.atomic_basis)
    assert red.award_amount_cny == Decimal("1000000.00")


def test_campaign1_ordinal_preservation_and_epc_whole_scope_merge():
    """canonical_db_lot_key must preserve ordinal N::tag, and epc标段 vs epc总承包 must merge."""
    assert canonical_db_lot_key("L1:D:产业商务配套de地块电梯安装") == "1::产业商务配套de地块电梯安装"
    assert canonical_db_lot_key("L2:D:产业商务配套de地块电梯安装") == "2::产业商务配套de地块电梯安装"
    assert canonical_db_lot_key("P:L1:1") == "p:L1:1"

    n_aw = {
        "fid": "ntc_01F1E000000000000000000001",
        "sid": "s1",
        "nt": "award",
        "t": "某产业园建设项目EPC标段中标结果公告",
        "pc": "E44010000012345",
        "pub": "2026-12-01T00:00:00Z",
        "lots": [{"k": "1", "aw": "50000000", "br": [{"b": {"n": "中建某局有限公司"}, "p": "50000000", "iw": True, "st": "award"}]}],
        "ck": {"tier": 1},
    }
    n_ct = {
        "fid": "ntc_01F1E000000000000000000002",
        "sid": "s1",
        "nt": "contract",
        "t": "某产业园建设项目EPC总承包合同公告",
        "pc": "E44010000012345",
        "pub": "2026-12-10T00:00:00Z",
        "ctr": {"code": "C-EPC-1", "amt": "50000000", "sup": {"n": "中建某局有限公司"}},
        "lots": [{"k": "1"}],
        "ck": {"tier": 1},
    }
    red = ProjectLedgerReducer().reduce("pcl_f1_epc", [n_aw, n_ct])
    assert red.award_amount_cny == Decimal("50000000.00")
    assert len(red.active_winner_lines) == 1
    assert red.active_winner_lines[0]["stage"] == "contract"


def test_campaign1_junk_lot_name_and_non_award_rejection_f05():
    """Junk consortium/placeholder lot names rejected; 未入围公示/未中标公示/否决投标公示 downgraded."""
    for bad in ("不接受联合体投标", "接受联合体", "无。", "暂无。", "—"):
        assert _canon.is_junk_lot_name(bad) is True
        assert LotKeyCanonicalizer.is_valid_lot_name(bad) is False

    for rej_t in ("某项目未入围公示", "某项目未中标公示", "某项目否决投标公示"):
        assert _canon.is_non_award_rejection_title(rej_t) is True
        assert stage_from_notice_type("award", title=rej_t) == "announced"
        assert effective_member_type({"notice_type": "award", "title": {"value": rej_t}}) == "other"
        fact = {
            "id": "ntc_01F1R000000000000000000001",
            "version": 1,
            "notice_type": "award",
            "title": {"value": rej_t, "prov": _PROV},
            "observed_at": "2026-12-01T00:00:00Z",
            "recorded_at": "2026-12-01T00:01:00Z",
            "award_amount": _money("500000"),
            "lots": [{"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "测试甲有限公司", "prov": _PROV}, "price": _money("500000")}]}],
        }
        assert _derive_award_amount_cny(fact) is None
        lines = extract_award_lines(fact, source_id="s1", cluster_id="pcl_rej")
        assert all(r["stage"] == "other" for r in lines)
    assert _canon.is_non_award_rejection_title("某项目中标结果及未中标原因公告") is False


def test_campaign1_f03_tiny_unit_rate_f06_unallocated_and_f08_installment():
    """F-03 unit-price guard, F-06 unallocated repair, and F-08 solo annual installment contract suppression."""
    fact_f03 = {
        "id": "ntc_01F1M000000000000000000001",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某单位耗材采购中标结果公告", "prov": _PROV},
        "award_amount": _money("1065000"),
        "lots": [{
            "lot_key": "1",
            "award_amount": _money("1065000"),
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "price_kind": "unit",
                "bidder": {"name_raw": "某供应商有限公司", "prov": _PROV},
                "price": _money("3.90"),
            }],
        }],
    }
    rec = notice_fact_to_ledger_record(fact_f03["id"], "s1", fact_f03)
    assert rec["lots"][0]["br"][0]["p"] is None
    red_f03 = ProjectLedgerReducer().reduce("pcl_f03", [rec])
    assert red_f03.award_amount_cny == Decimal("1065000.00")

    # F-06: active unallocated priced row must be promoted to lot_total
    raw_f06 = [{
        "line_id": "awl_f06_1",
        "fact_id": fact_f03["id"],
        "source_id": "s1",
        "notice_type": "award",
        "stage": "award",
        "lot_key_norm": "1",
        "is_content_dup": False,
        "winner_name": "某供应商有限公司",
        "winner_org_id": _canon.public_org_id_for("name:某供应商有限公司"),
        "consortium_size": 1,
        "is_lead": True,
        "allocation_method": "unallocated",
        "full_lot_award_cny": Decimal("1065000.00"),
        "pro_rata_amount_cny": Decimal("1065000.00"),
        "effective_amount_cny": Decimal("1065000.00"),
        "lot_amount_cny": Decimal("1065000.00"),
    }]
    out_f06 = apply_reduced_project_to_award_lines(red_f03, raw_f06)
    assert out_f06[0]["is_project_active"] is True
    assert out_f06[0]["allocation_method"] == "lot_total"

    # F-08: 3-year award (3,000,000) vs Year-1 solo contract (1,000,000) -> keep full 3M award active
    n_aw_3y = {
        "fid": "ntc_01F1Y000000000000000000001",
        "sid": "s1",
        "nt": "award",
        "t": "某医院三年物业服务采购中标公告",
        "pub": "2026-12-01T00:00:00Z",
        "lots": [{"k": "1", "aw": "3000000", "br": [{"b": {"n": "某物业有限公司"}, "p": "3000000", "iw": True, "st": "award"}]}],
        "ck": {"tier": 1},
    }
    n_ct_1y = {
        "fid": "ntc_01F1Y000000000000000000002",
        "sid": "s1",
        "nt": "contract",
        "t": "某医院物业服务第一年年度合同公告",
        "pub": "2026-12-10T00:00:00Z",
        "ctr": {"code": "Y1", "amt": "1000000", "td": 365, "ann": True, "sup": {"n": "某物业有限公司"}},
        "lots": [{"k": "1"}],
        "ck": {"tier": 1},
    }
    red_f08 = ProjectLedgerReducer().reduce("pcl_f08", [n_aw_3y, n_ct_1y])
    assert red_f08.award_amount_cny == Decimal("3000000.00")


def test_campaign1_consortium_non_lead_contract_closure_and_model_brand_inference():
    """Suppressing a non-lead consortium member via contract must close the entire award cell."""
    n_aw = {
        "fid": "ntc_01F1C000000000000000000001",
        "sid": "s1",
        "nt": "award",
        "t": "某工程总承包中标结果公告",
        "pub": "2026-12-01T00:00:00Z",
        "lots": [{
            "k": "1",
            "aw": "140840000",
            "br": [{
                "b": {"n": "施工牵头有限公司"},
                "cm": [{"n": "设计研究院有限公司"}],
                "p": "140840000",
                "iw": True,
                "st": "award",
            }],
        }],
        "ck": {"tier": 1},
    }
    n_ct = {
        "fid": "ntc_01F1C000000000000000000002",
        "sid": "s1",
        "nt": "contract",
        "t": "某工程总承包合同公告",
        "pub": "2026-12-10T00:00:00Z",
        "ctr": {"code": "C140", "amt": "140840000", "sup": {"n": "设计研究院有限公司"}},
        "lots": [{"k": "1"}],
        "ck": {"tier": 1},
    }
    red = ProjectLedgerReducer().reduce("pcl_f1_cons", [n_aw, n_ct])
    assert red.award_amount_cny == Decimal("140840000.00")
    assert all(wl["stage"] == "contract" for wl in red.active_winner_lines)

    # Model-to-brand inference (e.g. MAGNETOM Vida / uMR 790)
    brands_mri, _ = collect_canonical_brands_from_parts(raw_model_parts=["MAGNETOM Vida", "uMR 790"], is_medical=True)
    assert "西门子" in brands_mri and "联影" in brands_mri


def test_campaign2_active_effective_amount_and_award_amendment():
    """active_effective_amount_cny prefers root effective_amount_cny without partial supersession."""
    tg = _build_two_grain_search_entries(
        [{"is_project_active": True, "is_stage_active": True, "is_budget_active": False, "stage": "tender", "effective_amount_cny": Decimal("2000000000")}],
        [],
        root_effective_amount_cny=Decimal("646140000"),
    )
    assert tg["active_effective_amount_cny"] == 646140000.0
    assert is_award_amendment(title="某项目中标（成交）结果更正公告") is True


def test_campaign3_taxonomy_hospital_aliases_and_stage2_hygiene():
    """Single-canon taxonomy, hospital aliases, org split, bilingual slash brands, CRLF & winner_in_item_name."""
    assert _canon.map_subject_category("弱电安防") == "security_weak_current"
    assert "it_software" in _canon.reconcile_notice_categories(
        ["property_service"],
        "中国电信股份有限公司河北分公司2027年网络安全保障服务采购项目",
        procurement_category="services",
    )
    assert "property_service" not in _canon.reconcile_notice_categories(
        ["property_service"],
        "中国电信股份有限公司河北分公司2027年网络安全保障服务采购项目",
        procurement_category="services",
    )
    assert "medical_consumables" not in _canon.reconcile_notice_categories(
        ["medical_consumables"],
        "2027年寿制品供货项目",
        procurement_category="goods",
    )

    exp_zs, _ = _canon.expand_org_query("中山医院")
    assert "复旦大学附属中山医院" in exp_zs
    exp_zd1, _ = _canon.expand_org_query("浙江大学医学院附属第一医院")
    assert "浙大一院" in exp_zd1
    parts = _canon.split_consortium_orgs("中建三局集团有限公司-北京市建筑设计研究院股份有限公司对项目F0SG202600490")
    assert parts == ["中建三局集团有限公司", "北京市建筑设计研究院股份有限公司"]

    # Bilingual slash brands
    for pair, want in [
        ("惠普/HP", "惠普"),
        ("奔图/Pantum", "奔图"),
        ("得力/deli", "得力"),
        ("佳能/Canon", "佳能"),
        ("富士施乐/Fuji Xerox", "富士施乐"),
    ]:
        bc, _mn, is_multi = _resolve_brand_and_model(brand_raw=pair, model_raw="M100\r\nPro", item_name="打印机", is_medical=False)
        assert is_multi is False, pair
        assert bc == want, (pair, bc)

    # Strict corporate suffixes rejected even with product words
    assert is_org_name_column_shift("北京某信息系统有限公司") is True
    assert is_org_name_column_shift("上海某医疗设备有限公司") is True
    assert is_org_name_column_shift("江苏某建设工程有限公司（分公司）") is True
    assert is_org_name_column_shift("智能信息系统") is False

    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    # winner_in_item_name rejected; clean CRLF stripped in brand_raw / model_raw
    dropped = build_item_quote_row(
        fact_id="ntc_01F1Q000000000000000000001", fact_version=1, snapshot_ref="snp_x", revision_ref="exr_x",
        source_id="s1", notice_type="award", project_id=None, cluster_id="pcl_q", lot_key_norm="1",
        quote_source="body_item", row_ordinal=0,
        item_dict={"name": {"value": "华为技术有限公司", "prov": _PROV}},
        winner_name="华为技术有限公司", winner_org_id=None, winner_evidence_ref=_EV,
        buyer_name="某医院", buyer_org_id=None, region_code=None, province_code=None,
        categories=[], published_at=now, observed_at=now, is_medical=False,
    )
    assert dropped is None
    kept = build_item_quote_row(
        fact_id="ntc_01F1Q000000000000000000002", fact_version=1, snapshot_ref="snp_x", revision_ref="exr_x",
        source_id="s1", notice_type="award", project_id=None, cluster_id="pcl_q", lot_key_norm="1",
        quote_source="body_item", row_ordinal=0,
        item_dict={
            "name": {"value": "激光打印机", "prov": _PROV},
            "brand": {"value": "惠普/HP\r\n", "prov": _PROV},
            "model": {"value": "M405\r\nd", "prov": _PROV},
        },
        winner_name="某经销商有限公司", winner_org_id=None, winner_evidence_ref=_EV,
        buyer_name="某医院", buyer_org_id=None, region_code=None, province_code=None,
        categories=[], published_at=now, observed_at=now, is_medical=False,
    )
    assert kept is not None
    assert "\r" not in (kept["brand_raw"] or "") and "\n" not in (kept["brand_raw"] or "")
    assert "\r" not in (kept["model_raw"] or "") and "\n" not in (kept["model_raw"] or "")
    assert kept["brand_canonical"] == "惠普"
