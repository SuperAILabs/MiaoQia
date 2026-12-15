"""Milestone C2 regression suite: EPC, ZCY, and table-based deterministic eligibility extraction."""
from __future__ import annotations

from pathlib import Path

from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.testing import html_to_document
from miaoqia.sdk.validation import evidence_links, validate_extraction
from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor
from miaoqia_pack_procurement.validation import validate as procurement_validate

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "sources"


def _run(html: str, snap: str):
    doc = Document(html_to_document(html, snap))
    ex = TenderNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert len(res.facts) == 1
    assert not validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=procurement_validate)
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}
    return res.facts[0]


def test_real_epc_anhui_ggzy_fixture_extracts_nested_decimal_eligibility():
    raw_html = (FIXTURES / "anhui_ggzy_detail_tender.html").read_text(encoding="utf-8")
    doc = Document(html_to_document(raw_html, "snp_" + "a" * 26))
    ex = TenderNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert len(res.facts) == 1
    assert not validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=procurement_validate)
    reqs = res.facts[0]["lots"][0].get("requirements") or []
    by_kind_texts = [(r["kind"], r["text"]["value"]) for r in reqs]
    assert any(k == "qualification" and "设计资质" in t and "市政行业" in t for k, t in by_kind_texts)
    assert any(k == "qualification" and "施工资质" in t and ("一级" in t or "二级" in t) for k, t in by_kind_texts)
    assert any(k == "personnel" and "项目总负责人" in t for k, t in by_kind_texts)
    assert any(k == "credit" and "失信" in t for k, t in by_kind_texts)
    assert not any("3.2" in t and "/。" in t for _, t in by_kind_texts)
    assert not any("否决投标" in t or "资格审查不通过" in t for _, t in by_kind_texts)


def test_table_based_epc_and_zcy_eligibility_extraction():
    # 1. KV table EPC eligibility
    kv_html = """
    <h1>某工业园区市政工程EPC总承包招标公告</h1>
    <p>招标人：某高新区管委会</p>
    <p>3. 投标人资格要求</p>
    <table>
      <tr><td>设计资质要求</td><td>具备工程设计市政行业甲级资质</td></tr>
      <tr><td>施工资质要求</td><td>具备市政公用工程施工总承包一级资质</td></tr>
      <tr><td>项目负责人要求</td><td>拟派项目总负责人须具备一级注册建造师资格</td></tr>
      <tr><td>废标条款</td><td>未提供承诺书作否决投标处理</td></tr>
    </table>
    <p>4. 招标文件的获取</p>
    """
    f1 = _run(kv_html, "snp_" + "e" * 26)
    reqs1 = [(r["kind"], r["text"]["value"]) for r in (f1["lots"][0].get("requirements") or [])]
    assert len(reqs1) == 3
    assert any(k == "qualification" and "工程设计市政行业甲级" in t for k, t in reqs1)
    assert any(k == "qualification" and "施工总承包一级" in t for k, t in reqs1)
    assert any(k == "personnel" and "一级注册建造师" in t for k, t in reqs1)
    assert not any("否决投标" in t for _, t in reqs1)

    # 2. Multi-lot horizontal eligibility table filters per lot cleanly
    multilot_html = """
    <h1>某医院改扩建工程设计施工总承包招标公告</h1>
    <p>采购人：某人民医院</p>
    <table>
      <tr><th>包号</th><th>标段名称</th><th>预算金额（万元）</th></tr>
      <tr><td>1</td><td>建筑主体EPC</td><td>5000</td></tr>
      <tr><td>2</td><td>智能化专项工程</td><td>1200</td></tr>
    </table>
    <p>三、投标人资格要求</p>
    <table>
      <tr><th>包号</th><th>资质要求</th><th>项目经理要求</th></tr>
      <tr><td>1</td><td>具备建筑工程施工总承包一级资质</td><td>一级注册建造师（建筑工程）</td></tr>
      <tr><td>2</td><td>具备电子与智能化工程专业承包二级资质</td><td>二级注册建造师（机电工程）</td></tr>
    </table>
    """
    f2 = _run(multilot_html, "snp_" + "m" * 26)
    lots2 = {l["lot_key"]: [(r["kind"], r["text"]["value"]) for r in (l.get("requirements") or [])] for l in f2["lots"]}
    assert any("建筑工程施工总承包一级" in t for _, t in lots2["1"])
    assert not any("电子与智能化" in t for _, t in lots2["1"])
    assert any("电子与智能化" in t for _, t in lots2["2"])
    assert not any("建筑工程施工总承包一级" in t for _, t in lots2["2"])

    # 3. ZCY/CCGP Chinese numeral heading + Arabic 1./2./3. items
    zcy_html = """
    <h1>某政务云安全运维服务公开招标公告</h1>
    <p>采购人：某市大数据局</p>
    <p>二、申请人的资格要求：</p>
    <p>1. 满足《中华人民共和国政府采购法》第二十二条规定；</p>
    <p>2. 落实政府采购政策需满足的资格要求：专门面向中小企业采购；</p>
    <p>3. 本项目的特定资格要求：具备信息安全服务资质认证（二级及以上）。</p>
    <p>三、获取招标文件</p>
    <p>时间：2026年08月01日至2026年08月07日</p>
    """
    f3 = _run(zcy_html, "snp_" + "z" * 26)
    reqs3 = [r["text"]["value"] for r in (f3["lots"][0].get("requirements") or [])]
    assert len(reqs3) == 3
    assert any("第二十二条" in t for t in reqs3)
    assert any("专门面向中小企业" in t for t in reqs3)
    assert any("信息安全服务资质认证" in t for t in reqs3)
