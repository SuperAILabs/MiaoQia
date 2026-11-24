"""Unit and regression tests for production HTML normalizer (doc.html@1.0.0) and Document.find_labeled grid fix."""
from __future__ import annotations

import json
from pathlib import Path

from jsonschema import Draft202012Validator

from miaoqia.sdk.document import Document
from miaoqia.sdk.normalize import decode_html_bytes, html_to_document
from miaoqia.sdk.validation import validate_extraction

ROOT = Path(__file__).resolve().parents[3]
NORM_SCHEMA = json.loads((ROOT / "contracts/schemas/evidence/normalized-document.schema.json").read_text())
VALIDATOR = Draft202012Validator(NORM_SCHEMA)
SNP = "snp_" + "0" * 26


def _norm(html: str) -> Document:
    raw = html_to_document(html, SNP, source_url="https://example.gov.cn/notice/1")
    VALIDATOR.validate(raw)
    doc = Document(raw)
    assert not validate_extraction(doc, [], {})
    return doc


def test_br_tags_split_paragraphs_and_preserve_table_cell_lines():
    html = (
        "<html><body>"
        "<p>招标人：甲公司<br/>代理机构：乙公司<br>项目编号：ABC-2026-001</p>"
        "<div>中标人：丙公司<br/>中标金额：120万元</div>"
        "<table><tr><th>标段</th><th>信息</th></tr>"
        "<tr><td>1</td><td>第一行<br/>第二行</td></tr></table>"
        "</body></html>"
    )
    doc = _norm(html)
    assert doc.pipeline_version == "doc.html@1.0.0"
    texts = [b["text"] for b in doc.blocks if b["kind"] == "paragraph"]
    assert texts == [
        "招标人：甲公司",
        "代理机构：乙公司",
        "项目编号：ABC-2026-001",
        "中标人：丙公司",
        "中标金额：120万元",
    ]
    assert doc.find_labeled(["招标人"]).text == "甲公司"
    assert doc.find_labeled(["代理机构"]).text == "乙公司"
    assert doc.find_labeled(["项目编号"]).text == "ABC-2026-001"
    table = next(b for b in doc.blocks if b["kind"] == "table")
    assert table["rows"][1][1]["text"] == "第一行\n第二行"


def test_mixed_content_div_preserves_all_inline_and_block_runs_in_order():
    html = "<div>招标人：甲公司<p>中标人：乙公司</p>项目编号：ABC-1</div>"
    doc = _norm(html)
    assert [b["text"] for b in doc.blocks] == [
        "招标人：甲公司",
        "中标人：乙公司",
        "项目编号：ABC-1",
    ]
    assert doc.find_labeled(["招标人"]).text == "甲公司"
    assert doc.find_labeled(["中标人"]).text == "乙公司"
    assert doc.find_labeled(["项目编号"]).text == "ABC-1"


def test_semantic_containers_inline_tags_and_tail_after_comment_or_script():
    html = (
        "<html><head><title>公告页</title><script>var x=1;</script></head>"
        "<body><main><section><article>"
        "<span>前缀<!-- 注释 -->后缀</span>"
        "<dl><dt>采购方式</dt><dd><strong>公开招标</strong></dd></dl>"
        "<blockquote><font size='3'>报价：<a href='#'>50万元</a></font></blockquote>"
        "<pre>行一\n行二</pre>"
        "<p>甲<script>bad()</script>乙</p>"
        "</article></section></main>"
        "<nav>导航丢弃</nav><footer>页脚丢弃</footer></body></html>"
    )
    doc = _norm(html)
    assert doc.data["title"] == "公告页"
    texts = [b["text"] for b in doc.blocks]
    assert texts == ["前缀后缀", "采购方式", "公开招标", "报价：50万元", "行一", "行二", "甲乙"]


def test_deep_descendant_table_inside_inline_wrapper_is_not_flattened():
    html = (
        "<div><span><table>"
        "<tr><th>中标供应商名称</th><th>中标金额</th></tr>"
        "<tr><td>某管道有限公司</td><td>88万元</td></tr>"
        "</table></span></div>"
    )
    doc = _norm(html)
    tables = [b for b in doc.blocks if b["kind"] == "table"]
    assert len(tables) == 1
    assert tables[0]["rows"][0][0]["text"] == "中标供应商名称"
    assert tables[0]["rows"][1][0]["text"] == "某管道有限公司"
    assert tables[0]["rows"][1][1]["text"] == "88万元"


def test_nested_layout_table_unwraps_inner_data_table_without_duplicates():
    html = (
        "<table>"
        "<tr><td colspan='2'><div>一、项目编号：XCXCG-2026-001<br/>二、中标信息</div></td></tr>"
        "<tr><td colspan='2'>"
        "  <table>"
        "    <tr><td><b>中标供应商名称</b></td><td><b>中标金额</b></td></tr>"
        "    <tr><td>新兴铸管股份有限公司</td><td>3186000元</td></tr>"
        "  </table>"
        "</td></tr>"
        "<tr><td colspan='2'><div>三、采购人：江山市水务有限公司</div></td></tr>"
        "</table>"
    )
    doc = _norm(html)
    tables = [b for b in doc.blocks if b["kind"] == "table"]
    assert len(tables) == 1
    assert tables[0]["rows"][1][0]["text"] == "新兴铸管股份有限公司"
    assert tables[0]["rows"][1][1]["text"] == "3186000元"

    paras = [b["text"] for b in doc.blocks if b["kind"] == "paragraph"]
    assert paras == ["一、项目编号：XCXCG-2026-001", "二、中标信息", "三、采购人：江山市水务有限公司"]
    # Verify no text duplication across blocks.
    all_text = "\n".join(u.text for u in doc.units())
    assert all_text.count("新兴铸管股份有限公司") == 1


def test_empty_and_malformed_html_return_valid_empty_document():
    for raw in ("", "   \n\t  ", "<!-- only comment -->", "<html><body>   </body></html>"):
        doc = _norm(raw)
        assert doc.blocks == []


def test_decode_html_bytes_utf8_bom_gb18030_and_fallback():
    utf8 = "<html><body>招标公告</body></html>".encode("utf-8")
    assert decode_html_bytes(utf8) == "<html><body>招标公告</body></html>"

    bom = b"\xef\xbb\xbf<html><body>BOM\xe5\x85\xac\xe5\x91\x8a</body></html>"
    decoded_bom = decode_html_bytes(bom)
    assert decoded_bom == "<html><body>BOM公告</body></html>"
    assert not decoded_bom.startswith("\ufeff")

    gbk_with_meta = '<html><head><meta charset="gb2312"></head><body>中标结果公告：镕基工程</body></html>'.encode("gb18030")
    assert "中标结果公告：镕基工程" in decode_html_bytes(gbk_with_meta)

    gbk_no_meta = "<html><body>江西省公共资源交易中心</body></html>".encode("gbk")
    assert "江西省公共资源交易中心" in decode_html_bytes(gbk_no_meta)

    # Undecodable random bytes fall back cleanly without raising.
    broken = b"\xff\xfe\x80\x81invalid"
    assert isinstance(decode_html_bytes(broken), str)


def test_find_labeled_handles_colspan_rowspan_and_never_steals_adjacent_label():
    html = (
        "<table>"
        "<tr><td colspan='2'>采购人</td><td>某市水务集团有限公司</td></tr>"
        "<tr><td rowspan='2'>招标代理机构</td><td rowspan='2'>浙江诚信咨询有限公司</td><td>备注</td></tr>"
        "<tr><td>无</td></tr>"
        "<tr><td>空字段</td><td></td><td>项目编号</td></tr>"
        "</table>"
    )
    doc = _norm(html)

    buyer = doc.find_labeled(["采购人"])
    assert buyer is not None
    assert buyer.text == "某市水务集团有限公司"
    assert doc.quote(buyer.locator()) == buyer.text

    agency = doc.find_labeled(["招标代理机构"])
    assert agency is not None
    assert agency.text == "浙江诚信咨询有限公司"
    assert doc.quote(agency.locator()) == agency.text

    # Empty value cell immediately right of label must NOT steal "项目编号" from col 2.
    assert doc.find_labeled(["空字段"]) is None


def test_xml_declaration_utf8_and_gb2312_parse_completely():
    xhtml_utf8 = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<html><body><h1>某市政工程招标公告</h1><p>招标人：甲公司</p></body></html>"
    )
    doc_utf8 = _norm(xhtml_utf8)
    assert [b["text"] for b in doc_utf8.blocks] == ["某市政工程招标公告", "招标人：甲公司"]
    assert doc_utf8.find_labeled(["招标人"]).text == "甲公司"

    gb_bytes = (
        '<?xml version="1.0" encoding="gb2312"?>\n'
        "<html><body><h1>某水利工程中标公告</h1><p>中标人：乙公司</p></body></html>"
    ).encode("gb18030")
    doc_gb = _norm(decode_html_bytes(gb_bytes))
    assert [b["text"] for b in doc_gb.blocks] == ["某水利工程中标公告", "中标人：乙公司"]
    assert doc_gb.find_labeled(["中标人"]).text == "乙公司"

    # Bare XML declaration with no markup returns valid empty blocks.
    assert _norm('<?xml version="1.0" encoding="UTF-8"?>').blocks == []


def test_overlapping_rowspan_and_colspan_preserves_non_overlapping_rectangular_grid():
    # Case 1: Row 0 col 1 has rowspan=2; Row 1 col 0 claims colspan=2 overlapping (1, 1).
    html1 = (
        "<table>"
        "<tr><td>A</td><td rowspan='2'>B</td></tr>"
        "<tr><td colspan='2'>C</td></tr>"
        "</table>"
    )
    doc1 = _norm(html1)
    rows1 = doc1.blocks[0]["rows"]
    assert rows1[0][1]["text"] == "B" and rows1[0][1]["row_span"] == 2
    assert rows1[1][0]["text"] == "C" and "col_span" not in rows1[1][0]
    assert rows1[1][1] == {"text": "", "covered_by": {"row": 0, "col": 1}}

    # Case 2: Row 1 col 0 claims colspan=3 crossing over (1, 1) owned by (0, 1).
    html2 = (
        "<table>"
        "<tr><td>A</td><td rowspan='2'>B</td><td>D</td></tr>"
        "<tr><td colspan='3'>C</td></tr>"
        "</table>"
    )
    doc2 = _norm(html2)
    rows2 = doc2.blocks[0]["rows"]
    assert len(rows2) == 2 and all(len(r) == 3 for r in rows2)
    assert rows2[0][1]["text"] == "B" and rows2[0][1]["row_span"] == 2
    assert rows2[1][0]["text"] == "C" and "col_span" not in rows2[1][0]
    assert rows2[1][1] == {"text": "", "covered_by": {"row": 0, "col": 1}}

    # Case 3: Multi-row overlap (rowspan=2 + colspan=2 colliding with rowspan=3).
    html3 = (
        "<table>"
        "<tr><td>A</td><td rowspan='3'>B</td></tr>"
        "<tr><td rowspan='2' colspan='2'>C</td></tr>"
        "<tr></tr>"
        "</table>"
    )
    doc3 = _norm(html3)
    rows3 = doc3.blocks[0]["rows"]
    assert len(rows3) == 3 and all(len(r) == 2 for r in rows3)
    assert rows3[0][1]["row_span"] == 3
    assert rows3[1][0]["text"] == "C" and rows3[1][0]["row_span"] == 2 and "col_span" not in rows3[1][0]
    assert rows3[2][0] == {"text": "", "covered_by": {"row": 1, "col": 0}}
    assert rows3[1][1] == {"text": "", "covered_by": {"row": 0, "col": 1}}
    assert rows3[2][1] == {"text": "", "covered_by": {"row": 0, "col": 1}}


def _make_docx(document_xml: str) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", document_xml.encode("utf-8"))
    return buf.getvalue()


def test_docx_plain_text_and_pdf_text_normalizers_produce_schema_valid_documents():
    from miaoqia.sdk.normalize import docx_to_document, pdf_text_to_document, plain_text_to_document

    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>合肥市道路改造工程中标结果公告</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>采购人：合肥市交通局</w:t><w:br/><w:t>项目编号：HF-2026-099</w:t></w:r></w:p>'
        '<w:tbl>'
        '<w:tr>'
        '<w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr><w:p><w:r><w:t>中标信息</w:t></w:r></w:p></w:tc>'
        '</w:tr>'
        '<w:tr>'
        '<w:tc><w:tcPr><w:vMerge w:val="restart"/></w:tcPr><w:p><w:r><w:t>中标人</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>安徽建设工程有限公司</w:t></w:r></w:p></w:tc>'
        '</w:tr>'
        '<w:tr>'
        '<w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p><w:r><w:t></w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>中标价：450万元</w:t></w:r></w:p></w:tc>'
        '</w:tr>'
        '</w:tbl>'
        '</w:body></w:document>'
    )
    raw_doc = docx_to_document(_make_docx(xml), SNP)
    VALIDATOR.validate(raw_doc)
    assert raw_doc["media_type"] == "office_document"
    doc = Document(raw_doc)
    assert doc.blocks[0] == {"index": 0, "kind": "heading", "level": 1, "text": "合肥市道路改造工程中标结果公告"}
    assert doc.blocks[1]["text"] == "采购人：合肥市交通局"
    assert doc.blocks[2]["text"] == "项目编号：HF-2026-099"
    assert doc.find_labeled(["中标人"]).text == "安徽建设工程有限公司"

    import pytest
    with pytest.raises(ValueError, match="DOCX"):
        docx_to_document(b"not a zip", SNP)

    # Plain text and line-split PDF text
    pt = plain_text_to_document("第一行\r\n\r\n第二行  第三词", SNP)
    VALIDATOR.validate(pt)
    assert [b["text"] for b in pt["blocks"]] == ["第一行", "第二行 第三词"]

    pdf_doc = pdf_text_to_document(["标题行\n采购人：甲公司", "中标人：乙公司\n中标价：100万元"], SNP)
    VALIDATOR.validate(pdf_doc)
    assert pdf_doc["media_type"] == "application_pdf"
    assert len(pdf_doc["blocks"]) == 4


def test_docx_security_and_mismatched_vmerge_grid_invariants():
    import pytest
    from miaoqia.sdk.normalize import docx_to_document

    # 1. Mismatched gridSpan + vMerge must NEVER produce invalid non-rectangular covered_by pointers
    mismatched_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:tbl>'
        '<w:tr>'
        '<w:tc><w:tcPr><w:vMerge w:val="restart"/></w:tcPr><w:p><w:r><w:t>A</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>B</w:t></w:r></w:p></w:tc>'
        '</w:tr>'
        '<w:tr>'
        '<w:tc><w:tcPr><w:gridSpan w:val="2"/><w:vMerge/></w:tcPr><w:p><w:r><w:t>C</w:t></w:r></w:p></w:tc>'
        '</w:tr>'
        '</w:tbl></w:body></w:document>'
    )
    raw_doc = docx_to_document(_make_docx(mismatched_xml), SNP)
    VALIDATOR.validate(raw_doc)
    assert validate_extraction(Document(raw_doc), [], {}) == []

    # 2. XXE entity declaration is NOT expanded
    xxe_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        '<w:p><w:r><w:t>&xxe;安全正文</w:t></w:r></w:p>'
        '</w:body></w:document>'
    )
    xxe_doc = docx_to_document(_make_docx(xxe_xml), SNP)
    VALIDATOR.validate(xxe_doc)
    assert "root:" not in json.dumps(xxe_doc)

    # 3. Corrupt CRC-32 inside ZIP raises ValueError (never raw BadZipFile/zlib.error)
    good_zip = bytearray(_make_docx(mismatched_xml))
    # Flip a byte in the compressed payload area
    good_zip[45] ^= 0xFF
    with pytest.raises(ValueError, match="DOCX"):
        docx_to_document(bytes(good_zip), SNP)

    # 4. Oversized XML (>20MB uncompressed) rejected by zip-bomb guard
    huge_xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        '<w:p><w:r><w:t>' + ("A" * (20 * 1024 * 1024 + 64)) + '</w:t></w:r></w:p>'
        '</w:body></w:document>'
    )
    with pytest.raises(ValueError, match="上限"):
        docx_to_document(_make_docx(huge_xml), SNP)
