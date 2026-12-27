"""Regression tests for zero-token lossless overlay recovery & anti-drop invariants."""
from __future__ import annotations

from miaoqia.sdk.canon import is_non_medical_equipment_notice
from miaoqia_pack_procurement.extractors.llm_verification_rules import _canonicalize_llm_lot_key
from miaoqia_pack_procurement.extractors.micro_arbiters import ProcurementEnrichmentCleaner


def _money(val: str) -> dict:
    return {"value": val, "currency": "CNY", "raw": f"{val}元"}


def test_canonicalize_llm_lot_key_extracts_bracketed_codes():
    assert _canonicalize_llm_lot_key("【5-1】电力调度数字证书系统（贵阳、六盘水、毕节）", "fallback") == "5-1"
    assert _canonicalize_llm_lot_key("[A-2] 网络安全设备采购", "fallback") == "A-2"
    assert _canonicalize_llm_lot_key("（01包）彩色超声诊断仪", "fallback") == "1"
    assert _canonicalize_llm_lot_key("(3) 服务器集群", "fallback") == "3"
    assert _canonicalize_llm_lot_key("5-1", "fallback") == "5-1"


def test_award_multilot_expansion_preserves_winners_items_and_rule_fields():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "award",
        "title": {"value": "便携彩超等设备中标结果公告"},
        "lots": [
            {
                "lot_key": "1",
                "name": {"value": "便携彩超配置1"},
                "bid_results": [
                    {
                        "id": "bdr_rule_1",
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {
                            "name_raw": "深圳迈瑞生物医疗电子股份有限公司",
                            "uscc": "914403007084678371",
                            "uscc_prov": {"method": "rule", "evidence_ref": "ev_r1"},
                        },
                        "price": _money("500000"),
                    }
                ],
            }
        ],
    }
    full_fact = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "name": {"value": "便携彩超配置1"},
                "bid_results": [
                    {
                        "id": "bdr_llm_1",
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "深圳迈瑞生物医疗电子股份有限公司"},
                        "awarded_items": [{"name": {"value": "便携彩超"}}],
                    }
                ],
            },
            {
                "lot_key": "2",
                "name": {"value": "监护仪配置2"},
                "bid_results": [
                    {
                        "id": "bdr_llm_2",
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "北京谊安医疗系统股份有限公司"},
                        "price": _money("200000"),
                        "awarded_items": [{"name": {"value": "多参数监护仪"}}],
                    }
                ],
            },
            {
                "lot_key": "3",
                "name": {"value": "呼吸机配置3"},
                "bid_results": [
                    {
                        "id": "bdr_llm_3",
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "通用电气医疗系统贸易发展（上海）有限公司"},
                        "price": _money("350000"),
                        "awarded_items": [{"name": {"value": "有创呼吸机"}}],
                    }
                ],
            },
        ],
    }
    applied, _blocked = cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert "lots.expanded" in applied
    assert len(composed["lots"]) == 3
    # Deterministic rule price & USCC MUST be preserved on lot 1
    l1_br = composed["lots"][0]["bid_results"][0]
    assert l1_br["bidder"]["uscc"] == "914403007084678371"
    assert l1_br["price"]["value"] == "500000"
    assert l1_br["awarded_items"][0]["name"]["value"] == "便携彩超"
    assert composed["lots"][2]["bid_results"][0]["awarded_items"][0]["name"]["value"] == "有创呼吸机"


def test_candidate_multilot_expansion_keeps_is_winner_false():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "candidate",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {"id": "bdr_c1", "stage": "candidate", "is_winner": False, "rank": 1, "bidder": {"name_raw": "甲科技有限公司"}}
                ],
            }
        ],
    }
    full_fact = {
        "notice_type": "candidate",
        "lots": [
            {
                "lot_key": "001",
                "bid_results": [
                    {"id": "bdr_lc1", "stage": "candidate", "is_winner": True, "rank": 1, "bidder": {"name_raw": "甲科技有限公司"}},
                    {"id": "bdr_lc2", "stage": "candidate", "is_winner": False, "rank": 2, "bidder": {"name_raw": "乙科技有限公司"}},
                ],
            },
            {
                "lot_key": "002",
                "bid_results": [
                    {"id": "bdr_lc3", "stage": "candidate", "is_winner": False, "rank": 1, "bidder": {"name_raw": "丙科技有限公司"}},
                    {"id": "bdr_lc4", "stage": "candidate", "is_winner": False, "rank": 2, "bidder": {"name_raw": "丁科技有限公司"}},
                ],
            },
        ],
    }
    applied, _ = cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert "lots.expanded" in applied
    assert len(composed["lots"]) == 2
    all_brs = [br for lt in composed["lots"] for br in lt["bid_results"]]
    assert len(all_brs) == 4
    assert all(br["stage"] == "candidate" and br["is_winner"] is False for br in all_brs)


def test_partial_multilot_renumber_dedup_prevents_duplicating_shifted_lot():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "tender",
        "lots": [
            {"lot_key": "1", "name": {"value": "标包1：配电自动化终端改造"}},
            {"lot_key": "2", "name": {"value": "标包2：智能开关柜检测装置"}},
            {"lot_key": "3", "name": {"value": "标包1：输电线路防外力破坏监控"}},
        ],
    }
    full_fact = {
        "notice_type": "tender",
        "lots": [
            {"lot_key": "1", "name": {"value": "标包1：配电自动化终端改造"}, "budget": _money("100000")},
            {"lot_key": "2", "name": {"value": "标包2：智能开关柜检测装置"}, "budget": _money("200000")},
            {"lot_key": "3", "name": {"value": "标包3：变电站机器人巡检系统"}, "budget": _money("300000")},
            {"lot_key": "4", "name": {"value": "标包4：电缆沟道气体监测设备"}, "budget": _money("400000")},
            {"lot_key": "5", "name": {"value": "标包1：输电线路防外力破坏监控"}, "budget": _money("500000")},
        ],
    }
    applied, _ = cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert "lots.appended" in applied
    assert len(composed["lots"]) == 5
    keys = [lt["lot_key"] for lt in composed["lots"]]
    assert len(keys) == len(set(keys))
    # Shifted DOM lot '3' (防外力破坏监控) MUST receive OVL lot '5' budget (500000), NOT OVL lot '3' (300000)!
    dom_lot3 = next(lt for lt in composed["lots"] if "防外力破坏" in lt["name"]["value"])
    assert dom_lot3["budget"]["value"] == "500000"
    assert sum(1 for lt in composed["lots"] if "防外力破坏" in lt["name"]["value"]) == 1
    assert any("变电站机器人巡检系统" in (lt.get("name") or {}).get("value", "") for lt in composed["lots"])


def test_bracket_lot_key_match_preserves_awarded_items():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "【5-1】电力调度数字证书系统（贵阳、六盘水、毕节）",
                "bid_results": [
                    {"id": "bdr_g1", "stage": "award", "is_winner": True, "bidder": {"name_raw": "贵州网安科技有限公司"}}
                ],
            }
        ],
    }
    full_fact = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "5-1",
                "name": {"value": "【5-1】电力调度数字证书系统（贵阳、六盘水、毕节）"},
                "bid_results": [
                    {
                        "id": "bdr_lg1",
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "贵州网安科技有限公司"},
                        "awarded_items": [
                            {"name": {"value": "数字证书网关"}},
                            {"name": {"value": "密码机"}},
                        ],
                    }
                ],
            }
        ],
    }
    applied, _ = cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert "lots.bid_results.awarded_items" in applied
    items = composed["lots"][0]["bid_results"][0]["awarded_items"]
    assert [it["name"]["value"] for it in items] == ["数字证书网关", "密码机"]


def test_negative_trap_award_non_winners_never_promoted():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {"id": "bdr_w1", "stage": "award", "is_winner": True, "bidder": {"name_raw": "正元智慧集团股份有限公司"}}
                ],
            }
        ],
    }
    full_fact = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {"id": "bdr_lw1", "stage": "award", "is_winner": True, "bidder": {"name_raw": "正元智慧集团股份有限公司"}},
                    {"id": "bdr_ln1", "stage": "award", "is_winner": False, "bidder": {"name_raw": "杭州甲电子有限公司"}},
                    {"id": "bdr_ln2", "stage": "award", "is_winner": False, "bidder": {"name_raw": "上海乙软件有限公司"}},
                    {"id": "bdr_ln3", "stage": "award", "is_winner": False, "bidder": {"name_raw": "南京丙网络有限公司"}},
                ],
            }
        ],
    }
    cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    brs = composed["lots"][0]["bid_results"]
    assert len(brs) == 1
    assert brs[0]["bidder"]["name_raw"] == "正元智慧集团股份有限公司"
    assert cleaner.last_drop_audit["intentional_award_non_winner_skipped"] == 3


def test_negative_trap_heritage_museum_blocked_from_medical_equipment():
    assert is_non_medical_equipment_notice("某省博物馆考古修复显微检测设备采购项目") is True
    assert is_non_medical_equipment_notice("文物保护遗址扫描仪购置公告") is True
    assert is_non_medical_equipment_notice("某省博物馆医用急救箱及AED医疗设备采购") is False
    assert is_non_medical_equipment_notice("某市人民医院核磁共振医疗设备采购") is False


def test_estimated_tokens_for_kind_and_contract_enrichment():
    cleaner = ProcurementEnrichmentCleaner()
    assert cleaner.estimated_tokens_for_kind("full_notice_enrichment") == 15_000
    assert cleaner.estimated_tokens_for_kind("taxonomy_and_policy") == 2_000

    composed = {
        "notice_type": "contract",
        "contract": {
            "id": "ctr_1",
            "supplier": {"name_raw": "甲信息科技有限公司"},
            "amount": _money("120000"),
        },
        "lots": [{"lot_key": "1"}],
    }
    full_fact = {
        "notice_type": "contract",
        "contract": {
            "id": "ctr_l1",
            "supplier": {
                "name_raw": "甲信息科技有限公司",
                "uscc": "91330100123456789X",
                "uscc_prov": {"method": "model", "evidence_ref": "ev_u1"},
            },
            "amount": _money("120000"),
            "amount_kind": "ceiling",
            "amount_kind_prov": {"method": "model", "evidence_ref": "ev_ak1"},
            "conditions": {"delivery_period": {"value": "合同签订后30日内"}},
        },
        "lots": [{"lot_key": "1"}],
    }
    applied, _ = cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert "contract.supplier.uscc" in applied
    assert "contract.amount_kind" in applied
    assert "contract.conditions" in applied
    assert composed["contract"]["supplier"]["uscc"] == "91330100123456789X"
    assert composed["contract"]["amount_kind"] == "ceiling"
    assert composed["contract"]["conditions"]["delivery_period"]["value"] == "合同签订后30日内"


def test_junk_rule_winner_replaced_by_valid_llm_winner():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "分包名称",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "result_kind": "contract_award",
                        "bidder": {"name_raw": "折扣率"},
                    }
                ],
            }
        ],
    }
    full_fact = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "result_kind": "contract_award",
                        "bidder": {"name_raw": "佳风工程设计有限公司"},
                        "awarded_items": [{"name": {"value": "初步设计服务"}}],
                    },
                    {
                        "stage": "award",
                        "is_winner": False,
                        "bidder": {"name_raw": "中兴胜工程设计有限公司"},
                    },
                ],
            }
        ],
    }
    applied, _ = cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert "lots.bid_results.junk_winner_replaced" in applied
    brs = composed["lots"][0]["bid_results"]
    assert len(brs) == 1
    assert brs[0]["bidder"]["name_raw"] == "佳风工程设计有限公司"
    assert brs[0]["awarded_items"][0]["name"]["value"] == "初步设计服务"


def test_same_bidder_multi_sku_union_does_not_collapse_distinct_items():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "金华市仁道贸易有限公司"},
                        "awarded_items": [{"name": {"value": "腹腔镜训练及考核系统（学生机）"}}],
                    }
                ],
            }
        ],
    }
    full_fact = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "金华市仁道贸易有限公司"},
                        "awarded_items": [{"name": {"value": "腹腔镜训练及考核系统（学生机）"}}],
                    },
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "金华市仁道贸易有限公司"},
                        "awarded_items": [{"name": {"value": "临床医学模拟病人系统（学生机）"}}],
                    },
                ],
            }
        ],
    }
    cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    names = [ai["name"]["value"] for ai in composed["lots"][0]["bid_results"][0]["awarded_items"]]
    assert "腹腔镜训练及考核系统（学生机）" in names
    assert "临床医学模拟病人系统（学生机）" in names


def test_unique_bidder_cross_lot_awarded_items_rescue():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "康复设备-2包",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "邢台中睿医药科技有限公司"},
                        "awarded_items": [{"name": {"value": "气道廓清排痰仪"}}],
                    }
                ],
            },
            {
                "lot_key": "康复设备-3包",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "河北畅渠医疗器械贸易有限公司"},
                    }
                ],
            },
        ],
    }
    full_fact = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "2",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "邢台中睿医药科技有限公司"},
                        "awarded_items": [{"name": {"value": "气道廓清排痰仪"}}],
                    },
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "河北畅渠医疗器械贸易有限公司"},
                        "awarded_items": [{"name": {"value": "肺功能仪"}}],
                    },
                ],
            },
            {"lot_key": "3", "bid_results": []},
        ],
    }
    applied, _ = cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert "lots.bid_results.awarded_items.cross_lot_rescue" in applied
    lot3_br = composed["lots"][1]["bid_results"][0]
    assert lot3_br["awarded_items"][0]["name"]["value"] == "肺功能仪"


def test_consortium_slash_split_matches_lead_awarded_items():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "深圳金鑫华机电有限公司//深圳三图建设集团有限公司"},
                    }
                ],
            }
        ],
    }
    full_fact = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "深圳金鑫华机电有限公司"},
                        "awarded_items": [{"name": {"value": "企业配套安防监控、水质监测设备"}}],
                    }
                ],
            }
        ],
    }
    applied, _ = cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert "lots.bid_results.awarded_items" in applied
    ai = composed["lots"][0]["bid_results"][0]["awarded_items"]
    assert ai[0]["name"]["value"] == "企业配套安防监控、水质监测设备"


def test_lot_name_matched_awarded_items_rescue_for_same_winner_multilot():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "3.0T磁共振成像系统（uMR890）全保服务",
                "name": {"value": "3.0T磁共振成像系统（uMR 890）全保服务"},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "喜事利智融（上海）医疗科技有限公司"},
                    }
                ],
            },
            {
                "lot_key": "多模态双导航医用血管造影X射线机（uAngio960）全保服务",
                "name": {"value": "多模态双导航医用血管造影X射线机（uAngio 960）全保服务"},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "喜事利智融（上海）医疗科技有限公司"},
                    }
                ],
            },
        ],
    }
    full_fact = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "喜事利智融（上海）医疗科技有限公司"},
                        "awarded_items": [{"name": {"value": "3.0T磁共振成像系统（uMR890）全保服务"}}],
                    }
                ],
            }
        ],
    }
    applied, _ = cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert "lots.bid_results.awarded_items.lot_name_rescue" in applied
    assert composed["lots"][0]["bid_results"][0]["awarded_items"][0]["name"]["value"] == "3.0T磁共振成像系统（uMR890）全保服务"
    assert not composed["lots"][1]["bid_results"][0].get("awarded_items")


def test_case_a_preserves_same_winner_multiplicity_and_skips_shell_lot():
    from miaoqia_pack_procurement.extractors.llm_merge_policy import reconcile_overlay_lots

    base_lots = [
        {
            "lot_key": "1",
            "bid_results": [
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "山东九州通医疗器械有限公司"},
                    "price": {"value": "547730", "currency": "CNY"},
                },
                {
                    "stage": "award",
                    "is_winner": True,
                    "price_kind": "total",
                    "bidder": {"name_raw": "山东九州通医疗器械有限公司"},
                    "price": {"value": "1308650", "currency": "CNY"},
                },
            ],
        }
    ]
    llm_lots = [
        {
            "lot_key": "A",
            "name": {"value": "大季家医院康复设备"},
            "bid_results": [
                {
                    "stage": "award",
                    "is_winner": True,
                    "bidder": {"name_raw": "山东九州通医疗器械有限公司"},
                    "price": {"value": "547730", "currency": "CNY"},
                    "awarded_items": [{"name": {"value": "康复设备"}}],
                },
                {
                    "stage": "award",
                    "is_winner": False,
                    "bidder": {"name_raw": "北京康和盛达科技有限公司"},
                },
            ],
        },
        {
            "lot_key": "B",
            "name": {"value": "福莱山社区卫生服务中心康复设备"},
            "bid_results": [
                {
                    "stage": "award",
                    "is_winner": False,
                    "bidder": {"name_raw": "烟台振赫健康科技有限公司"},
                }
            ],
        },
    ]
    expanded, matched_pairs, appended_lots, drops = reconcile_overlay_lots(
        base_lots, llm_lots, "award", "award"
    )
    assert expanded is None
    assert len(matched_pairs) == 1
    assert appended_lots == []
    assert drops.get("unmatched_lot_skipped", 0) >= 1
    assert len(base_lots[0]["bid_results"]) == 2
    assert {b["price"]["value"] for b in base_lots[0]["bid_results"]} == {"547730", "1308650"}


def test_case_b_merges_awarded_items_from_winner_covered_duplicate_lot():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "广西南宁启锐贸易有限公司"},
                        "price": {"value": "105800", "currency": "CNY"},
                    },
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "苏州澳德生物科技有限公司"},
                        "price": {"value": "446000", "currency": "CNY"},
                        "awarded_items": [
                            {
                                "name": {"value": "血液成分分离机"},
                                "unit_price": {"value": "446000", "currency": "CNY"},
                            }
                        ],
                    },
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "广东汉朔威仪器设备有限公司"},
                        "price": {"value": "2326000", "currency": "CNY"},
                        "awarded_items": [
                            {
                                "name": {"value": "全自动血型分析仪"},
                                "unit_price": {"value": "2326000", "currency": "CNY"},
                            }
                        ],
                    },
                ],
            }
        ],
    }
    full_fact = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "广西南宁启锐贸易有限公司"},
                        "price": {"value": "105800", "currency": "CNY"},
                        "awarded_items": [
                            {
                                "name": {"value": "医用低温冰箱"},
                                "unit_price": {"value": "28600", "currency": "CNY"},
                            }
                        ],
                    }
                ],
            },
            {
                "lot_key": "2",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "苏州澳德生物科技有限公司"},
                        "price": {"value": "446000", "currency": "CNY"},
                        "awarded_items": [
                            {
                                "name": {"value": "医用冰箱"},
                                "unit_price": {"value": "10000", "currency": "CNY"},
                            }
                        ],
                    }
                ],
            },
        ],
    }
    cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert len(composed["lots"]) == 1
    by_w = {
        br["bidder"]["name_raw"]: [ai["name"]["value"] for ai in (br.get("awarded_items") or [])]
        for br in composed["lots"][0]["bid_results"]
    }
    assert by_w["广西南宁启锐贸易有限公司"] == ["医用低温冰箱"]
    assert set(by_w["苏州澳德生物科技有限公司"]) == {"血液成分分离机", "医用冰箱"}


def test_candidate_named_multilot_skips_summary_duplicate_overlay_lot():
    cleaner = ProcurementEnrichmentCleaner()
    composed = {
        "notice_type": "candidate",
        "lots": [
            {
                "lot_key": "超级电容",
                "bid_results": [
                    {
                        "id": "bdr_c1",
                        "rank": 1,
                        "stage": "candidate",
                        "bidder": {"name_raw": "南京灿能电力自动化股份有限公司"},
                        "price": {"value": "765315.1", "currency": "CNY"},
                    }
                ],
            },
            {
                "lot_key": "隔离变压器",
                "bid_results": [
                    {
                        "id": "bdr_c2",
                        "rank": 1,
                        "stage": "candidate",
                        "bidder": {"name_raw": "江苏金智科技股份有限公司"},
                        "price": {"value": "331500", "currency": "CNY"},
                    }
                ],
            },
            {
                "lot_key": "低压直流智能配电柜",
                "bid_results": [
                    {
                        "id": "bdr_c3",
                        "rank": 1,
                        "stage": "candidate",
                        "bidder": {"name_raw": "广东阿海珐电气设备制造有限公司"},
                        "price": {"value": "178293", "currency": "CNY"},
                    }
                ],
            },
        ],
    }
    full_fact = {
        "notice_type": "candidate",
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "rank": 1,
                        "stage": "candidate",
                        "is_winner": False,
                        "bidder": {"name_raw": "南京灿能电力自动化股份有限公司"},
                        "consortium_members": [
                            {"name_raw": "江苏金智科技股份有限公司"},
                            {"name_raw": "广东阿海珐电气设备制造有限公司"},
                        ],
                    }
                ],
            }
        ],
    }
    cleaner.apply_overlay(composed, {"full_notice_fact": full_fact})
    assert [lt["lot_key"] for lt in composed["lots"]] == ["超级电容", "隔离变压器", "低压直流智能配电柜"]
