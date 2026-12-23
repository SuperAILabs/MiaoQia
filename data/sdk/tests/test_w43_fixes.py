"""Focused W4-3 unit tests for table-cell record_key, sentence-fragment org guard, and HP canon."""
from __future__ import annotations

from miaoqia.evidence.application.queries import _derive_table_record_key
from miaoqia.sdk import canon as _canon


def test_w43_derive_table_record_key():
    doc = {
        "blocks": [
            {
                "kind": "table",
                "rows": [
                    [{"text": "供应商名称", "header": True}, {"text": "中标金额（元）", "header": True}],
                    [{"text": "甲公司"}, {"text": "1000000"}],
                ],
            }
        ]
    }
    assert _derive_table_record_key(doc, {"block": 0, "row": 1, "col": 1}) == "中标金额（元）"
    assert _derive_table_record_key(doc, {"block": 0, "row": 1, "col": 0}) == "供应商名称"
    assert _derive_table_record_key(doc, {"block": 0}) is None


def test_w43_sentence_fragment_org_guard_and_hp_canon():
    assert _canon.is_junk_org("中国建筑第八工程局有限公司联合体投标") is True
    assert _canon.is_junk_org("某科技有限公司参加投标") is True
    assert _canon.is_junk_org("中国建筑第八工程局有限公司") is False
    assert _canon.is_junk_org("中国建筑第八工程局有限公司和北京市丰房建筑工程有限公司的招标") is True
    assert _canon.is_junk_org(
        "上海市临港新片区城市建设交通运输事务中心(上海市临港新片区住房保障事务中心、上海市临港新片区建设工程质量安全监督站)"
    ) is False
    assert _canon.is_junk_org(
        "上海市普陀区城市运行管理中心(上海市普陀区城市网格化综合管理中心、上海市普陀区政务服务中心、上海市普陀区大数据中心)"
    ) is False
    assert _canon.brand_owner_orgs("惠普") == ("中国惠普有限公司",)
    aliases = _canon.expand_org_aliases("惠普")
    assert "中国惠普有限公司" in aliases and "HP" in aliases
    assert _canon.map_subject_category("IT软件") == "it_software"


def test_w45b_org_trailing_glue_and_paragraph_record_key():
    from miaoqia.evidence.application.queries import (
        _derive_paragraph_record_key,
        _find_evidence_field_path,
    )

    cases = [
        ("中铁电气化局集团有限公司、中盛弘宇建设科技有限公司投标联", "中铁电气化局集团有限公司、中盛弘宇建设科技有限公司"),
        ("中国建筑第七工程局有限公司、河北北华建筑设计有限公司投标联合", "中国建筑第七工程局有限公司、河北北华建筑设计有限公司"),
        ("中国建筑第八工程局有限公司、天津市政工程设计研究总院有限公司投标", "中国建筑第八工程局有限公司、天津市政工程设计研究总院有限公司"),
        ("四川洲桥水电工程有限公司和安徽中祥建设工程有限公司组成", "四川洲桥水电工程有限公司和安徽中祥建设工程有限公司"),
        ("杭州和利时自动化有限公司的项目负责人", "杭州和利时自动化有限公司"),
        ("中铁雄安建设有限公司负责本招标采购项目的实施工作", "中铁雄安建设有限公司"),
        ("中盐青海昆仑碱业有限公司-招标办公室", "中盐青海昆仑碱业有限公司"),
        ("宝安区中心医院招标办公室", "宝安区中心医院招标办公室"),
        ("杭州白马湖生态创意城投资开发有限公司,业绩证明材料中标通知书、合同", "杭州白马湖生态创意城投资开发有限公司"),
    ]
    for raw, want in cases:
        assert _canon.clean_org_name(raw) == want
    assert _canon.is_junk_org("招标办公室") is True

    doc = {
        "blocks": [
            {"kind": "heading", "text": "某医院彩超采购中标结果公告"},
            {"kind": "paragraph", "text": "1、预算金额：1800000元；采购人名称：某市人民医院"},
        ]
    }
    assert _derive_paragraph_record_key(doc, {"block": 0, "char_start": 0, "char_end": 12}) == "title"
    assert _derive_paragraph_record_key(doc, {"block": 1, "char_start": 7, "char_end": 15}) == "预算金额"
    assert _derive_paragraph_record_key(doc, {"block": 1, "char_start": 22, "char_end": 28}) == "采购人名称"
    fact = {
        "budget": {"value": "1800000", "prov": {"evidence_ref": "ev_01W45B00000000000000000001"}},
        "lots": [
            {
                "bid_results": [
                    {"bidder": {"name_raw": "甲公司", "prov": {"evidence_ref": "ev_01W45B00000000000000000002"}}}
                ]
            }
        ],
    }
    assert _find_evidence_field_path(fact, "ev_01W45B00000000000000000001") == "budget"
    assert _find_evidence_field_path(fact, "ev_01W45B00000000000000000002") == "lots[0].bid_results[0].bidder"
