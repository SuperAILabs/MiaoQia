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
