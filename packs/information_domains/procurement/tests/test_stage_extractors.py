"""Tests for Amendment, Termination, Contract, and Intent procurement extractors.

Verifies:
- Schema validity (notice.schema.json via jsonschema + generated Pydantic Notice model)
- Provenance integrity & semantic validation (validate_extraction + validation.validate, zero orphan ev_ refs)
- Strict 6-way mutual exclusivity of applies() across Tender, Result, Amendment, Termination, Contract, Intent
- Missing/invalid required fields (Contract missing supplier or amount or percentage rate -> facts=[], ctx.evidence={})
- Real frozen corpus samples (official-amendment-20261014, official-contract-20261014, official-failure-20261014)
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from miaoqia.contracts import models
from miaoqia.sdk import Document, ExtractionContext, html_to_document
from miaoqia.sdk.validation import validate_extraction
from miaoqia_pack_procurement.extractors.amendment_notice import AmendmentNoticeExtractor
from miaoqia_pack_procurement.extractors.contract_notice import ContractNoticeExtractor
from miaoqia_pack_procurement.extractors.intent_notice import IntentNoticeExtractor
from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
from miaoqia_pack_procurement.extractors.termination_notice import TerminationNoticeExtractor
from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor
from miaoqia_pack_procurement.validation import validate

PACK_ROOT = Path(__file__).resolve().parents[1]
REPO = PACK_ROOT.parents[2]
SCHEMA = REPO / "contracts/schemas/domains/procurement/notice.schema.json"
CORPUS = PACK_ROOT / "corpus"

ALL_EXTRACTORS = (
    TenderNoticeExtractor(),
    ResultNoticeExtractor(),
    AmendmentNoticeExtractor(),
    TerminationNoticeExtractor(),
    ContractNoticeExtractor(),
    IntentNoticeExtractor(),
)


def _doc(html: str) -> Document:
    return Document(html_to_document(html, snapshot_ref="snp_01J00000000000000000000001"))


def _run_and_validate(extractor, doc: Document):
    assert extractor.applies(doc, {})
    ctx = ExtractionContext(doc, f"{extractor.id}@{extractor.version}")
    res = extractor.extract(doc, ctx)
    # Full schema + evidence + domain semantic validation when facts are emitted
    if res.facts:
        errors = validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate)
        assert errors == [], f"validate_extraction failed: {errors}"
        now = datetime(2026, 11, 24, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        for idx, fact in enumerate(res.facts):
            full = {
                "id": f"ntc_01J0000000000000000000000{idx}",
                "version": 1,
                "schema_version": "1.2.0",
                "info_domain": "INF-PROC",
                "snapshot_ref": doc.snapshot_ref,
                "revision_ref": "exr_01J00000000000000000000001",
                "rights_tags": ["public:test"],
                "classification": "public",
                "observed_at": now,
                "recorded_at": now,
                **fact,
            }
            models.Notice.model_validate(full)
    return res, ctx


@pytest.mark.parametrize(
    "html, expected_id",
    [
        ("<h1>合肥市道路改造工程公开招标公告</h1><p>采购人：合肥市交通局</p>", "proc.tender-notice"),
        ("<h1>合肥市道路改造工程询比公告</h1><p>采购人：合肥市交通局</p>", "proc.tender-notice"),
        ("<h1>合肥市道路改造工程中标结果公告</h1><p>中标人：甲公司</p>", "proc.result-notice"),
        ("<h1>合肥市道路改造工程中标候选人公示</h1><p>第一名：甲公司</p>", "proc.result-notice"),
        ("<h1>合肥市道路改造工程中标更正公告</h1><p>更正内容：调整开标时间</p>", "proc.amendment-notice"),
        ("<h1>合肥市道路改造工程合同更正公告</h1><p>更正内容：调整金额</p>", "proc.amendment-notice"),
        ("<h1>合肥市道路改造工程澄清答疑公告</h1><p>澄清内容：答复潜在投标人疑问</p>", "proc.amendment-notice"),
        ("<h1>合肥市道路改造工程补遗通知</h1><p>补充内容：详见正文</p>", "proc.amendment-notice"),
        ("<h1>合肥市道路改造工程终止公告</h1><p>终止原因：采购计划调整</p>", "proc.termination-notice"),
        ("<h1>合肥市道路改造工程废标公告</h1><p>废标原因：有效投标人不足三家</p>", "proc.termination-notice"),
        ("<h1>合肥市道路改造工程流标公示</h1><p>流标原因：递交文件不足三家</p>", "proc.termination-notice"),
        ("<h1>合肥市道路改造工程合同终止公告</h1><p>终止原因：协议解除</p>", "proc.termination-notice"),
        ("<h1>合肥市道路改造工程合同公告</h1><p>供应商：甲公司</p><p>合同金额：100万元</p>", "proc.contract-notice"),
        ("<h1>合肥市医院设备政府采购合同公示</h1><p>乙方：甲公司</p><p>合同金额：100万元</p>", "proc.contract-notice"),
        ("<h1>合肥市教育局2026年11月政府采购意向公开</h1><p>采购人：合肥市教育局</p>", "proc.intent-notice"),
        ("<h1>合肥市地铁2026年度招标计划公告</h1><p>招标人：合肥轨道集团</p>", "proc.intent-notice"),
        ("<h1>合肥市道路改造工程履约验收公告</h1><p>验收结论：合格</p>", None),
        # Paragraph-only (no heading block) mutual exclusivity checks
        ("<p>合肥市道路改造工程更正公告</p><p>更正内容：延期开标</p>", "proc.amendment-notice"),
        ("<p>某工程中标后变更（补充）公告</p><p>变更内容：延期</p>", "proc.amendment-notice"),
        ("<p>某工程中标后终止（废标）公告</p><p>终止原因：不足三家</p>", "proc.termination-notice"),
        ("<p>某工程中标后取消（终止）公告</p><p>取消原因：计划调整</p>", "proc.termination-notice"),
        ("<p>合肥市道路改造工程废标公告</p><p>废标原因：不足三家</p>", "proc.termination-notice"),
        ("<p>合肥市道路改造工程合同公告</p><p>乙方：甲公司</p><p>合同金额：100万元</p>", "proc.contract-notice"),
        ("<p>合肥市教育局2026年采购意向公开</p><p>采购人：合肥市教育局</p>", "proc.intent-notice"),
        # Amendment-titled notices with strong body termination declarations must route solely to termination
        ("<h1>某工程公开招标变更公告</h1><p>更正事项：本项目终止采购。</p>", "proc.termination-notice"),
        ("<h1>某设备采购更正公告</h1><p>有效投标人不足三家，本项目流标。</p>", "proc.termination-notice"),
    ],
)
def test_six_extractors_are_strictly_mutually_exclusive(html, expected_id):
    doc = _doc(html)
    matched = [ex.id for ex in ALL_EXTRACTORS if ex.applies(doc, {})]
    if expected_id is None:
        assert matched == []
    else:
        assert matched == [expected_id], f"Expected [{expected_id}], got {matched} for {html}"


def test_amendment_extractor_on_official_corpus_and_clarification():
    raw = (CORPUS / "official-amendment-20261014/raw.html").read_text(encoding="utf-8")
    doc = _doc(raw)
    res, _ = _run_and_validate(AmendmentNoticeExtractor(), doc)
    assert len(res.facts) == 1
    fact = res.facts[0]
    assert fact["notice_type"] == "amendment"
    assert fact["title"]["value"] == "产品质量国家监督抽查（二次）中标更正公告"
    assert fact["project_code"]["value"] == "TF20260063"
    assert fact["buyer"]["name_raw"] == "国家市场监督管理总局本级"
    assert fact["agency"]["name_raw"] == "中国国际工程咨询有限公司"
    assert fact["amendment"]["amends_notice_ids"] == []
    assert fact["amendment"]["original_reference"]["value"] == "https://www.ccgp.gov.cn/cggg/zygg/zbgg/202606/t20260617_26763266.htm"
    assert "更正" in fact["amendment"]["summary"]["value"]
    assert fact["published_at"]["value"] == "2026-06-21T16:00:00Z"

    # Clarification notice without URL falls back to labeled original project name / title
    clar_doc = _doc(
        "<h1>芜湖市图书馆采购项目澄清答疑公告</h1>"
        "<p>原公告的采购项目名称：芜湖市图书馆采购项目招标公告</p>"
        "<p>项目地点：芜湖市</p>"
        "<p>澄清内容：本项目投标截止时间顺延至2026年12月01日。</p>"
        "<p>采购人：芜湖市图书馆</p>"
    )
    res2, _ = _run_and_validate(AmendmentNoticeExtractor(), clar_doc)
    fact2 = res2.facts[0]
    assert fact2["notice_type"] == "clarification"
    assert fact2["amendment"]["original_reference"]["value"] == "芜湖市图书馆采购项目招标公告"
    assert fact2["location"]["code"] == "340200"


def test_termination_extractor_on_official_corpus_and_variants():
    raw = (CORPUS / "official-failure-20261014/raw.html").read_text(encoding="utf-8")
    doc = _doc(raw)
    res, _ = _run_and_validate(TerminationNoticeExtractor(), doc)
    assert len(res.facts) == 1
    fact = res.facts[0]
    assert fact["notice_type"] == "failure"
    assert fact["project_code"]["value"] == "EP-SZCG2026068C-重2"
    assert fact["buyer"]["name_raw"] == "宿州市农业农村局"
    assert fact["lots"] == [{"lot_key": "3"}]
    assert fact["ending"]["ending_type"] == "failed_bid"
    assert fact["ending"]["lot_keys"] == ["3"]
    assert "不足法定数量" in fact["ending"]["reason"]["value"]

    # Pure termination (non-failure)
    term_doc = _doc(
        "<h1>南京市智慧园区建设项目终止公告</h1>"
        "<p>项目编号：NJ-2026-088</p>"
        "<p>项目地点：南京市</p>"
        "<p>采购人：南京市科技局</p>"
        "<p>终止原因：因采购需求重大调整，经研究决定终止本项目采购活动。</p>"
        "<p>发布日期：2026-11-20</p>"
    )
    res_t, _ = _run_and_validate(TerminationNoticeExtractor(), term_doc)
    ft = res_t.facts[0]
    assert ft["notice_type"] == "termination"
    assert ft["ending"]["ending_type"] == "terminated"
    assert "lot_keys" not in ft["ending"]
    assert ft["location"]["code"] == "320100"

    # Explicit voided (废标)
    void_doc = _doc("<h1>杭州市某设备采购废标公告</h1><p>废标原因：所有投标人均未通过资格审查。</p>")
    res_v, _ = _run_and_validate(TerminationNoticeExtractor(), void_doc)
    assert res_v.facts[0]["notice_type"] == "failure"
    assert res_v.facts[0]["ending"]["ending_type"] == "voided"


def test_contract_extractor_on_official_corpus_and_kv_table():
    raw = (CORPUS / "official-contract-20261014/raw.html").read_text(encoding="utf-8")
    doc = _doc(raw)
    res, _ = _run_and_validate(ContractNoticeExtractor(), doc)
    assert len(res.facts) == 1
    fact = res.facts[0]
    assert fact["notice_type"] == "contract"
    assert fact["project_code"]["value"] == "YZLNN2026-Q7-001-ZYQT"
    assert fact["buyer"]["name_raw"] == "广西某单位"
    c = fact["contract"]
    assert c["id"].startswith("ctr_")
    assert c["code"]["value"] == "JW-2026-GX16-B001"
    assert c["name"]["value"] == "营区零星维修工程合同"
    assert c["supplier"]["name_raw"] == "广西丰尚建设集团有限公司"
    assert c["amount"]["value"] == "350000" and c["amount"]["currency"] == "CNY"
    assert c["amount_kind"] == "ceiling" and "amount_kind_prov" in c
    assert c["signed_at"]["value"] == "2026-04-15T16:00:00Z"
    assert fact["published_at"]["value"] == "2026-04-20T16:00:00Z"

    # KV table with unit in header (万元)
    tbl_doc = _doc(
        "<h1>苏州市政绿化养护政府采购合同公告</h1>"
        "<p>项目地点：苏州市</p>"
        "<table>"
        "<tr><td>采购人</td><td>苏州市园林局</td><td>供应商（乙方）</td><td>苏州绿城养护有限公司</td></tr>"
        "<tr><td>合同金额（万元）</td><td>128.5</td><td>签订日期</td><td>2026-11-18</td></tr>"
        "</table>"
    )
    res2, _ = _run_and_validate(ContractNoticeExtractor(), tbl_doc)
    f2 = res2.facts[0]
    assert f2["contract"]["supplier"]["name_raw"] == "苏州绿城养护有限公司"
    assert f2["contract"]["amount"]["value"] == "1285000"
    assert "amount_kind" not in f2["contract"]
    assert f2["location"]["code"] == "320500"


@pytest.mark.parametrize(
    "html",
    [
        # Missing supplier
        "<h1>某单位设备合同公告</h1><p>合同金额：50万元</p>",
        # Missing amount
        "<h1>某单位设备合同公告</h1><p>供应商（乙方）：甲公司</p>",
        # Percentage rate is not money — must NOT fabricate amount
        "<h1>某单位设备合同公告</h1><p>供应商（乙方）：甲公司</p><p>合同金额：88.5%</p>",
        # Attachment placeholder supplier
        "<h1>某单位设备合同公告</h1><p>供应商（乙方）：详见PDF附件</p><p>合同金额：50万元</p>",
    ],
)
def test_contract_extractor_missing_required_fields_emits_zero_facts_and_zero_orphan_evidence(html):
    doc = _doc(html)
    ex = ContractNoticeExtractor()
    assert ex.applies(doc, {})
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert res.facts == []
    assert ctx.evidence == {}, f"Orphan evidence leaked: {ctx.evidence}"
    assert any(w["code"] == "MISSING_KEY_FIELD" for w in res.warnings)


def test_intent_extractor_single_and_multi_row_tables():
    # Single-row intent table: extracts item AND single-row budget cleanly
    single_doc = _doc(
        "<h1>合肥市大数据局2026年11月政府采购意向公开</h1>"
        "<p>采购人：合肥市大数据局</p>"
        "<p>项目地点：合肥市</p>"
        "<p>发布时间：2026-11-20</p>"
        "<table>"
        "<tr><th>序号</th><th>采购项目名称</th><th>预算金额（万元）</th><th>预计采购时间</th></tr>"
        "<tr><td>1</td><td>政务云安全运维服务</td><td>240</td><td>2026年12月</td></tr>"
        "</table>"
    )
    res1, _ = _run_and_validate(IntentNoticeExtractor(), single_doc)
    f1 = res1.facts[0]
    assert f1["notice_type"] == "intent"
    assert f1["buyer"]["name_raw"] == "合肥市大数据局"
    assert f1["budget"]["value"] == "2400000"
    assert [i["name"]["value"] for i in f1["lots"][0]["items"]] == ["政务云安全运维服务"]
    assert f1["location"]["code"] == "340100"

    # Multi-row intent table: extracts all item names, does NOT fabricate summed top-level budget
    multi_doc = _doc(
        "<h1>武汉市卫健委2026年12月采购意向公告</h1>"
        "<p>采购单位：武汉市卫生健康委员会</p>"
        "<p>项目地点：武汉市</p>"
        "<table>"
        "<tr><th>采购项目名称</th><th>预算金额（万元）</th></tr>"
        "<tr><td>医疗影像设备采购</td><td>500</td></tr>"
        "<tr><td>医院信息系统升级</td><td>300</td></tr>"
        "</table>"
    )
    res2, _ = _run_and_validate(IntentNoticeExtractor(), multi_doc)
    f2 = res2.facts[0]
    assert f2["notice_type"] == "intent"
    assert "budget" not in f2
    assert [i["name"]["value"] for i in f2["lots"][0]["items"]] == ["医疗影像设备采购", "医院信息系统升级"]
    assert f2["location"]["code"] == "420100"


def test_punctuation_only_section_paragraphs_skipped_cleanly():
    amd_doc = _doc("<h1>某工程更正公告</h1><p>一、更正内容</p><p>。</p><p>实际更正内容：顺延开标</p>")
    res_a, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_doc)
    assert res_a.facts[0]["amendment"]["summary"]["value"] == "实际更正内容：顺延开标"

    term_doc = _doc("<h1>某工程终止公告</h1><p>一、终止原因</p><p>；</p><p>实际终止原因：需求调整</p>")
    res_t, _ = _run_and_validate(TerminationNoticeExtractor(), term_doc)
    assert res_t.facts[0]["ending"]["reason"]["value"] == "实际终止原因：需求调整"


def test_contract_label_side_ceiling_amount_kind():
    doc = _doc(
        "<h1>某工程框架合同公告</h1>"
        "<table>"
        "<tr><td>采购人</td><td>合肥市某局</td><td>供应商（乙方）</td><td>安徽建设有限公司</td></tr>"
        "<tr><td>最高合同金额（万元）</td><td>35</td></tr>"
        "</table>"
    )
    res, _ = _run_and_validate(ContractNoticeExtractor(), doc)
    c = res.facts[0]["contract"]
    assert c["amount"]["value"] == "350000"
    assert c["amount_kind"] == "ceiling"
    assert "amount_kind_prov" in c


def test_intent_extractor_suspect_money_unit_circuit_breaker_and_junk_org_filter():
    # Header says "万元", cell says bare "730000" (probable 元/万元 confusion -> 73亿元) => omitted + warning + zero orphan ev_
    suspect_doc = _doc(
        "<h1>某医院2026年11月政府采购意向公开</h1>"
        "<p>采购人：某医院</p>"
        "<table>"
        "<tr><th>序号</th><th>采购项目名称</th><th>预算金额（万元）</th></tr>"
        "<tr><td>1</td><td>检验科设备购置</td><td>730000</td></tr>"
        "</table>"
    )
    res_s, ctx_s = _run_and_validate(IntentNoticeExtractor(), suspect_doc)
    f_s = res_s.facts[0]
    assert "budget" not in f_s
    assert any(w.get("code") == "SUSPECT_MONEY_UNIT" for w in (f_s.get("quality") or {}).get("warnings", []))
    assert any(w.get("code") == "SUSPECT_MONEY_UNIT" for w in res_s.warnings)
    # _run_and_validate already checks validate_extraction; also explicitly assert zero orphan ev_ refs in ctx_s.evidence.
    import json
    dumped = json.dumps(f_s)
    for ev_id in ctx_s.evidence:
        assert ev_id in dumped, f"orphan ev_ ref leaked into evidence: {ev_id}"

    # Explicit unit in cell ("6亿元", "50000万元") still writes budget cleanly; shorthand "6亿" returns None cleanly without multiplying header unit.
    for raw_cell, want_val in (("6亿元", "600000000"), ("50000万元", "500000000")):
        explicit_doc = _doc(
            "<h1>某地铁2026年11月政府采购意向公开</h1>"
            "<p>采购人：某地铁集团</p>"
            "<table>"
            "<tr><th>采购项目名称</th><th>预算金额（万元）</th></tr>"
            f"<tr><td>车辆及信号系统采购</td><td>{raw_cell}</td></tr>"
            "</table>"
        )
        res_e, _ = _run_and_validate(IntentNoticeExtractor(), explicit_doc)
        assert res_e.facts[0]["budget"]["value"] == want_val

    shorthand_doc = _doc(
        "<h1>某地铁2026年11月政府采购意向公开</h1>"
        "<p>采购人：某地铁集团</p>"
        "<table>"
        "<tr><th>采购项目名称</th><th>预算金额（万元）</th></tr>"
        "<tr><td>车辆及信号系统采购</td><td>6亿</td></tr>"
        "</table>"
    )
    res_sh, ctx_sh = _run_and_validate(IntentNoticeExtractor(), shorthand_doc)
    assert "budget" not in res_sh.facts[0]
    assert not ctx_sh.evidence or all(ev in json.dumps(res_sh.facts[0]) for ev in ctx_sh.evidence)

    # Junk org headers and clause-glued strings must be filtered from buyer extraction.
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
    junk_doc = _doc(
        "<h1>某设备采购中标结果公告</h1>"
        "<p>采购人：名称</p>"
        "<p>中标供应商：合肥医疗器械有限公司</p>"
        "<p>中标金额：120万元</p>"
    )
    res_r = ResultNoticeExtractor().extract(junk_doc, ExtractionContext(junk_doc, "proc.result-notice@0.2.1"))
    assert "buyer" not in res_r.facts[0]


def test_t0_rule_subject_categories_and_negative_guards():
    # 1. TenderNoticeExtractor, ResultNoticeExtractor, and IntentNoticeExtractor emit T+0 subject_categories.
    med_tender = _doc(
        "<h1>合肥市某医院彩超及核磁共振医疗设备采购招标公告</h1>"
        "<p>招标人：合肥市某医院</p><p>发布时间：2026年12月01日</p>"
    )
    t_res, t_ctx = _run_and_validate(TenderNoticeExtractor(), med_tender)
    t_cats = t_res.facts[0].get("subject_categories") or []
    assert [c["category"]["code"] for c in t_cats] == ["medical_equipment"]
    assert t_cats[0]["prov"]["method"] == "rule"
    assert t_cats[0]["source_field"] == "/title/value"
    assert set(t_ctx.evidence) >= {c["prov"]["evidence_ref"] for c in t_cats}

    sw_result = _doc(
        "<h1>某政务大数据云平台软件开发中标结果公告</h1>"
        "<p>采购人：某市大数据局</p><p>中标供应商：某软件有限公司</p><p>中标金额：210万元</p>"
    )
    r_res, _ = _run_and_validate(ResultNoticeExtractor(), sw_result)
    assert [c["category"]["code"] for c in r_res.facts[0]["subject_categories"]] == ["it_software"]

    sec_intent = _doc(
        "<h1>某园区视频监控弱电工程政府采购意向公开</h1>"
        "<p>采购人：某园区管委会</p><p>预算金额：120万元</p>"
    )
    i_res, _ = _run_and_validate(IntentNoticeExtractor(), sec_intent)
    assert [c["category"]["code"] for c in i_res.facts[0]["subject_categories"]] == ["security_weak_current"]

    # 2. Word-boundary & domain negative guards block false medical/security/IT classifications at T+0.
    for title in (
        "中国电信某分公司ICT服务项目招标公告",
        "某单位职工健康体检采购招标公告",
        "某医院西药及疫苗采购招标公告",
        "某医院住院部病房楼维修改造工程招标公告",
    ):
        d = _doc(f"<h1>{title}</h1><p>招标人：某单位</p>")
        res, _ = _run_and_validate(TenderNoticeExtractor(), d)
        codes = [c["category"]["code"] for c in res.facts[0].get("subject_categories") or []]
        assert "medical_equipment" not in codes, f"unexpected medical_equipment on {title}: {codes}"

    for guard_title in (
        "某中心消防设施年度检测项目招标公告",
        "某学校保安服务外包项目招标公告",
        "某税务系统保安服务采购项目招标公告",
        "某医院监控室值班保安服务招标公告",
        "某园区消防器材及灭火器采购招标公告",
    ):
        d = _doc(f"<h1>{guard_title}</h1><p>招标人：某单位</p>")
        res, _ = _run_and_validate(TenderNoticeExtractor(), d)
        codes = [c["category"]["code"] for c in res.facts[0].get("subject_categories") or []]
        assert "security_weak_current" not in codes and "it_software" not in codes, f"unexpected code on {guard_title}: {codes}"

    # Hospital IT/HIS/机房/智慧医院 and DR容灾 / CT电流互感器 / 水质分析仪 must NOT pollute medical_equipment at T+0.
    for non_med_title in (
        "某医院HIS信息系统及智慧医院机房等保运维项目招标公告",
        "某政务云DR容灾演练与备份服务项目招标公告",
        "某变电站110kV电流互感器CT柜采购项目招标公告",
        "某环保局水质分析仪采购招标公告",
    ):
        d = _doc(f"<h1>{non_med_title}</h1><p>招标人：某单位</p>")
        res, _ = _run_and_validate(TenderNoticeExtractor(), d)
        codes = [c["category"]["code"] for c in res.facts[0].get("subject_categories") or []]
        assert "medical_equipment" not in codes, f"unexpected medical_equipment on {non_med_title}: {codes}"

    # Unit-rate result amounts (6元/KWh, 25元/平方米) & spaced bidder header ("名 称") must be caught deterministically.
    unit_award = _doc(
        "<h1>某光伏发电及设计服务中标结果公告</h1>"
        "<p>采购人：合肥市某局</p>"
        "<table>"
        "<tr><th>中标供应商名称</th><th>中标金额</th></tr>"
        "<tr><td>名 称</td><td>--</td></tr>"
        "<tr><td>安徽设计院有限公司</td><td>设计费6元/KWh</td></tr>"
        "</table>"
    )
    res_ua, _ = _run_and_validate(ResultNoticeExtractor(), unit_award)
    brs_ua = res_ua.facts[0]["lots"][0]["bid_results"]
    assert len(brs_ua) == 1
    assert brs_ua[0]["bidder"]["name_raw"] == "安徽设计院有限公司"
    assert brs_ua[0]["price_kind"] == "unit"


def test_wave5b_range_end_amendment_deadlines_org_tail_and_category():
    from miaoqia_pack_procurement.extractors._common import (
        clean_org_span,
        is_unit_rate_price,
        normalize_procurement_category,
    )

    # 1. doc_obtain_end picks end of range + supervision >= 500M total investment budget rejected
    td = _doc(
        "<h1>S36公路工程环境保护技术服务工作招标公告</h1>"
        "<p>招标人：某交通集团 二、招标项目名称：S36环境保护技术服务</p>"
        "<p>采购单位：隆回县自来水公司、隆回县花门街道桃洪西路48号、周章卫、13707398908</p>"
        "<p>预算金额：11962000000元</p>"
        "<p>招标文件获取时间：2026年12月4日至2026年12月11日 17:00</p>"
        "<p>投标截止时间：2026年12月29日 09:30</p>"
    )
    tres, _ = _run_and_validate(TenderNoticeExtractor(), td)
    tf = tres.facts[0]
    assert "budget" not in tf
    assert tf["buyer"]["name_raw"] == "某交通集团"
    ddls = {d["type"]: d["at"]["value"] for d in tf["lots"][0]["deadlines"]}
    assert ddls["doc_obtain_end"] == "2026-12-11T09:00:00Z"
    assert ddls["bid_submission"] == "2026-12-29T01:30:00Z"

    # Second buyer format test (address + phone tail stripped cleanly with verbatim Span)
    td2 = _doc(
        "<h1>某供水改造工程施工招标公告</h1>"
        "<p>招标人：隆回县自来水公司、隆回县花门街道桃洪西路48号、周章卫、13707398908</p>"
    )
    tres2, _ = _run_and_validate(TenderNoticeExtractor(), td2)
    assert tres2.facts[0]["buyer"]["name_raw"] == "隆回县自来水公司"

    # 2. Amendment deadline extraction picks revised later timestamp
    ad = _doc(
        "<h1>某市政工程更正公告</h1>"
        "<p>招标人：合肥市水务局</p>"
        "<p>更正事项：原投标截止时间2026年12月10日 09:30变更为2026年12月18日 14:30。</p>"
        "<p>投标截止时间：由2026年12月10日 09:30变更为2026年12月18日 14:30</p>"
    )
    ares, _ = _run_and_validate(AmendmentNoticeExtractor(), ad)
    am_ddls = {d["type"]: d["at"]["value"] for d in ares.facts[0]["lots"][0]["deadlines"]}
    assert am_ddls["bid_submission"] == "2026-12-18T06:30:00Z"

    # 3. Unit rate prefix + junk header + procurement category normalization
    assert is_unit_rate_price("单价：192.00元") is True
    assert normalize_procurement_category("works", "某高速公路工程施工监理招标公告") == "services"
    assert normalize_procurement_category("works", "某医院综合楼施工及监理总承包工程") == "works"
    assert normalize_procurement_category(None, "某园区房建施工总承包招标公告") == "works"
    assert normalize_procurement_category(None, "某医院CT彩超医疗设备采购中标公告") == "goods"
    assert normalize_procurement_category(None, "某园区物业管理及安保服务采购") == "services"
    assert normalize_procurement_category(None, "某医院超声设备维保服务采购") == "services"
    junk_doc = _doc("<p>招标人：包件名称</p>")
    assert clean_org_span(junk_doc.find_labeled(["招标人"])) is None


def test_wave6_epc_supervision_shortlist_tender_sichuan_amt_multilot_and_amend_postpone():
    from miaoqia_pack_procurement.extractors._common import normalize_procurement_category

    # 1. EPC-监理 / 工程总承包-全过程咨询 -> services (unless explicit 施工及监理)
    assert normalize_procurement_category("works", "怀远经开区汽车零部件产业园建设一期项目EPC监理招标公告") == "services"
    assert normalize_procurement_category("works", "砀山县皖北区域大健康产业园项目（EPC）全过程咨询项目中标候选人公示") == "services"
    assert normalize_procurement_category("works", "武汉天河站集疏运系统工程施工及监理EPC总承包") == "works"

    # 2. 入围招标公告 routes cleanly to TenderNoticeExtractor (tender) and NOT ResultNoticeExtractor
    shortlist_tender = _doc(
        "<h1>通号（郑州）电气化局集团有限公司2026年第二批站前专业物资集中采购入围招标公告</h1>"
        "<p>招标人：通号（郑州）电气化局集团有限公司</p>"
    )
    assert TenderNoticeExtractor().applies(shortlist_tender, {"source_id": "national-public-resources"}) is True
    assert ResultNoticeExtractor().applies(shortlist_tender, {"source_id": "national-public-resources"}) is False
    st_res, _ = _run_and_validate(TenderNoticeExtractor(), shortlist_tender)
    assert st_res.facts[0]["notice_type"] == "tender"

    # 3. Sichuan 中标金额（元/%） accepts numeric yuan (as price_kind=total) and rejects % fee rates
    sc_award = _doc(
        "<h1>江油市城乡燃气设施升级与智慧化改造项目设计中标结果公告</h1>"
        "<table>"
        "<tr><td>招标人</td><td>江油市住建局</td></tr>"
        "<tr><td>中标人</td><td>成都华润燃气设计有限公司</td></tr>"
        "<tr><td>中标金额（元/%）</td><td>1490640.000</td></tr>"
        "</table>"
    )
    sc_res, _ = _run_and_validate(ResultNoticeExtractor(), sc_award)
    sc_br = sc_res.facts[0]["lots"][0]["bid_results"][0]
    assert sc_br["price"]["value"] == "1490640" and sc_br["price_kind"] == "total"

    sc_rate = _doc(
        "<h1>某费率招标项目中标结果公告</h1>"
        "<table>"
        "<tr><td>招标人</td><td>江油市住建局</td></tr>"
        "<tr><td>中标人</td><td>某测绘公司</td></tr>"
        "<tr><td>中标金额（元/%）</td><td>76.50%</td></tr>"
        "</table>"
    )
    sr_res, _ = _run_and_validate(ResultNoticeExtractor(), sc_rate)
    assert "price" not in sr_res.facts[0]["lots"][0]["bid_results"][0]

    # 4. Multi-lot budget.raw summing (including 含税 preference, without double-counting 总预算...其中)
    ml_doc1 = _doc(
        "<h1>多包预算测试招标公告</h1>"
        "<p>招标人：合肥市水务局</p>"
        "<p>预算金额：第1包17.84万元;第2包33.45万元</p>"
    )
    ml_res1, _ = _run_and_validate(TenderNoticeExtractor(), ml_doc1)
    assert ml_res1.facts[0]["budget"]["value"] == "512900"

    ml_doc2 = _doc(
        "<h1>标段含税不含税多包预算招标公告</h1>"
        "<p>招标人：合肥市水务局</p>"
        "<p>预算金额：标段1不含税13554000元,含税14773860元；标段2不含税9036000元,含税9849240元。本项目一年一签。</p>"
    )
    ml_res2, _ = _run_and_validate(TenderNoticeExtractor(), ml_doc2)
    assert ml_res2.facts[0]["budget"]["value"] == "24623100"

    ml_doc3 = _doc(
        "<h1>带总预算前缀多包预算招标公告</h1>"
        "<p>招标人：合肥市水务局</p>"
        "<p>预算金额：本项目年度总预算85万元，其中一包预算42.5万元，二包预算42.5万元。</p>"
    )
    ml_res3, _ = _run_and_validate(TenderNoticeExtractor(), ml_doc3)
    assert ml_res3.facts[0]["budget"]["value"] == "850000"

    # 5. Free-text amendment postponement deadlines without colon labels
    amd_free = _doc(
        "<h1>合肥市某市政工程澄清更正公告</h1>"
        "<p>招标人：合肥市水务局</p>"
        "<p>一、更正内容</p>"
        "<p>本项目原定投标文件递交截止时间及开标时间为2026年12月10日9时30分，现延期至2026年12月22日 14:30，请各潜在投标人悉知。</p>"
    )
    af_res, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_free)
    af_ddls = {d["type"]: d["at"]["value"] for d in af_res.facts[0]["lots"][0]["deadlines"]}
    assert af_ddls["bid_submission"] == "2026-12-22T06:30:00Z"

    # 6. Amended budget and max_price correction clauses
    amd_amt = _doc(
        "<h1>东至县公安局车管所建设项目更正公告</h1>"
        "<p>采购人：东至县公安局交通管理大队</p>"
        "<p>二、更正信息</p>"
        "<p>更正内容：</p>"
        '<p>招标公告中“预算金额、最高限价：15244537.69万元”，更正为“预算金额、最高限价：15244537.69元”。</p>'
        "<p>更正日期：2026年12月7日</p>"
    )
    amt_res, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_amt)
    assert amt_res.facts[0]["budget"]["value"] == "15244537.69"
    assert amt_res.facts[0]["max_price"]["value"] == "15244537.69"
    assert amt_res.facts[0]["lots"][0]["budget"]["value"] == "15244537.69"
    assert amt_res.facts[0]["lots"][0]["max_price"]["value"] == "15244537.69"
    assert amt_res.facts[0]["budget"] is not amt_res.facts[0]["lots"][0]["budget"]
    assert amt_res.facts[0]["max_price"] is not amt_res.facts[0]["lots"][0]["max_price"]

    # 7. Multi-clause amended budgets emit zero orphan ev_ refs, and stop at STOP_SECTION / ATTACHMENT_LINE
    amd_multi_amt = _doc(
        "<h1>某设备采购更正公告</h1>"
        "<p>采购人：合肥市第一人民医院</p>"
        "<p>1. 预算金额：100万元，更正为：120万元。</p>"
        "<p>2. 经二次核定，预算金额：120万元，更正为：150万元。</p>"
        "<p>四、凡对本次公告内容提出询问，请按以下方式联系。</p>"
        "<p>预算金额：150万元，更正为：999万元。</p>"
    )
    multi_res, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_multi_amt)
    assert multi_res.facts[0]["budget"]["value"] == "1500000"

    amd_attach_stop = _doc(
        "<h1>某工程更正公告</h1>"
        "<p>采购人：合肥市水务局</p>"
        "<p>附件：历史更正文件</p>"
        "<p>最高限价：200万元，更正为：300万元。</p>"
    )
    att_res, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_attach_stop)
    assert "max_price" not in att_res.facts[0]
    assert att_res.facts[0]["amendment"]["changes"] == []

    # 8. Deterministic amendment.changes[] populated with valid amd_ IDs and provenance
    chg_paths = {c["field_path"] for c in amt_res.facts[0]["amendment"]["changes"]}
    assert chg_paths == {"/budget", "/max_price"}

    # 9. Wave 13B: postpone patterns run first (last valid match wins) and skip 原/原公告/首次 labels
    amd_pp = _doc(
        "<h1>某医院设备采购更正公告</h1>"
        "<p>采购人：合肥市第一人民医院</p>"
        "<table><tr><th>原公告投标截止时间</th><td>2026年11月30日 09:00</td></tr></table>"
        "<p>一、更正事项：首次公告投标截止时间：2026年11月30日09时00分。</p>"
        "<p>现将投标文件递交截止时间延期至2026年12月10日 09:30，开标时间延期至2026年12月10日 09:30。</p>"
        "<p>补充通知：投标文件递交截止时间进一步延期至2026年12月15日 14:00，开标时间调整为2026年12月15日 14:00。</p>"
    )
    pp_res, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_pp)
    pp_ddls = {d["type"]: d["at"]["value"] for d in pp_res.facts[0]["lots"][0]["deadlines"]}
    assert pp_ddls["bid_submission"] == "2026-12-15T06:00:00Z"
    assert pp_ddls["bid_opening"] == "2026-12-15T06:00:00Z"

    amd_orig_guard = _doc(
        "<h1>某系统变更公告</h1>"
        "<p>采购人：合肥市水务局</p>"
        "<p>原投标截止时间：2026年11月20日 09:00</p>"
        "<p>更正后投标截止时间：2026年12月18日 10:00</p>"
    )
    og_res, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_orig_guard)
    og_ddls = {d["type"]: d["at"]["value"] for d in og_res.facts[0]["lots"][0]["deadlines"]}
    assert og_ddls["bid_submission"] == "2026-12-18T02:00:00Z"

    # Place names ending in 原 (平原县) and explicit 更正后 after 原公告 context must NOT be skipped
    amd_place = _doc(
        "<h1>平原县某校舍改造更正公告</h1>"
        "<p>采购人：平原县教育局</p>"
        "<p>本项目平原县项目 投标截止时间：2026年12月18日 10:00</p>"
    )
    pl_res, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_place)
    pl_ddls = {d["type"]: d["at"]["value"] for d in pl_res.facts[0]["lots"][0]["deadlines"]}
    assert pl_ddls["bid_submission"] == "2026-12-18T02:00:00Z"

    amd_after_orig = _doc(
        "<h1>某项目更正公告</h1>"
        "<p>采购人：太原市教育局</p>"
        "<p>原公告信息如下，现更正后投标截止时间：2026年12月18日 10:00</p>"
    )
    ao_res, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_after_orig)
    ao_ddls = {d["type"]: d["at"]["value"] for d in ao_res.facts[0]["lots"][0]["deadlines"]}
    assert ao_ddls["bid_submission"] == "2026-12-18T02:00:00Z"

    # Wave 13D: comma-separated deadline clauses & 获取招标文件截止时间 without trailing 时间 before comma
    amd_szcg = _doc(
        "<h1>关于南方科技大学AI计算中心服务器及配套集成项目采购的更正公告</h1>"
        "<p>原公告的采购项目编号：SZCG2026001523</p>"
        "<p>本项目获取招标文件截止时间、投标截止时间、开标时间更正为2026年12月15日8:30（北京时间），"
        "提问截止时间更正为2026年12月10日00:00（北京时间），澄清公布截止时间更正为2026年12月12日00:00（北京时间）。</p>"
        "<p>更正日期：2026年12月08日</p>"
    )
    szcg_res, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_szcg)
    szcg_ddls = {d["type"]: (d["at"]["value"], d["at"].get("precision")) for d in szcg_res.facts[0]["lots"][0]["deadlines"]}
    assert szcg_ddls["doc_obtain_end"] == ("2026-12-15T00:30:00Z", "minute")
    assert szcg_ddls["bid_submission"] == ("2026-12-15T00:30:00Z", "minute")
    assert szcg_ddls["bid_opening"] == ("2026-12-15T00:30:00Z", "minute")
    assert all(c["id"].startswith("amd_") for c in amt_res.facts[0]["amendment"]["changes"])
    assert any(c["field_path"] == "/lots/0/deadlines/0/at" for c in af_res.facts[0]["amendment"]["changes"])


def test_wave16b_tender_mof_section_deadlines_and_narrative_clause():
    """Wave 16B: MOF/CCGP section-scoped bare '时间：' and narrative '截止时间为...' populate tender deadlines."""
    mof_doc = _doc(
        "<h1>某市卫生健康委信息平台采购项目公开招标公告</h1>"
        "<p>采购人：某市卫生健康委员会</p>"
        "<p>三、获取招标文件</p>"
        "<p>时间：2026年12月01日至2026年12月08日，每天上午09:00至12:00</p>"
        "<p>四、提交投标文件截止时间、开标时间和地点</p>"
        "<p>时间：2026年12月22日09点30分（北京时间）</p>"
        "<p>地点：电子评标室</p>"
    )
    mres, _ = _run_and_validate(TenderNoticeExtractor(), mof_doc)
    ddls = {d["type"]: d["at"]["value"] for d in mres.facts[0]["lots"][0]["deadlines"]}
    assert ddls["doc_obtain_end"] == "2026-12-08T15:59:59Z"
    assert ddls["bid_submission"] == "2026-12-22T01:30:00Z"
    assert ddls["bid_opening"] == "2026-12-22T01:30:00Z"

    nar_doc = _doc(
        "<h1>某区道路工程招标公告</h1>"
        "<p>采购人：某区住建局</p>"
        "<p>本次项目投标文件递交的截止时间为2026年12月28日10时00分，请按时递交。</p>"
    )
    nres, _ = _run_and_validate(TenderNoticeExtractor(), nar_doc)
    nddls = {d["type"]: d["at"]["value"] for d in nres.facts[0]["lots"][0]["deadlines"]}
    assert nddls["bid_submission"] == "2026-12-28T02:00:00Z"


def test_wave16c_attach_org_uscc_verbatim_and_zero_orphan_evidence():
    """Wave 16C: attach_org_uscc extracts verbatim-grounded USCC for buyer/agency/supplier/bidder without orphan ev_ refs."""
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors.contract_notice import ContractNoticeExtractor
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor

    t_doc = _doc(
        "<h1>某医院医疗影像设备采购公开招标公告</h1>"
        "<p>采购人：某市第一人民医院</p>"
        "<p>统一社会信用代码：12340100485000123A</p>"
        "<p>采购代理机构：安徽省招标集团股份有限公司（统一社会信用代码：91340000148940001B）</p>"
    )
    t_res, t_ctx = _run_and_validate(TenderNoticeExtractor(), t_doc)
    tf = t_res.facts[0]
    assert tf["buyer"]["uscc"] == "12340100485000123A"
    assert "uscc_prov" in tf["buyer"]
    assert tf["agency"]["uscc"] == "91340000148940001B"
    assert {ev for _, ev in evidence_links(tf)} == set(t_ctx.evidence)

    c_doc = _doc(
        "<h1>某医院医疗影像设备采购合同公告</h1>"
        "<p>采购人：某市第一人民医院</p>"
        "<p>供应商：GE医疗系统贸易发展(上海)有限公司（纳税人识别号：91310000607300011C）</p>"
        "<p>合同金额：3800000元</p>"
    )
    c_res, c_ctx = _run_and_validate(ContractNoticeExtractor(), c_doc)
    cf = c_res.facts[0]
    assert cf["contract"]["supplier"]["uscc"] == "91310000607300011C"
    assert "uscc_prov" in cf["contract"]["supplier"]
    assert {ev for _, ev in evidence_links(cf)} == set(c_ctx.evidence)

    r_doc = _doc(
        "<h1>某医院医疗影像设备采购中标结果公告</h1>"
        "<p>采购人：某市第一人民医院（统一社会信用代码：12340100485000123A）</p>"
        "<p>中标人：东软医疗系统股份有限公司</p>"
        "<p>统一社会信用代码：91210100702000123D</p>"
        "<p>中标金额：2950000元</p>"
    )
    r_res, r_ctx = _run_and_validate(ResultNoticeExtractor(), r_doc)
    rf = r_res.facts[0]
    assert rf["buyer"]["uscc"] == "12340100485000123A"
    assert rf["lots"][0]["bid_results"][0]["bidder"]["uscc"] == "91210100702000123D"
    assert {ev for _, ev in evidence_links(rf)} == set(r_ctx.evidence)


def test_wave16a4_prose_money_entrusted_buyer_and_procurement_category_fallback():
    from miaoqia_pack_procurement.extractors.intent_notice import IntentNoticeExtractor
    from miaoqia_pack_procurement.extractors.notice_title import classify_title_text
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor

    # 1. Notice title kinds: [不见面开标], 采前公示 -> intent, 招标控制价/答疑 -> amendment/clarification
    assert classify_title_text("梧州市城市污水管网改造施工招标公告 [不见面开标]") == "tender"
    assert classify_title_text("【中邮保险江苏分公司户外广告投放项目】采前公示") == "intent"
    assert classify_title_text("某道路工程招标控制价及考核单价公告") == "amendment"
    assert classify_title_text("某铁路工程最高投标限价公告") == "amendment"
    assert classify_title_text("某铁路技术服务招标文件答疑") == "amendment"

    # 2. Prose budget/max_price + qualification-threshold guard + narrative/entrusted buyer + Tier-3 works fallback
    zj_doc = _doc(
        "<h1>淳政工出【2026】1号临岐村共富工坊项目招标公告[A3300000090013029001001]</h1>"
        "<p>2.1 项目概况：本项目投资估算 617.897900 万元，工程概算 520.573100 万元，本次招标建安工程造价 520.573100 万元。</p>"
        "<p>2.3 本标段概算投资在1亿元及以上的水利工程方可投标，合同估算价在500万元及以上业绩有效。</p>"
        "<p>招标人（项目业主）为淳安县红岐实业有限公司。</p>"
        "<p>最高投标限价：498.5万元，但单价：192.00元/平方米不采纳。</p>"
    )
    zj_res, _ = _run_and_validate(TenderNoticeExtractor(), zj_doc)
    zf = zj_res.facts[0]
    assert zf["buyer"]["name_raw"] == "淳安县红岐实业有限公司"
    assert zf["budget"]["value"] == "5205731"
    assert zf["max_price"]["value"] == "4985000"
    assert zf["procurement_category"] == "works"

    # Qualification-threshold negative guard: only threshold numbers present -> no budget hallucinated
    thresh_doc = _doc(
        "<h1>某水利工程施工招标公告</h1>"
        "<p>招标人：某水投公司</p>"
        "<p>资质要求：标段概算投资在1亿元及以上，投标人完成过类似业绩合同估算价5000万元及以上。</p>"
    )
    th_res, _ = _run_and_validate(TenderNoticeExtractor(), thresh_doc)
    assert "budget" not in th_res.facts[0]

    # 3. China Post entrusted buyer with parens + 分公司 + 约为/共计 + lot max_price sum -> notice max_price
    cp_doc = _doc(
        "<h1>【中邮信科2027-2029年摆渡班车租赁服务】询比公告</h1>"
        "<p>中邮通建设咨询有限公司（以下简称“采购代理”）受中国邮政集团有限公司山东省分公司委托。</p>"
        "<p>本项目预算总金额约为 6000 万元。</p>"
        "<table>"
        "<tr><td>包号</td><td>采购内容（地市）</td><td>年最高限价金额（万元）</td></tr>"
        "<tr><td>包1</td><td>济南班车服务</td><td>120</td></tr>"
        "<tr><td>包2</td><td>青岛班车服务</td><td>80</td></tr>"
        "</table>"
    )
    cp_res, _ = _run_and_validate(TenderNoticeExtractor(), cp_doc)
    cpf = cp_res.facts[0]
    assert cpf["buyer"]["name_raw"] == "中国邮政集团有限公司山东省分公司"
    assert cpf["budget"]["value"] == "60000000"
    assert cpf["max_price"]["value"] == "2000000"
    assert cpf["procurement_category"] == "services"

    # 4. 采前公示 routes to IntentNoticeExtractor and classifies category cleanly
    intent_doc = _doc(
        "<h1>【中邮保险江苏分公司户外广告投放项目】采前公示</h1>"
        "<p>中邮保险公司委托，本项目受中邮人寿保险股份有限公司江苏分公司（以下简称“采购人”）委托进行直接采购。</p>"
    )
    assert IntentNoticeExtractor().applies(intent_doc, {"source_id": "china-post-cg"})
    ires, _ = _run_and_validate(IntentNoticeExtractor(), intent_doc)
    assert ires.facts[0]["notice_type"] == "intent"
    assert ires.facts[0]["procurement_category"] == "services"

    # 5. Tier-1 explicit label + ResultNoticeExtractor procurement_category
    sj_award = _doc(
        "<h1>[招设2026A00201(第二次)]基础力学试验装置(第二次)中标公告</h1>"
        "<p>采购类别：货物</p>"
        "<p>采购人：上海交通大学</p>"
        "<p>中标供应商：上海某仪器有限公司</p>"
        "<p>中标金额：580000元</p>"
    )
    sres, _ = _run_and_validate(ResultNoticeExtractor(), sj_award)
    assert sres.facts[0]["procurement_category"] == "goods"


def test_wave16a5_entrusted_pdf_wraps_heading_buyer_and_china_tower_budget():
    from miaoqia_pack_procurement.extractors.intent_notice import IntentNoticeExtractor

    # 1. PDF wrapped entrusted buyer after 有限公司 + split across newline
    wrapped_doc = _doc(
        "<h1>中国邮政江西省分公司信息网设备维护服务询比公告</h1>"
        "<p>江西国政招标咨询有限公司 （以下简称“代理机构”）受\n"
        "中国邮政集团有限公司江西省分公司 （以下简称“采购人”）委\n托，"
        "就本项目进行国内公开询比。</p>"
        "<p>服务地点：南昌。</p>"
    )
    w_res, _ = _run_and_validate(TenderNoticeExtractor(), wrapped_doc)
    assert w_res.facts[0]["buyer"]["name_raw"] == "中国邮政集团有限公司江西省分公司"
    assert w_res.facts[0]["procurement_category"] == "services"

    # 2. Section heading next-line buyer ("一、采购单位\nXXX") in multiline block
    hdr_doc = _doc(
        "<h1>中邮保险江苏分公司户外广告投放项目采前公示</h1>"
        "<p>一、采购单位\n中邮人寿保险股份有限公司江苏分公司\n二、项目名称\n户外广告投放项目</p>"
    )
    h_res, _ = _run_and_validate(IntentNoticeExtractor(), hdr_doc)
    assert h_res.facts[0]["buyer"]["name_raw"] == "中邮人寿保险股份有限公司江苏分公司"

    # 3. China Tower prose budget without colon/space + service cues
    ct_doc = _doc(
        "<h1>中国铁塔遂宁市分公司监管技术服务采购项目公开询比公告</h1>"
        "<p>1.2 采购人：中国铁塔股份有限公司遂宁市分公司。</p>"
        "<p>本项目预估不含税总金额43.215万元，适用增值税税率6%，预估含税总金额45.8079万元。</p>"
        "<p>合同期限（服务期）：自合同签订之日起1年。</p>"
    )
    c_res, _ = _run_and_validate(TenderNoticeExtractor(), ct_doc)
    cf = c_res.facts[0]
    assert cf["buyer"]["name_raw"] == "中国铁塔股份有限公司遂宁市分公司"
    assert cf["budget"]["value"] == "432150"
    assert cf["procurement_category"] == "services"


def test_wave16a6_shanghai_contract_block_pair_and_signed_time():
    from miaoqia_pack_procurement.extractors.contract_notice import ContractNoticeExtractor

    ctr_doc = _doc(
        "<h1>关于打印/复印纸的框架协议合同公告</h1>"
        "<p>采购项目编号:2291201000000353165</p>"
        "<ul>"
        "<li>合同名称:</li><li>关于打印/复印纸的框架协议合同</li>"
        "<li>采购人名称:</li><li>同济大学附属七一中学</li>"
        "<li>中标供应商:</li><li>上海北木经贸发展有限公司</li>"
        "<li>合同金额:</li><li>160948(元)</li>"
        "<li>合同签署时间:</li><li>2026-12-11 20:40:26</li>"
        "</ul>"
    )
    res, _ = _run_and_validate(ContractNoticeExtractor(), ctr_doc)
    fact = res.facts[0]
    assert fact["notice_type"] == "contract"
    assert fact["buyer"]["name_raw"] == "同济大学附属七一中学"
    assert fact["contract"]["supplier"]["name_raw"] == "上海北木经贸发展有限公司"
    assert fact["contract"]["amount"]["value"] == "160948"
    assert fact["contract"]["signed_at"]["value"] == "2026-12-11T12:40:26Z"


def test_wave17b1_doc_obtain_end_eligibility_stubs_and_amendment_paired_changes():
    """Wave 17B-1: full-width/multiline doc_obtain_end, empty eligibility stub skip vs join, and paired amendment changes[]."""
    # 1. Tender doc_obtain_end with ～ & multi-line continuation, plus empty vs multi-block eligibility requirements
    tender_doc = _doc(
        "<h1>某医院医疗设备采购招标公告</h1>"
        "<p>采购人：某市人民医院</p>"
        "<p>三、获取招标文件</p>"
        "<p>时间：2026年04月01日至</p>"
        "<p>2026年04月08日，每天上午09:00至12:00</p>"
        "<p>四、申请人的资格要求</p>"
        "<p>（1）一般资格要求：具有独立承担民事责任的能力</p>"
        "<p>（2）人员资格要求：</p>"
        "<p>（3）业绩要求：/</p>"
        "<p>（4）特定资格要求：</p>"
        "<p>4.1 具备医疗器械经营许可证</p>"
    )
    t_res, _ = _run_and_validate(TenderNoticeExtractor(), tender_doc)
    tfact = t_res.facts[0]
    ddls = {d["type"]: d["at"]["value"] for d in tfact["lots"][0]["deadlines"]}
    assert ddls["doc_obtain_end"] == "2026-04-08T15:59:59Z"
    reqs = [r["text"]["value"] for r in tfact["lots"][0]["requirements"]]
    assert len(reqs) == 2
    assert "一般资格要求：具有独立承担民事责任的能力" in reqs[0]
    assert "4.1 具备医疗器械经营许可证" in reqs[1]
    assert all("人员资格要求：" not in r and "业绩要求：/" not in r for r in reqs)

    # 2. Start-only doc_obtain line must not emit start date as doc_obtain_end
    start_only_doc = _doc(
        "<h1>某设备采购招标公告</h1>"
        "<p>采购人：某学校</p>"
        "<p>三、获取招标文件</p>"
        "<p>时间：2026年04月01日09:00起发售</p>"
    )
    so_res, _ = _run_and_validate(TenderNoticeExtractor(), start_only_doc)
    assert not any(d["type"] == "doc_obtain_end" for d in so_res.facts[0]["lots"][0].get("deadlines", []))

    # 3. Amendment paired changes[] across inline, block pair, and table + postponed deadline
    amd_doc = _doc(
        "<h1>某信息系统采购更正公告</h1>"
        "<p>采购人：某省财政厅</p>"
        "<p>原公告内容：投标截止时间为2026年05月10日09:00；现更正为：2026年05月20日14:30</p>"
        "<table>"
        "<tr><th>更正事项</th><th>原内容</th><th>更正后</th></tr>"
        "<tr><td>质保期</td><td>质保期一年</td><td>质保期三年免费上门维保</td></tr>"
        "</table>"
    )
    a_res, _ = _run_and_validate(AmendmentNoticeExtractor(), amd_doc)
    afact = a_res.facts[0]
    amd_sec = afact["amendment"]
    assert len(amd_sec["changes"]) >= 2
    assert any(d["type"] == "bid_submission" and d["at"]["value"] == "2026-05-20T06:30:00Z" for d in afact["lots"][0].get("deadlines", []))
    assert any(ch.get("after", {}).get("value") == "质保期三年免费上门维保" for ch in amd_sec["changes"])


def test_wave18b_active_tender_deadlines_multilot_and_single_source():
    """Wave 18B: multi-occurrence deadline labels, grid[:3] multi-lot tables, and deterministic single_source_supplier."""
    tender_doc = _doc(
        "<h1>某医学院实验设备分包招标公告</h1>"
        "<p>采购人：某医科大学</p>"
        "<p>投标截止时间：</p>"
        "<p>三、获取采购文件：2026年06月01日至2026年06月08日，每天09:00至17:00</p>"
        "<p>四、响应文件提交</p>"
        "<p>响应文件提交截止时间：2026年06月15日09:30</p>"
        "<table>"
        "<tr><td colspan='3'>分包明细表</td></tr>"
        "<tr><th>包号</th><th>包名称</th><th>预算金额（元）</th></tr>"
        "<tr><td>第1包</td><td>医学影像实验室建设</td><td>1200000</td></tr>"
        "<tr><td>第2包</td><td>分子生物学平台</td><td>800000</td></tr>"
        "</table>"
    )
    t_res, _ = _run_and_validate(TenderNoticeExtractor(), tender_doc)
    tfact = t_res.facts[0]
    assert len(tfact["lots"]) == 2
    ddls = {d["type"]: d["at"]["value"] for d in tfact["lots"][0]["deadlines"]}
    assert ddls["doc_obtain_end"] == "2026-06-08T15:59:59Z"
    assert ddls["bid_submission"] == "2026-06-15T01:30:00Z"

    ss_doc = _doc(
        "<h1>某医院彩超维保单一来源采购公示</h1>"
        "<p>采购人：某市中心医院</p>"
        "<p>拟定唯一供应商名称：深圳迈瑞生物医疗电子股份有限公司</p>"
        "<p>预算金额：350000元</p>"
    )
    s_res, _ = _run_and_validate(TenderNoticeExtractor(), ss_doc)
    sfact = s_res.facts[0]
    assert sfact["single_source_supplier"]["name_raw"] == "深圳迈瑞生物医疗电子股份有限公司"


def test_e2_2_tender_disqualification_isolation_and_art22_preservation():
    """E2.2: isolate disqualification headings/clauses while preserving Article 22 credit clauses."""
    doc = _doc(
        "<h1>某医院医疗设备采购招标公告</h1>"
        "<p>采购人：某市第一人民医院</p>"
        "<p>二、申请人的资格要求</p>"
        "<p>（1）信用要求：在“信用中国”网站查询，无被列入失信被执行人及其他不符合《中华人民共和国政府采购法》第二十二条规定条件的信用记录</p>"
        "<p>（2）否决投标：未按招标文件要求密封的投标文件将被否决</p>"
        "<p>三、废标或否决投标情形</p>"
        "<p>（1）不合格原因：未提供有效营业执照的资格审查不合格</p>"
    )
    res, _ = _run_and_validate(TenderNoticeExtractor(), doc)
    reqs = [r["text"]["value"] for r in res.facts[0]["lots"][0]["requirements"]]
    assert len(reqs) == 1
    assert "第二十二条" in reqs[0]
    assert all("否决" not in r and "不合格" not in r for r in reqs)


def test_e2_4_amendment_changes_and_summary_real_dom():
    """E2.4: cover table placeholder fallback, multi-block summary, reversed postpone phrasing, dated deadline labels, control-price fallback, and termination routing."""
    # 1. Bare '更正内容：' label + table with '详见采购文件' in before/after cols -> fall back to label_col (ntc_01M9QCC71QCTNEMQRWJF2HNXEP)
    d1 = _doc(
        "<h1>某中学校园全域安防监控升级改造项目更正公告</h1>"
        "<p>原公告的采购项目名称：某中学校园全域安防监控升级改造项目</p>"
        "<p>二、更正信息</p>"
        "<p>更正事项：采购公告、采购文件</p>"
        "<p>更正内容：</p>"
        "<table>"
        "<tr><th>序号</th><th>更正项</th><th>更正前内容</th><th>更正后内容</th></tr>"
        "<tr><td>1</td><td>谈判文件第三部分监控技术参数已调整；第五部分响应格式调整</td><td>详见采购文件</td><td>详见采购文件</td></tr>"
        "</table>"
    )
    r1, _ = _run_and_validate(AmendmentNoticeExtractor(), d1)
    a1 = r1.facts[0]["amendment"]
    assert "监控技术参数" in a1["summary"]["value"]
    assert a1["summary"]["value"] != "更正内容："
    assert len(a1["changes"]) >= 1
    assert "监控技术参数" in a1["changes"][0]["after"]["value"]

    # 2. Multi-block summary + reversed '现更正一致为采购文件获取截止时间...' (ntc_01M9Q4N3PWA2ASFNTEYGNPAW5Y)
    d2 = _doc(
        "<h1>达孜区第五届年货节采购项目更正公告</h1>"
        "<p>原公告的项目名称：达孜区第五届年货节采购项目</p>"
        "<p>更正内容：</p>"
        "<p>1、开标时间不变</p>"
        "<p>2、因潜在投标人提出磋商文件中报名时间不一致，现更正一致为采购文件获取截止时间2026-12-13 23:59:59。</p>"
        "<p>3、供应商须知表冲突部分以最新下载采购文件为准。</p>"
        "<p>三、其他补充事宜：无</p>"
    )
    r2, _ = _run_and_validate(AmendmentNoticeExtractor(), d2)
    f2 = r2.facts[0]
    assert "供应商须知表冲突部分" in f2["amendment"]["summary"]["value"]
    assert any(d["type"] == "doc_obtain_end" and d["at"]["value"] == "2026-12-13T15:59:59Z" for d in f2["lots"][0].get("deadlines", []))
    assert len(f2["amendment"]["changes"]) >= 1

    # 3. KV table '六、投标截止日期:' -> bid_submission deadline (ntc_01M9QB07087NNZ3QQ55FDF7F67)
    d3 = _doc(
        "<h1>莱阳市2026年住宅老旧电梯更新项目变更公告</h1>"
        "<p>原项目名称：莱阳市2026年住宅老旧电梯更新项目</p>"
        "<table>"
        "<tr><td>一、项目名称:</td><td>莱阳市2026年住宅老旧电梯更新项目</td></tr>"
        "<tr><td>六、投标截止日期:</td><td>2026年12月23日 09:00</td></tr>"
        "</table>"
    )
    r3, _ = _run_and_validate(AmendmentNoticeExtractor(), d3)
    f3 = r3.facts[0]
    assert any(d["type"] == "bid_submission" and d["at"]["value"] == "2026-12-23T01:00:00Z" for d in f3["lots"][0].get("deadlines", []))
    assert len(f3["amendment"]["changes"]) >= 1

    # 4. Control price notices -> max_price + /max_price change (ntc_01M9QXGZ8E4V4JFZ47C44NN45Q & ntc_01M9N6S331FA1DZ6Z7Q2Q6FYAQ)
    d4a = _doc(
        "<h1>原保丽森厂房维修项目一期施工-最高限价公示</h1>"
        "<table><tr><td>最高限价(元)：</td><td>5252856.800</td></tr></table>"
    )
    r4a, _ = _run_and_validate(AmendmentNoticeExtractor(), d4a)
    assert r4a.facts[0]["max_price"]["value"] == "5252856.8"
    assert any(ch["field_path"] == "/max_price" for ch in r4a.facts[0]["amendment"]["changes"])

    d4b = _doc(
        "<h1>南宁市供水改造工程招标控制价公示</h1>"
        "<p>1.本项目的招标控制价为人民币陆佰叁拾叁万贰仟陆佰叁拾贰元肆角叁分</p>"
        "<p>（¥6332632.43元）。</p>"
    )
    r4b, _ = _run_and_validate(AmendmentNoticeExtractor(), d4b)
    assert r4b.facts[0]["max_price"]["value"] == "6332632.43"
    assert any(ch["field_path"] == "/max_price" for ch in r4b.facts[0]["amendment"]["changes"])

    # 5. Disguised termination under '更正公告' title routes to TerminationNoticeExtractor (ntc_01M9QN4NDKSX62Z9AZWK4E9TW3)
    d5 = _doc(
        "<h1>临汾市公安局采购项目的更正公告</h1>"
        "<p>二、项目终止的原因</p>"
        "<p>因采购计划有变，重新开展采购活动</p>"
    )
    assert AmendmentNoticeExtractor().applies(d5, {}) is False
    assert TerminationNoticeExtractor().applies(d5, {}) is True
    r5, _ = _run_and_validate(TerminationNoticeExtractor(), d5)
    assert r5.facts[0]["notice_type"] == "termination"


def test_wave20_tender_footnote_lot_rejection_no_orphan_evidence():
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    ex = TenderNoticeExtractor()
    assert ex.version == "0.5.29"
    doc = _doc(
        "<h1>某医院医疗设备采购招标公告</h1>"
        "<p>采购人：某医院</p>"
        "<table>"
        "  <tr><th>包号</th><th>标段名称</th><th>预算金额（万元）</th></tr>"
        "  <tr><td>1</td><td>超声诊断仪采购</td><td>150</td></tr>"
        "  <tr><td colspan='3'>注：上述采购数量为预估量，仅供参考，以实际供货为准。</td></tr>"
        "</table>"
    )
    res, ctx = _run_and_validate(ex, doc)
    fact = res.facts[0]
    assert [l["lot_key"] for l in fact["lots"]] == ["1"]
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}


def test_wave20_tender_disqualification_reason_dropped():
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    ex = TenderNoticeExtractor()
    assert ex.version == "0.5.29"
    doc = _doc(
        "<h1>某医院医疗设备采购招标公告</h1>"
        "<p>采购人：某医院</p>"
        "<p>二、申请人的资格要求：</p>"
        "<p>（1）一般资格：具有独立承担民事责任的能力；</p>"
        "<p>（2）项目负责人资格条件: 水利水电工程二级以上（含二级）注册建造师（不含临时）；注：如未按文件要求提供电子证书，该电子证书无效，视为项目负责人的资格不符合要求；</p>"
        "<p>（3）信誉要求：①投标人被国家、江苏本省省级有关部门暂停招投标或市场准入资格且在公示处罚期内的；⑤企业受到有关部门行政处罚的，资格审查不予通过；</p>"
        "<p>（4）审查否决：资格审查不通过，未提供不分包声明；</p>"
        "<p>（5）评审结论：总承包项目经理、施工负责人不是一级注册建造师，不符合招标文件要求；</p>"
        "<p>（6）特定资格：未提供中小企业声明函，作否决投标处理；</p>"
    )
    res, _ = _run_and_validate(ex, doc)
    req_texts = [
        (r.get("text") or {}).get("value", "")
        for l in (res.facts[0].get("lots") or ())
        for r in (l.get("requirements") or ())
    ]
    assert any("具有独立承担民事责任的能力" in t for t in req_texts)
    assert any("项目负责人资格条件" in t and "注册建造师" in t for t in req_texts)
    assert any("信誉要求" in t and "资格审查不予通过" in t for t in req_texts)
    assert not any("未提供不分包声明" in t or "否决投标" in t or "不是一级注册建造师" in t for t in req_texts)


def test_batch_e_tender_doc_obtain_end_junk_req_consortium_and_sme_guard():
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    ex = TenderNoticeExtractor()
    doc = _doc(
        "<h1>某医院医疗设备采购招标公告</h1>"
        "<p>采购人：某医院</p>"
        "<p>获取招标文件时间：2026年12月1日至2026年12月10日（节假日除外）。</p>"
        "<p>二、申请人的资格要求：</p>"
        "<p>1. 本项目的特定资格要求：</p>"
        "<p>3.2</p>"
        "<p>（1）具有医疗器械经营许可证；</p>"
        "<p>（2）本项目（含包1）是否接受联合体投标：不接受（仅限独立投标人）。</p>"
        "<p>（3）落实政府采购政策需满足的资格要求：本项目非专门面向中小企业，但如属于专门面向中小微企业情况按声明函评审。</p>"
    )
    res, _ = _run_and_validate(ex, doc)
    fact = res.facts[0]
    lot = fact["lots"][0]
    doc_end = next(d for d in lot["deadlines"] if d["type"] == "doc_obtain_end")
    # Day-precision doc_obtain_end promotes to 23:59:59+08:00 == 15:59:59Z
    assert doc_end["at"]["value"] == "2026-12-10T15:59:59Z"
    assert lot.get("consortium_allowed") is False
    req_texts = [(r.get("text") or {}).get("value", "") for r in (lot.get("requirements") or ())]
    assert not any(t in ("3.2", "本项目的特定资格要求：") for t in req_texts)
    assert any("具有医疗器械经营许可证" in t for t in req_texts)
    assert "专门面向中小微企业" not in (fact.get("tags") or ())


def test_batch_e4_e5_compound_lots_macro_budget_tiering_and_reagent_unit_price():
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    # 1. Compound lot cell 采购包1、3 -> folded into single "all" lot without fabricating per-lot prices
    res_doc = _doc(
        "<h1>某医院诊疗设备采购中标结果公告</h1>"
        "<p>采购人：某医院</p>"
        "<table>"
        "  <tr><th>包号</th><th>中标供应商</th><th>中标金额（万元）</th></tr>"
        "  <tr><td>采购包1、3</td><td>杭州某医疗科技有限公司</td><td>120</td></tr>"
        "</table>"
    )
    r_res, _ = _run_and_validate(ResultNoticeExtractor(), res_doc)
    r_fact = r_res.facts[0]
    assert [l["lot_key"] for l in r_fact["lots"]] == ["all"]
    assert all("price" not in br for l in r_fact["lots"] for br in (l.get("bid_results") or ()))
    assert r_fact["award_amount"]["value"] == "1200000"

    # 2. Macro budget tiering: macro 工程概算 / 总投资 rejected when >2x max_price or preceded by 总投资
    macro_doc = _doc(
        "<h1>某医院医技楼改造工程施工招标公告</h1>"
        "<p>招标人：某医院</p>"
        "<p>最高投标限价：1000万元</p>"
        "<p>本项目总投资50000万元，工程概算50000万元（其中本标段约1050万元）。</p>"
    )
    m_res, _ = _run_and_validate(TenderNoticeExtractor(), macro_doc)
    assert "budget" not in m_res.facts[0]
    from miaoqia_pack_procurement.extractors._common import find_labeled_money
    assert find_labeled_money(macro_doc, []) == (None, None)

    tiered_doc = _doc(
        "<h1>某院区弱电智能化工程招标公告</h1>"
        "<p>招标人：某医院</p>"
        "<p>本项目总投资8亿元，工程概算5亿元，其中本次招标估算价1200万元。</p>"
    )
    t_res, _ = _run_and_validate(TenderNoticeExtractor(), tiered_doc)
    assert t_res.facts[0]["budget"]["value"] == "12000000"

    # 3. Sub-1k reagent award classified as unit rate & excluded from notice award_amount
    reagent_doc = _doc(
        "<h1>某医院体外诊断检测试剂采购中标结果公告</h1>"
        "<p>采购人：某医院</p>"
        "<table>"
        "  <tr><th>包号</th><th>供应商名称</th><th>品目名称</th><th>中标金额（元）</th></tr>"
        "  <tr><td>1</td><td>甲生物科技有限公司</td><td>新冠抗体检测试剂盒</td><td>28.50</td></tr>"
        "</table>"
    )
    rg_res, _ = _run_and_validate(ResultNoticeExtractor(), reagent_doc)
    rg_fact = rg_res.facts[0]
    assert rg_fact["lots"][0]["bid_results"][0]["price_kind"] == "unit"
    assert "award_amount" not in rg_fact


def test_batch_e_fix_budget_tiering_and_sz_ggzy_semicolon_requirements():
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    # P0-2: Strictly prefer Tier 1 (本次招标*) > Tier 2 (建安工程造价) > Tier 3 (总投资/工程概算)
    fenghua_doc = _doc(
        "<h1>宁波市奉化区某道路工程施工招标公告</h1>"
        "<p>招标人：宁波市奉化区某建设公司</p>"
        "<p>本项目建安工程造价：142300万元，本次招标建安工程造价：656.0628万元。</p>"
    )
    f_res, _ = _run_and_validate(TenderNoticeExtractor(), fenghua_doc)
    assert f_res.facts[0]["budget"]["value"] == "6560628"

    taizhou_doc = _doc(
        "<h1>台州市某医院院区建设工程施工招标公告</h1>"
        "<p>招标人：台州市某医院</p>"
        "<p>本项目总投资约35.03亿元，建安工程造价约20亿元，本次招标建安工程造价为210428138.73元。</p>"
    )
    t_res, _ = _run_and_validate(TenderNoticeExtractor(), taizhou_doc)
    assert t_res.facts[0]["budget"]["value"] == "210428138.73"

    # P0-3: Skip cross-ref 详见“申请人的资格要求”， extract all 9 semicolon-chained clauses,
    # drop trailing 注：..., and keep day-precision doc_obtain_end extractable alongside morning bid_submission.
    sz_doc = _doc(
        "<h1>深圳市某医院手术室设备采购项目招标公告</h1>"
        "<p>采购人：深圳市某医院</p>"
        "<p>获取招标文件时间：2026年12月01日至2026年12月10日</p>"
        "<p>提交投标文件截止时间：2026年12月10日 09:00</p>"
        "<p>申请人的资格要求：详见“申请人的资格要求”。</p>"
        "<p>二、申请人的资格要求：</p>"
        "<p>1.具有独立法人资格或独立承担民事责任的能力；"
        "2.未被列入失信被执行人名单；"
        "3.具有医疗器械经营许可证或备案凭证；"
        "4.近三年无重大违法记录；"
        "5.单位负责人为同一人的不得同时投标；"
        "6.本项目不接受进口产品投标；"
        "7.本项目不接受联合体投标；"
        "8.具备完善的售后服务体系；"
        "9.本项目不专门面向中小企业采购；注：以上条款须同时满足。</p>"
        "<p>三、获取招标文件</p>"
    )
    sz_res, _ = _run_and_validate(TenderNoticeExtractor(), sz_doc)
    sz_fact = sz_res.facts[0]
    lot = sz_fact["lots"][0]
    req_texts = [r["text"]["value"] for r in lot["requirements"]]
    assert len(req_texts) == 9
    assert all(not rt.startswith("注") for rt in req_texts)
    assert any("9.本项目不专门面向中小企业采购" in rt for rt in req_texts)
    assert "专门面向中小微企业" not in (sz_fact.get("tags") or ())
    ddls = {d["type"]: d for d in lot.get("deadlines") or ()}
    assert "doc_obtain_end" in ddls and "bid_submission" in ddls
    assert ddls["doc_obtain_end"]["at"]["value"] == ddls["bid_submission"]["at"]["value"]
    assert ddls["bid_submission"]["at"]["value"] == "2026-12-10T01:00:00Z"

    em_doc = _doc(
        "<h1>某单位网上超市询价公告</h1>"
        "<p>采购人：某机关服务中心</p>"
    )
    em_res, _ = _run_and_validate(TenderNoticeExtractor(), em_doc)
    assert em_res.facts[0]["method"] == "e_mall"


def test_m42_double_escaped_envelope_single_lot_budget_and_template_var_extend():
    import json as _json
    from miaoqia_pack_procurement.documents import GenericJsonEnvelopeStrategy
    from miaoqia_pack_procurement.extractors.llm_verified import verify_model_extraction
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    # 1. Double-escaped JSON envelope renders clean DOM without <meta>/<span> residue
    strat = GenericJsonEnvelopeStrategy(source_label="test-sz")
    payload = _json.dumps({
        "data": {
            "title": "深圳市宝安区空海医院CT采购项目中标结果公告",
            "txt": (
                "&lt;meta charset='utf-8'&gt;&lt;table&gt;&lt;tr&gt;"
                "&lt;td&gt;项目编号：&lt;span style='font-weight: normal;'&gt;BACG2026000413&lt;/span&gt;&lt;/td&gt;"
                "&lt;/tr&gt;&lt;/table&gt;"
            ),
            "releaseTime": "2026-12-16 10:00:00",
        }
    }).encode("utf-8")
    rendered = strat.render(payload)
    assert "&lt;" not in rendered
    assert "BACG2026000413" in rendered

    # 2. Single-lot title binds sub-lot budget (2650万元) instead of parenthetical total (4850万元)
    lot2_doc = _doc(
        "<h1>安徽省公共卫生临床中心（阜阳）项目3·0T医用磁共振（MRI）成像系统采购项目二包公开招标公告</h1>"
        "<p>采购人：安徽省公共卫生临床中心</p>"
        "<p>预算金额：4850万元（其中一包：2200万元；二包：2650万元）</p>"
        "<p>最高限价：4850万元（其中一包：2200万元；二包：2650万元）</p>"
    )
    lot2_res, _ = _run_and_validate(TenderNoticeExtractor(), lot2_doc)
    lot2_fact = lot2_res.facts[0]
    assert lot2_fact["budget"]["value"] == "26500000"
    assert lot2_fact["max_price"]["value"] == "26500000"
    assert [l["lot_key"] for l in lot2_fact["lots"]] == ["2"]

    # 3. LLM imported_products truncated right before ${...} extends across full verbatim clause & unwraps CJK
    imp_doc = _doc(
        "<h1>某F5维保项目询比公告</h1>"
        "<p>采购人：某电信分公司</p>"
        "<p>产品应是来自中华人民共和国${或是与中华人民共和国有正常贸易与往来的国家或地区}的成熟稳定的产品。</p>"
    )
    cand = {
        "is_procurement_notice": True,
        "notice_type": "tender",
        "title_quote": "某F5维保项目询比公告",
        "buyer_quote": "某电信分公司",
        "lots": [
            {
                "lot_key": "1",
                "conditions": {
                    "imported_products_quote": "产品应是来自中华人民共和国",
                },
            }
        ],
    }
    from miaoqia.sdk.canon import clean_checkbox_policy
    imp_ctx = ExtractionContext(imp_doc, "proc.llm-cleaner@0.8.0")
    h_res = verify_model_extraction(imp_doc, imp_ctx, cand, default_confidence=0.85)
    assert validate_extraction(imp_doc, h_res.facts, imp_ctx.evidence, semantic_validator=validate) == []
    imp_val = h_res.facts[0]["lots"][0]["conditions"]["imported_products"]["value"]
    assert "${" in imp_val and "的成熟稳定的产品。" in imp_val
    assert clean_checkbox_policy(imp_val) == "产品应是来自中华人民共和国或是与中华人民共和国有正常贸易与往来的国家或地区的成熟稳定的产品。"

    # 4. Awarded item trailing 等 trimmed cleanly on brand and model without breaking quote integrity
    aw_doc = _doc(
        "<h1>某医院医疗设备采购中标公告</h1>"
        "<p>采购人：某医院</p>"
        "<table>"
        "  <tr><th>中标供应商</th><th>货物名称</th><th>品牌</th><th>规格型号</th><th>中标金额（万元）</th></tr>"
        "  <tr><td>甲医疗公司</td><td>眼底照相机</td><td>天津 索维等</td><td>SW-2100等</td><td>120</td></tr>"
        "</table>"
    )
    aw_res, _ = _run_and_validate(ResultNoticeExtractor(), aw_doc)
    aitem = aw_res.facts[0]["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert aitem["brand"]["value"] == "天津 索维"
    assert aitem["model"]["value"] == "SW-2100"


def test_pre_r33_multilot_budgets_and_prior_perf_buyer_guard():
    """All 5 multi-lot budget formats yield 1390000 with lot budgets 1190000 + 200000 (no money-as-lot-name); prior-perf 项目业主 ignored."""
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    ex = TenderNoticeExtractor()
    variants = [
        "<p>四、采购预算金额：第一包：119万元。第二包：20万元。</p>",
        "<p>四、采购预算金额： 第一包：119万元。第二包：20万元。</p>",
        "<p>四、采购预算金额：</p><p>第一包：119万元。第二包：20万元。</p>",
        "<p>四、采购预算金额：\n第一包：119万元。第二包：20万元。</p>",
        "<p>四、采购预算金额：</p><p>第一包：119万元。</p><p>第二包：20万元。</p>",
    ]
    for idx, body in enumerate(variants):
        doc = _doc(f"<h1>某市医疗设备采购项目招标公告</h1><p>采购人：某市人民医院</p>{body}")
        res, ctx = _run_and_validate(ex, doc)
        fact = res.facts[0]
        assert fact["budget"]["value"] == "1390000", f"variant {idx}: {fact.get('budget')}"
        by_lot = {lt["lot_key"]: lt for lt in fact["lots"]}
        assert set(by_lot) == {"1", "2"}, f"variant {idx}: {by_lot}"
        for lt in by_lot.values():
            if "name" in lt:
                assert "万元" not in lt["name"]["value"], f"variant {idx} stored money as lot name: {lt}"
        assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}

    # Prior-performance table/paragraph 项目业主 must never hijack buyer.
    perf_doc = _doc(
        "<h1>某机场航站楼机电工程招标公告</h1>"
        "<p>投标人资格要求：须具备类似业绩。</p>"
        "<table>"
        "  <tr><th>项目名称</th><th>项目业主</th><th>合同金额</th></tr>"
        "  <tr><td>旧机场项目</td><td>旧机场建设有限公司</td><td>5000万元</td></tr>"
        "</table>"
        "<p>业绩明细：项目业主：某过往业主有限公司</p>"
        "<p>五、联系方式</p>"
        "<p>招标人：真实机场投资集团有限公司</p>"
    )
    perf_res, _ = _run_and_validate(ex, perf_doc)
    assert perf_res.facts[0]["buyer"]["name_raw"] == "真实机场投资集团有限公司"

