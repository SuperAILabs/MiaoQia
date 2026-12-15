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


def test_zhejiang_ggzy_checkbox_and_colonless_epc_eligibility():
    """Provenance: ntc_01M9KQ8V6XER75CJ27S3VRSD61 (snp_01M9KQ93CXDMFG200HBF0GZGE4) & ntc_01M9NBH7E9RJK6X4KAKT929643 (snp_01M9NBHAKZGP0PNE0Z600VWSYF)."""
    zj_html = """
    <h1>某省市政道路照明及机电安装工程施工招标公告</h1>
    <p>招标人：某市城市建设投资有限公司</p>
    <p>3. 投标人资格要求</p>
    <p>☑3.1 具备 城市及道路照明工程专业承包贰级及以上 资质；（对应资质应在“浙江省建</p>
    <p>筑市场监管公共服务系统”上资质动态核查结果处于“合格”状态）</p>
    <p>☑3.2 具备有效的企业安全生产许可证，企业主要负责人（法定代表人、企业经理、企业分管安全生产的副经理、企业技术负责人）具有对应有效的安全生产考核合格证书；</p>
    <p>□3.3 自 年 月 日以来□承接过/□完成过 业绩；</p>
    <p>3.4 本次招标□接受/☑不接受联合体投标。</p>
    <p>（4）拟派项目主要成员的委派要求：</p>
    <p>（5） 联合体投标的其他要求</p>
    <p>□3.5 （招标人需要增加的、符合法律法规的其他要求）；</p>
    <p>□3.6 面向中小企业招标的，投标人（或联合体中的中小企业）须为中小企业，并提供《</p>
    <p>中小企业声明函》。</p>
    <p>（二）拟派项目负责人：</p>
    <p>3.7 拟派项目负责人具有注册在投标人单位的 机电工程二级及以上注册 建造师执业资格</p>
    <p>□拟派项目负责人自 年 月 日以来□承接过/□完成过 业绩；</p>
    <p>☑3.9 拟派施工现场专职安全生产管理人员，具有对应有效的安全生产考核合格证书，人数符合住房和城乡建设部相关规定要求；</p>
    <p>3.10 投标人及其拟派项目负责人未被列入建筑市场严重失信名单（以全国建筑市场监管公共服务平台黑名单记录、失信联合惩戒记录和浙江省建筑市场监管公共服务系统严重失信名单的信息为准）；</p>
    <p>3.11 投标人及其拟派项目负责人自 2023年07月01日 起至投标截止日止无行贿犯罪记录；</p>
    <p>4. 招标文件的获取</p>
    <p>获取招标文件时间：2026年12月01日至2026年12月08日</p>
    """
    fact = _run(zj_html, "snp_" + "z" * 25 + "1")
    lot = fact["lots"][0]
    assert lot.get("consortium_allowed") is False
    reqs = [(r["kind"], r["text"]["value"]) for r in (lot.get("requirements") or [])]

    assert any(
        k == "qualification" and "城市及道路照明工程专业承包贰级及以上" in t and "合格”状态）" in t
        for k, t in reqs
    )
    assert any(k == "qualification" and "企业安全生产许可证" in t for k, t in reqs)
    assert any(k == "consortium" and "不接受联合体投标" in t and "□3.5" not in t and "□3.6" not in t for k, t in reqs)
    assert any(k == "personnel" and "机电工程二级及以上注册 建造师执业资格" in t for k, t in reqs)
    assert any(k == "personnel" and "专职安全生产管理人员" in t for k, t in reqs)
    assert any(k == "credit" and "建筑市场严重失信名单" in t for k, t in reqs)
    assert any(k == "credit" and "无行贿犯罪记录" in t for k, t in reqs)

    # Unchecked template clauses and empty sibling headings must never be emitted or glued onto active clauses.
    assert not any(
        "自 年 月 日以来" in t
        or "招标人需要增加的" in t
        or "中小企业声明函" in t
        or "拟派项目主要成员的委派要求" in t
        or "联合体投标的其他要求" in t
        for _, t in reqs
    )
    assert len(reqs) == 7


def test_csg_colspan_banner_eligibility_tables_no_header_bloat():
    """Regression: colspan banner rows (通用资格要求 / 专用资格要求) must not emit header/seq cells or leak across lots."""
    html = """
    <h1>某省电网2026年第三批工程类公开框架招标采购项目招标公告</h1>
    <p>招标人：某省电网建设有限责任公司</p>
    <table>
      <tr><th>序号</th><th>标的名称</th><th>标段号</th><th>标段名称</th><th>预计采购金额（万元）</th></tr>
      <tr><td>1</td><td>500kV线路工程(地基基础)</td><td>1-1</td><td>一标段500kV线路工程(地基基础)</td><td>5000</td></tr>
      <tr><td>1</td><td>500kV线路工程(地基基础)</td><td>1-2</td><td>二标段500kV线路工程(地基基础)</td><td>5000</td></tr>
      <tr><td>2</td><td>220kV生产项目施工</td><td>2-1</td><td>三标段220kV生产项目施工</td><td>3000</td></tr>
    </table>
    <p>三、投标人资格要求</p>
    <table>
      <tr><td colspan="2">通用资格要求</td></tr>
      <tr><td>序号</td><td>内容</td></tr>
      <tr><td>1</td><td>在中华人民共和国境内注册，持有合法有效的企业法人营业执照。</td></tr>
      <tr><td>2</td><td>未在国家企业信用信息公示系统中列入严重违法失信企业名单。</td></tr>
    </table>
    <table>
      <tr><td colspan="3">专用资格要求</td></tr>
      <tr><td>序号</td><td>内容</td><td>关联标的/标包/标段</td></tr>
      <tr><td>1</td><td>必须持有合法有效的输变电工程专业承包一级资质或地基基础专业承包三级资质。</td><td>500kV线路工程(地基基础)</td></tr>
      <tr><td>2</td><td>持有合法有效的电力工程施工总承包二级及以上资质与安全生产许可证。</td><td>220kV生产项目施工</td></tr>
    </table>
    <p>四、招标文件的获取</p>
    <p>获取时间：2026年12月10日至2026年12月17日</p>
    """
    fact = _run(html, "snp_" + "c" * 25 + "1")
    lots = {l["lot_key"]: [r["text"]["value"] for r in (l.get("requirements") or [])] for l in fact["lots"]}
    assert set(lots) == {"1-1", "1-2", "2-1"}

    forbidden = {"序号", "内容", "关联标的/标包/标段", "1", "2"}
    for lkey, texts in lots.items():
        assert len(texts) == 3, (lkey, texts)
        assert not (set(texts) & forbidden), (lkey, texts)
        assert any("企业法人营业执照" in t for t in texts)
        assert any("严重违法失信企业名单" in t for t in texts)

    for lkey in ("1-1", "1-2"):
        assert any("输变电工程专业承包一级资质" in t for t in lots[lkey])
        assert not any("电力工程施工总承包二级" in t for t in lots[lkey])
    assert any("电力工程施工总承包二级" in t for t in lots["2-1"])
    assert not any("输变电工程专业承包一级资质" in t for t in lots["2-1"])
