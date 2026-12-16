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


def _make_cjk_pdf(pages_lines: list[list[str]]) -> bytes:
    import io
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject

    w = PdfWriter()
    cmap = (
        "/CIDInit /ProcSet findresource begin\n"
        "12 dict begin begincmap\n/CMapType 2 def\n"
        "1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
        "1 beginbfrange <0000> <FFFF> <0000> endbfrange\n"
        "endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    touni = DecodedStreamObject()
    touni.set_data(cmap.encode("ascii"))
    touni_ref = w._add_object(touni)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type0"),
        NameObject("/BaseFont"): NameObject("/STSong-Light"),
        NameObject("/Encoding"): NameObject("/Identity-H"),
        NameObject("/ToUnicode"): touni_ref,
        NameObject("/DescendantFonts"): ArrayObject([w._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/CIDFontType0"),
            NameObject("/BaseFont"): NameObject("/STSong-Light"),
            NameObject("/CIDSystemInfo"): DictionaryObject({}),
        }))]),
    })
    font_ref = w._add_object(font)
    for lines in pages_lines:
        page = w.add_blank_page(width=595, height=842)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
        })
        ops = ["BT /F1 12 Tf 50 750 Td"]
        for line in lines:
            if line:
                ops.append(f"0 -20 Td <{line.encode('utf-16-be').hex()}> Tj")
        ops.append("ET")
        st = DecodedStreamObject()
        st.set_data("\n".join(ops).encode("ascii"))
        page[NameObject("/Contents")] = w._add_object(st)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _make_xlsx(sheets: list[tuple[str, list[list[object]]]], *, merges_by_sheet: dict[int, list[str]] | None = None) -> bytes:
    import io
    import zipfile
    from xml.sax.saxutils import escape

    shared: list[str] = []
    shared_idx: dict[str, int] = {}

    def intern(s: str) -> int:
        if s not in shared_idx:
            shared_idx[s] = len(shared)
            shared.append(s)
        return shared_idx[s]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        wb_sheets = []
        rels = []
        for idx, (sname, rows) in enumerate(sheets, start=1):
            wb_sheets.append(f'<sheet name="{escape(sname)}" sheetId="{idx}" r:id="rId{idx}"/>')
            rels.append(
                f'<Relationship Id="rId{idx}" '
                f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{idx}.xml"/>'
            )
            row_xml = []
            for r_i, row in enumerate(rows, start=1):
                cells_xml = []
                for c_i, val in enumerate(row, start=1):
                    col = ""
                    n = c_i
                    while n > 0:
                        n, rem = divmod(n - 1, 26)
                        col = chr(65 + rem) + col
                    ref = f"{col}{r_i}"
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        cells_xml.append(f'<c r="{ref}"><v>{val}</v></c>')
                    elif isinstance(val, bool):
                        cells_xml.append(f'<c r="{ref}" t="b"><v>{1 if val else 0}</v></c>')
                    elif isinstance(val, str) and val.startswith("INLINE:"):
                        cells_xml.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(val[7:])}</t></is></c>')
                    elif isinstance(val, str) and val != "":
                        cells_xml.append(f'<c r="{ref}" t="s"><v>{intern(val)}</v></c>')
                row_xml.append(f'<row r="{r_i}">{"".join(cells_xml)}</row>')
            merges_xml = ""
            if merges_by_sheet and idx in merges_by_sheet:
                m_items = "".join(f'<mergeCell ref="{m}"/>' for m in merges_by_sheet[idx])
                merges_xml = f'<mergeCells count="{len(merges_by_sheet[idx])}">{m_items}</mergeCells>'
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    f'<sheetData>{"".join(row_xml)}</sheetData>{merges_xml}</worksheet>'
                ).encode("utf-8"),
            )
        zf.writestr(
            "xl/workbook.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                f'<sheets>{"".join(wb_sheets)}</sheets></workbook>'
            ).encode("utf-8"),
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'{"".join(rels)}</Relationships>'
            ).encode("utf-8"),
        )
        si_xml = "".join(f"<si><t>{escape(s)}</t></si>" for s in shared)
        zf.writestr(
            "xl/sharedStrings.xml",
            f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{si_xml}</sst>'.encode("utf-8"),
        )
    return buf.getvalue()


def test_pdf_parser_cjk_pagination_scanned_encryption_and_size_caps():
    import io
    import pytest
    from pypdf import PdfWriter
    from miaoqia.sdk.normalize import (
        MAX_ATTACHMENT_BYTES,
        MAX_PDF_PAGES,
        PDF_PIPELINE,
        parse_pdf_to_document,
        pdf_to_document,
    )

    # 1. Real multi-page CJK PDF -> schema-valid with 1-based page numbers
    pdf_bytes = _make_cjk_pdf([
        ["合肥市智慧水务项目中标结果公告", "采购人：合肥市水务局"],
        ["中标人：安徽建设工程有限公司", "中标金额：450万元"],
    ])
    doc_raw, warns = parse_pdf_to_document(pdf_bytes, SNP, source_url="https://example.invalid/a.pdf")
    VALIDATOR.validate(doc_raw)
    assert doc_raw["media_type"] == "application_pdf"
    assert doc_raw["pipeline_version"] == PDF_PIPELINE
    assert warns == []
    assert [b["page"] for b in doc_raw["blocks"]] == [1, 1, 2, 2]
    d = Document(doc_raw)
    assert d.find_labeled(["中标人"]).text == "安徽建设工程有限公司"
    assert pdf_to_document(pdf_bytes, SNP)["media_type"] == "application_pdf"

    # 2. Scanned / image-only blank PDF (<20 visible chars) emits SCANNED_PDF_NO_TEXT warning
    scanned_bytes = _make_cjk_pdf([["   "], [""]])
    sdoc, swarns = parse_pdf_to_document(scanned_bytes, SNP)
    VALIDATOR.validate(sdoc)
    assert [w["code"] for w in swarns] == ["SCANNED_PDF_NO_TEXT"]

    # 3. >50 pages truncated cleanly with PDF_PAGE_LIMIT_TRUNCATED
    many_pages = [[f"第{i}页正文内容，满足至少二十个可见字符要求{i:03d}"] for i in range(1, MAX_PDF_PAGES + 5)]
    trunc_bytes = _make_cjk_pdf(many_pages)
    tdoc, twarns = parse_pdf_to_document(trunc_bytes, SNP)
    VALIDATOR.validate(tdoc)
    assert any(w["code"] == "PDF_PAGE_LIMIT_TRUNCATED" for w in twarns)
    assert max(b["page"] for b in tdoc["blocks"]) == MAX_PDF_PAGES

    # 4. User-password encrypted PDF raises ValueError
    pw_writer = PdfWriter()
    pw_writer.add_blank_page(width=200, height=200)
    pw_writer.encrypt("secret")
    pw_buf = io.BytesIO()
    pw_writer.write(pw_buf)
    with pytest.raises(ValueError, match="已加密"):
        parse_pdf_to_document(pw_buf.getvalue(), SNP)

    # 5. Size cap >20 MB rejected cleanly
    with pytest.raises(ValueError, match="上限"):
        parse_pdf_to_document(b"%PDF-1.4\n" + b"0" * (MAX_ATTACHMENT_BYTES + 1), SNP)


def test_xlsx_parser_merges_limits_xxe_traversal_and_format_detection():
    import io
    import zipfile
    import pytest
    from miaoqia.sdk.normalize import (
        DOCX_MEDIA_TYPE,
        PDF_MEDIA_TYPE,
        XLSX_MEDIA_TYPE,
        XLSX_PIPELINE,
        detect_document_format,
        parse_xlsx_to_document,
        xlsx_to_document,
    )

    xlsx_bytes = _make_xlsx(
        [
            (
                "中标明细",
                [
                    ["项目信息", "", "金额(万元)"],
                    ["采购人", "杭州市水务局", ""],
                    ["中标人", "INLINE:杭州建设有限公司", 380],
                ],
            ),
            ("空工作表", []),
        ],
        merges_by_sheet={1: ["A1:B1"]},
    )
    xdoc, xwarns = parse_xlsx_to_document(xlsx_bytes, SNP)
    VALIDATOR.validate(xdoc)
    assert xdoc["pipeline_version"] == XLSX_PIPELINE
    assert xdoc["media_type"] == "office_document"
    assert xwarns == []
    # Empty sheet skipped -> only 1 heading + 1 table
    assert [b["kind"] for b in xdoc["blocks"]] == ["heading", "table"]
    assert xdoc["blocks"][0]["text"] == "中标明细"
    d = Document(xdoc)
    assert d.find_labeled(["采购人"]).text == "杭州市水务局"
    assert d.find_labeled(["中标人"]).text == "杭州建设有限公司"
    assert xlsx_to_document(xlsx_bytes, SNP)["blocks"] == xdoc["blocks"]

    # Row/Col truncation (>30 cols) emits XLSX_LIMIT_TRUNCATED
    wide_bytes = _make_xlsx([("宽表", [[f"C{i}" for i in range(1, 35)]])])
    wdoc, wwarns = parse_xlsx_to_document(wide_bytes, SNP)
    VALIDATOR.validate(wdoc)
    assert any(w["code"] == "XLSX_LIMIT_TRUNCATED" for w in wwarns)
    assert len(wdoc["blocks"][1]["rows"][0]) == 30

    # Path traversal in workbook.xml.rels rejected
    trav_buf = io.BytesIO()
    with zipfile.ZipFile(trav_buf, "w") as zf:
        zf.writestr("xl/workbook.xml", '<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S1" r:id="r1"/></sheets></workbook>')
        zf.writestr("xl/_rels/workbook.xml.rels", '<Relationships><Relationship Id="r1" Target="../etc/passwd"/></Relationships>')
    with pytest.raises(ValueError, match="越界"):
        parse_xlsx_to_document(trav_buf.getvalue(), SNP)

    # Zip entry count >500 rejected
    many_buf = io.BytesIO()
    with zipfile.ZipFile(many_buf, "w") as zf:
        for i in range(505):
            zf.writestr(f"xl/dummy/{i}.txt", b"x")
    with pytest.raises(ValueError, match="条目数超出上限"):
        parse_xlsx_to_document(many_buf.getvalue(), SNP)

    # Format detection: explicit MIME, octet-stream magic, OLE2 legacy rejected cleanly
    assert detect_document_format(PDF_MEDIA_TYPE, "x.bin", b"") == "pdf"
    assert detect_document_format("application/octet-stream", "a.bin", b"%PDF-1.7\n...") == "pdf"
    assert detect_document_format("application/octet-stream", "a.bin", xlsx_bytes) == "xlsx"
    assert detect_document_format("application/octet-stream", "a.docx", _make_docx('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>')) == "docx"
    assert detect_document_format(DOCX_MEDIA_TYPE, None, b"") == "docx"
    assert detect_document_format(XLSX_MEDIA_TYPE, None, b"") == "xlsx"
    assert detect_document_format("application/octet-stream", "old.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64) is None


def test_m42_double_escaped_structural_html_unwrapped_without_breaking_inline_text():
    from miaoqia.sdk.normalize import clean_project_code_surface, maybe_unescape_embedded_html, strip_html_tags

    escaped = (
        "&lt;meta charset=\"utf-8\"&gt;&lt;table&gt;&lt;tr&gt;"
        "&lt;td&gt;项目编号：&lt;span style=\"font-weight: normal;\"&gt;BACG2026000413&lt;/span&gt;&lt;/td&gt;"
        "&lt;td&gt;采购人：&lt;span&gt;深圳市宝安区空海医院&lt;/span&gt;&lt;/td&gt;"
        "&lt;/tr&gt;&lt;/table&gt;"
    )
    unwrapped = maybe_unescape_embedded_html(escaped)
    assert "<table" in unwrapped and "<span" in unwrapped
    doc = _norm(f"<div>{escaped}</div>")
    table = next(b for b in doc.blocks if b["kind"] == "table")
    assert table["rows"][0][0]["text"] == "项目编号：BACG2026000413"
    assert table["rows"][0][1]["text"] == "采购人：深圳市宝安区空海医院"
    assert "<span" not in json.dumps(doc.data, ensure_ascii=False)

    # Single literal inline <b> tag stays untouched; numeric inequalities preserved
    assert maybe_unescape_embedded_html("<p>&lt;b&gt;作为文本&lt;/b&gt;</p>") == "<p>&lt;b&gt;作为文本&lt;/b&gt;</p>"
    assert strip_html_tags("预算<50万元且<span style='x'>合格</span>") == "预算<50万元且合格"
    assert clean_project_code_surface('<span style="font-weight: normal;">BACG2026000413</span></span>') == "BACG2026000413"
    assert clean_project_code_surface("<4290062026-SZ0085002001>") == "4290062026-SZ0085002001"
