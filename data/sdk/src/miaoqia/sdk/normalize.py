"""Production HTML normalizer (doc.html@1.0.0): decodes HTML bytes and converts HTML to NormalizedDocument.

Preserves contracts/schemas/evidence/normalized-document.schema.json invariants:
- Converts <br> into line breaks inside paragraphs/blocks and table cells (never collapses adjacent labels).
- Preserves inline/mixed content across <div>, <section>, <article>, <main>, <span>, <dl>/<dt>/<dd>, <pre>, etc.
- Recurses through inline wrappers around block elements (e.g. <div><span><table>...</table></span></div>).
- Unwraps layout/wrapper tables containing nested <table> elements so inner data tables stay proper table blocks.
- Keeps legacy doc.html-dev@0.1.0 in miaoqia.sdk.testing untouched for frozen reviewed corpus reproducibility.
"""
from __future__ import annotations

from html import unescape as _html_unescape
import io
import posixpath
import re
import zipfile
import zlib
from collections.abc import Iterable
from typing import Literal

from lxml import etree
from lxml import html as lxml_html

HEADING_TAGS: dict[str, int] = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
SKIP_TAGS = frozenset({"script", "style", "noscript", "head", "nav", "footer", "template", "svg", "iframe"})
BLOCK_TAGS = frozenset({
    "html", "body", "main", "section", "article", "aside", "header",
    "div", "p", "blockquote", "pre", "ul", "ol", "li", "dl", "dt", "dd",
    "figure", "figcaption", "fieldset", "form", "address", "details", "summary",
    "hr", "table", "h1", "h2", "h3", "h4", "h5", "h6",
})
CELL_BREAK_TAGS = frozenset({"p", "div", "li", "tr", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6"})

_HSPACE = re.compile(r"[ \t\r\f\v\u00a0]+")
_XML_DECL = re.compile(r"^\s*<\?xml[^>]*\?>\s*", re.I)
STRICT_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9]*(?:\s[^<>]{0,200})?/?>")
_EMBEDDED_STRUCTURAL_HTML_RE = re.compile(
    r"</?(?:meta|table|tbody|thead|tr|td|th|div|p|span|style|br|html|body|section|article|ul|ol|li|h[1-6])(?:\s[^<>]{0,200})?/?>",
    re.IGNORECASE,
)
_ESCAPED_STRUCTURAL_HTML_RE = re.compile(
    r"(?:&lt;|&#0*60;|&#x0*3c;)/?(?:meta|table|tbody|thead|tr|td|th|div|p|span|style|br|html|body|section|article|ul|ol|li|h[1-6])(?:\s[^&<>]{0,200})?(?:&gt;|&#0*62;|&#x0*3e;)",
    re.IGNORECASE,
)
_META_CHARSET = re.compile(rb'<meta[^>]+charset\s*=\s*["\']?\s*([A-Za-z0-9._-]+)', re.I)
_ANY_CHARSET = re.compile(rb'charset\s*=\s*["\']?\s*([A-Za-z0-9._-]+)', re.I)
_BLOCK_DESCENDANT_XPATH = etree.XPath(
    ".//*[" + " or ".join(f"local-name()='{t}'" for t in sorted(BLOCK_TAGS - {"html", "body"})) + "]"
)
_MAX_SPAN = 100


def decode_html_bytes(raw: bytes) -> str:
    """Decode raw HTML bytes: strict UTF-8 (stripping BOM), then sniffed charset / gb18030, then UTF-8 replace."""
    if not raw:
        return ""
    try:
        if raw.startswith(b"\xef\xbb\xbf"):
            return raw.decode("utf-8-sig")
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    head = raw[:4096]
    candidates: list[str] = []
    match = _META_CHARSET.search(head) or _ANY_CHARSET.search(head)
    if match:
        declared = match.group(1).decode("ascii", errors="ignore").strip().lower()
        if declared in ("gb2312", "gbk", "gb_2312", "gb_2312-80", "csgb2312", "cp936", "x-gbk"):
            candidates.append("gb18030")
        elif declared:
            candidates.append(declared)
    if "gb18030" not in candidates:
        candidates.append("gb18030")

    for enc in candidates:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _tag_name(el) -> str:
    return el.tag.lower() if isinstance(el.tag, str) else ""


def _collect_text(el, out: list[str], *, preserve_block_breaks: bool = False) -> None:
    tag = _tag_name(el)
    if not tag or tag in SKIP_TAGS:
        return
    if tag == "br":
        out.append("\n")
        return
    if el.text:
        out.append(el.text)
    for child in el:
        ctag = _tag_name(child)
        if preserve_block_breaks and ctag in CELL_BREAK_TAGS:
            if out and not out[-1].endswith("\n"):
                out.append("\n")
        _collect_text(child, out, preserve_block_breaks=preserve_block_breaks)
        if preserve_block_breaks and ctag in CELL_BREAK_TAGS:
            if out and not out[-1].endswith("\n"):
                out.append("\n")
        if child.tail:
            out.append(child.tail)


def _clean_multiline(raw: str) -> str:
    lines = [_HSPACE.sub(" ", line).strip() for line in raw.split("\n")]
    return "\n".join(line for line in lines if line)


def _clean_inline(raw: str) -> str:
    return _HSPACE.sub(" ", raw.replace("\n", " ")).strip()


def maybe_unescape_embedded_html(text: str) -> str:
    """Decode HTML-entity-escaped structural HTML payloads (preserving single literal inline tags)."""
    if not text or "&" not in text:
        return text
    if not _ESCAPED_STRUCTURAL_HTML_RE.search(text):
        return text
    cur = text
    for _ in range(2):
        nxt = _html_unescape(cur)
        if nxt == cur or not _EMBEDDED_STRUCTURAL_HTML_RE.search(nxt):
            break
        cur = nxt
    return cur


def strip_html_tags(text: str) -> str:
    """Strip strict HTML tags while preserving numeric inequalities like '<50万元'."""
    if not text or "<" not in text:
        return text
    return STRICT_HTML_TAG_RE.sub("", text)


def clean_project_code_surface(text: str) -> str:
    """Strip residual HTML tags and paired outer angle brackets from project_code strings."""
    cleaned = strip_html_tags(text or "").strip()
    while len(cleaned) >= 6 and (
        (cleaned.startswith("<") and cleaned.endswith(">"))
        or (cleaned.startswith("＜") and cleaned.endswith("＞"))
    ):
        inner = cleaned[1:-1].strip()
        if not inner:
            break
        cleaned = inner
    return " ".join(cleaned.split())


def _cell_text(td, *, _depth: int = 0) -> str:
    buf: list[str] = []
    _collect_text(td, buf, preserve_block_breaks=True)
    raw = "".join(buf)
    if _depth < 2 and "<" in raw and _EMBEDDED_STRUCTURAL_HTML_RE.search(raw):
        try:
            frag = lxml_html.fromstring(f"<div>{raw}</div>".encode("utf-8"), parser=lxml_html.HTMLParser(encoding="utf-8"))
            frag_buf: list[str] = []
            _collect_text(frag, frag_buf, preserve_block_breaks=True)
            return _clean_multiline("".join(frag_buf))
        except (etree.ParserError, etree.XMLSyntaxError, ValueError):
            pass
    return _clean_multiline(raw)


def _span(td, attr: str, limit: int) -> int:
    v = (td.get(attr) or "").strip()
    if v.isdigit():
        n = int(v)
        if n > 1:
            return min(n, limit)
    return 1


def _table_grid_from_rows(trs: list) -> list[list[dict]]:
    """Expand rowspan / colspan into a complete rectangular grid matching normalized-document.schema.json."""
    if not trs:
        return []
    grid: dict[tuple[int, int], dict] = {}
    total_rows = len(trs)
    for r, tr in enumerate(trs):
        c = 0
        for td in tr.xpath("./td|./th"):
            while (r, c) in grid:
                c += 1
            rs = _span(td, "rowspan", max(1, total_rows - r))
            cs = _span(td, "colspan", _MAX_SPAN)
            max_cs = 1
            while max_cs < cs and (r, c + max_cs) not in grid:
                max_cs += 1
            cs = max_cs
            max_rs = 1
            while max_rs < rs and all((r + max_rs, c + dc) not in grid for dc in range(cs)):
                max_rs += 1
            rs = max_rs
            cell: dict = {"text": _cell_text(td)}
            if _tag_name(td) == "th":
                cell["header"] = True
            if rs > 1:
                cell["row_span"] = rs
            if cs > 1:
                cell["col_span"] = cs
            grid[(r, c)] = cell
            for dr in range(rs):
                for dc in range(cs):
                    if (dr, dc) != (0, 0):
                        grid[(r + dr, c + dc)] = {"text": "", "covered_by": {"row": r, "col": c}}
            c += cs
    if not grid:
        return []
    nrows = max(r for r, _ in grid) + 1
    ncols = max(c for _, c in grid) + 1
    return [[grid.get((r, c), {"text": ""}) for c in range(ncols)] for r in range(nrows)]


def _direct_rows(table) -> list:
    return table.xpath("./tr|./thead/tr|./tbody/tr|./tfoot/tr")


def _has_block_descendant(el) -> bool:
    return bool(_BLOCK_DESCENDANT_XPATH(el))


def html_to_document(
    html: str,
    snapshot_ref: str,
    source_url: str | None = None,
    pipeline_version: str = "doc.html@1.0.0",
) -> dict:
    """Convert an HTML string into a schema-valid NormalizedDocument dict."""
    doc: dict = {
        "snapshot_ref": snapshot_ref,
        "pipeline_version": pipeline_version,
        "media_type": "text_html",
        "blocks": [],
    }
    if source_url:
        doc["source_url"] = source_url
    if not html or not html.strip():
        return doc

    cleaned_html = _XML_DECL.sub("", html)
    if not cleaned_html.strip():
        return doc

    try:
        parser = lxml_html.HTMLParser(encoding="utf-8")
        root = lxml_html.fromstring(cleaned_html.encode("utf-8"), parser=parser)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError):
        return doc

    blocks: list[dict] = doc["blocks"]

    def add(block: dict) -> None:
        block["index"] = len(blocks)
        blocks.append(block)

    def emit_lines(raw_text: str, kind: str, *, _depth: int = 0) -> None:
        if _depth < 2 and kind != "pre" and "<" in raw_text and _EMBEDDED_STRUCTURAL_HTML_RE.search(raw_text):
            try:
                frag = lxml_html.fromstring(
                    f"<div>{raw_text}</div>".encode("utf-8"),
                    parser=lxml_html.HTMLParser(encoding="utf-8"),
                )
                walk(frag, kind, _depth=_depth + 1)
                return
            except (etree.ParserError, etree.XMLSyntaxError, ValueError):
                pass
        for line in re.split(r"\n+", raw_text):
            cleaned = _HSPACE.sub(" ", line).strip()
            if cleaned:
                add({"kind": kind, "text": cleaned})

    def walk_table(table_el, *, _depth: int = 0) -> None:
        trs = _direct_rows(table_el)
        if not trs:
            return
        if not table_el.xpath(".//table"):
            rows = _table_grid_from_rows(trs)
            if rows:
                add({"kind": "table", "rows": rows})
            return

        # Outer layout/wrapper table containing nested <table> elements:
        # keep contiguous multi-column non-nested rows as table blocks, and unwrap
        # nested-table rows / single-cell wrapper rows in document order.
        plain_chunk: list = []

        def flush_chunk() -> None:
            if not plain_chunk:
                return
            max_cells = max((len(tr.xpath("./td|./th")) for tr in plain_chunk), default=0)
            if max_cells >= 2:
                rows = _table_grid_from_rows(plain_chunk)
                if rows:
                    add({"kind": "table", "rows": rows})
            else:
                for tr in plain_chunk:
                    for td in tr.xpath("./td|./th"):
                        walk_container(td, "paragraph", _depth=_depth)
            plain_chunk.clear()

        for tr in trs:
            if tr.xpath(".//table"):
                flush_chunk()
                for td in tr.xpath("./td|./th"):
                    walk_container(td, "paragraph", _depth=_depth)
            else:
                plain_chunk.append(tr)
        flush_chunk()

    def walk_container(el, default_kind: str, *, _depth: int = 0) -> None:
        tag = _tag_name(el)
        item_kind = "list_item" if tag == "li" else default_kind
        buf: list[str] = []

        def flush() -> None:
            if not buf:
                return
            emit_lines("".join(buf), item_kind, _depth=_depth)
            buf.clear()

        if el.text:
            buf.append(el.text)
        for child in el:
            ctag = _tag_name(child)
            if not ctag or ctag in SKIP_TAGS:
                if child.tail:
                    buf.append(child.tail)
                continue
            if ctag == "br":
                buf.append("\n")
                if child.tail:
                    buf.append(child.tail)
                continue
            if ctag in BLOCK_TAGS or _has_block_descendant(child):
                flush()
                walk(child, item_kind, _depth=_depth)
                if child.tail:
                    buf.append(child.tail)
            else:
                _collect_text(child, buf)
                if child.tail:
                    buf.append(child.tail)
        flush()

    def walk(el, default_kind: str = "paragraph", *, _depth: int = 0) -> None:
        tag = _tag_name(el)
        if not tag or tag in SKIP_TAGS or tag == "hr":
            return
        if tag in HEADING_TAGS:
            buf: list[str] = []
            _collect_text(el, buf)
            raw_h = "".join(buf)
            if "<" in raw_h and _EMBEDDED_STRUCTURAL_HTML_RE.search(raw_h):
                raw_h = strip_html_tags(raw_h)
            t = _clean_inline(raw_h)
            if t:
                add({"kind": "heading", "level": HEADING_TAGS[tag], "text": t})
            return
        if tag == "table":
            walk_table(el, _depth=_depth)
            return
        walk_container(el, default_kind, _depth=_depth)

    body = root.find("body")
    walk(body if body is not None else root)

    title = root.findtext(".//title")
    if title and title.strip():
        doc["title"] = title.strip()
    return doc


_DOCX_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_DOCX_W = f"{{{_DOCX_NS}}}"
_MAX_DOCX_XML_BYTES = 20 * 1024 * 1024
_DOCX_HEADING_RE = re.compile(r"(?:heading|标题)\s*([1-6])", re.I)

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 50
MIN_PDF_VISIBLE_CHARS = 20
MAX_ZIP_ENTRIES = 500
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_ZIP_MEMBER_XML_BYTES = 20 * 1024 * 1024
MAX_ZIP_COMPRESSION_RATIO = 100.0
_ZIP_RATIO_CHECK_THRESHOLD = 1024 * 1024
MAX_XLSX_SHEETS = 10
MAX_XLSX_ROWS_PER_SHEET = 500
MAX_XLSX_COLS = 30
MAX_XLSX_SHARED_STRINGS = 100_000

PDF_MEDIA_TYPE = "application/pdf"
DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PDF_PIPELINE = "doc.pdf@1.0.0"
DOCX_PIPELINE = "doc.docx@1.0.0"
XLSX_PIPELINE = "doc.xlsx@1.0.0"
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_CELL_REF_RE = re.compile(r"^([A-Za-z]{1,4})(\d{1,7})$")


def plain_text_to_document(
    text: str,
    snapshot_ref: str,
    source_url: str | None = None,
    pipeline_version: str = "doc.text@1.0.0",
) -> dict:
    """Convert plain text into a schema-valid NormalizedDocument (one block per non-empty line)."""
    doc: dict = {
        "snapshot_ref": snapshot_ref,
        "pipeline_version": pipeline_version,
        "media_type": "plain_text",
        "blocks": [],
    }
    if source_url:
        doc["source_url"] = source_url
    blocks = doc["blocks"]
    for line in re.split(r"\r?\n+", text or ""):
        cleaned = _HSPACE.sub(" ", line).strip()
        if cleaned:
            blocks.append({"index": len(blocks), "kind": "paragraph", "text": cleaned})
    return doc


def pdf_text_to_document(
    pages: Iterable[str],
    snapshot_ref: str,
    source_url: str | None = None,
    pipeline_version: str = PDF_PIPELINE,
) -> dict:
    """Convert extracted PDF page texts into line-split blocks with 1-based page metadata."""
    doc: dict = {
        "snapshot_ref": snapshot_ref,
        "pipeline_version": pipeline_version,
        "media_type": "application_pdf",
        "blocks": [],
    }
    if source_url:
        doc["source_url"] = source_url
    blocks = doc["blocks"]
    for page_idx, page_text in enumerate(pages, start=1):
        for line in re.split(r"\r?\n+", page_text or ""):
            cleaned = _HSPACE.sub(" ", line).strip()
            if cleaned:
                blocks.append({"index": len(blocks), "kind": "paragraph", "text": cleaned, "page": page_idx})
    return doc


def parse_pdf_to_document(
    raw: bytes,
    snapshot_ref: str,
    *,
    source_url: str | None = None,
    pipeline_version: str = PDF_PIPELINE,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
    max_pages: int = MAX_PDF_PAGES,
) -> tuple[dict, list[dict]]:
    """Parse PDF bytes with strict size/page bounds and zero OCR, returning (doc, warnings)."""
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise ValueError("PDF 输入必须为字节串")
    if len(raw) > max_bytes:
        raise ValueError(f"PDF 文件大小超出上限（{max_bytes} 字节）")
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("不支持的媒体类型：application/pdf（PDF 需提供经复核的规范化表示或安装 pypdf）") from exc

    warnings: list[dict] = []
    try:
        reader = PdfReader(io.BytesIO(bytes(raw)), strict=False)
        if reader.is_encrypted:
            try:
                decrypted = reader.decrypt("")
            except Exception as exc:  # noqa: BLE001
                raise ValueError("PDF 已加密，无法免密解析") from exc
            if not decrypted:
                raise ValueError("PDF 已加密，无法免密解析")
        total_pages = len(reader.pages)
        take_pages = min(total_pages, max_pages)
        def _extract_page_text(page) -> str:
            try:
                txt = page.extract_text(extraction_mode="layout") or ""
                if txt.strip():
                    return txt
            except (TypeError, ValueError, KeyError, IndexError):
                pass
            return page.extract_text() or ""

        pages = [_extract_page_text(reader.pages[i]) for i in range(take_pages)]
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"PDF 解析失败：{type(exc).__name__}") from exc

    if total_pages > max_pages:
        warnings.append({
            "code": "PDF_PAGE_LIMIT_TRUNCATED",
            "message": f"PDF 共 {total_pages} 页，已按上限 {max_pages} 页截断",
        })
    visible_chars = sum(len("".join(p.split())) for p in pages)
    if visible_chars < MIN_PDF_VISIBLE_CHARS:
        warnings.append({
            "code": "SCANNED_PDF_NO_TEXT",
            "message": "PDF 无有效可提取文本（疑似纯扫描件，当前未启用 OCR）",
        })
    doc = pdf_text_to_document(pages, snapshot_ref, source_url=source_url, pipeline_version=pipeline_version)
    return doc, warnings


def pdf_to_document(
    raw: bytes,
    snapshot_ref: str,
    source_url: str | None = None,
    pipeline_version: str = PDF_PIPELINE,
) -> dict:
    """Normalize PDF bytes into a schema-valid NormalizedDocument."""
    doc, _warnings = parse_pdf_to_document(
        raw,
        snapshot_ref,
        source_url=source_url,
        pipeline_version=pipeline_version,
    )
    return doc


def _check_zip_archive(zf: zipfile.ZipFile, *, label: str) -> None:
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise ValueError(f"{label} 压缩包条目数超出上限（>{MAX_ZIP_ENTRIES}）")
    total_declared = 0
    for info in infos:
        if info.file_size < 0:
            raise ValueError(f"{label} 压缩包条目大小无效")
        total_declared += info.file_size
        if total_declared > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
            raise ValueError(f"{label} 解压总大小超出上限")
        if info.file_size > _ZIP_RATIO_CHECK_THRESHOLD:
            csize = max(info.compress_size, 0)
            if csize == 0 or (info.file_size / csize) > MAX_ZIP_COMPRESSION_RATIO:
                raise ValueError(f"{label} 压缩比超出上限（疑似 zip bomb）")


def _open_safe_ooxml_zip(
    raw: bytes,
    *,
    label: str,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> zipfile.ZipFile:
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise ValueError(f"{label} 输入必须为字节串")
    if len(raw) > max_bytes:
        raise ValueError(f"{label} 文件大小超出上限（{max_bytes} 字节）")
    try:
        zf = zipfile.ZipFile(io.BytesIO(bytes(raw)))
        _check_zip_archive(zf, label=label)
        return zf
    except ValueError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, RuntimeError) as exc:
        raise ValueError(f"无效或损坏的 {label} 压缩包：{type(exc).__name__}") from exc


def _read_zip_member_bytes(
    zf: zipfile.ZipFile,
    member_name: str,
    *,
    label: str,
    max_member_bytes: int = MAX_ZIP_MEMBER_XML_BYTES,
    required: bool = True,
) -> bytes | None:
    if "\\" in member_name or member_name.startswith("/"):
        raise ValueError(f"{label} 成员路径非法：{member_name}")
    parts = [p for p in member_name.split("/") if p]
    if any(p == ".." for p in parts):
        raise ValueError(f"{label} 成员路径包含越界段：{member_name}")
    try:
        info = zf.getinfo(member_name)
    except KeyError as exc:
        if not required:
            return None
        raise ValueError(f"{label} 缺少 {member_name}") from exc
    if info.file_size > max_member_bytes:
        raise ValueError(f"{label} 正文 XML 超出大小上限")
    buf = bytearray()
    try:
        with zf.open(info) as fp:
            while True:
                chunk = fp.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > max_member_bytes:
                    raise ValueError(f"{label} 正文 XML 超出大小上限")
    except ValueError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, RuntimeError, EOFError) as exc:
        raise ValueError(f"无效或损坏的 {label} 压缩包：{type(exc).__name__}") from exc
    if len(buf) > _ZIP_RATIO_CHECK_THRESHOLD:
        csize = max(info.compress_size, 0)
        if csize == 0 or (len(buf) / csize) > MAX_ZIP_COMPRESSION_RATIO:
            raise ValueError(f"{label} 压缩比超出上限（疑似 zip bomb）")
    return bytes(buf)


def _parse_safe_xml(xml_bytes: bytes, *, label: str):
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, load_dtd=False)
        return etree.fromstring(xml_bytes, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"{label} XML 解析失败：{exc}") from exc


def _docx_paragraph_text(p_el) -> str:
    parts: list[str] = []
    for node in p_el.iter():
        tag = node.tag
        if tag == f"{_DOCX_W}t" and node.text:
            parts.append(node.text)
        elif tag in (f"{_DOCX_W}br", f"{_DOCX_W}cr"):
            parts.append("\n")
        elif tag == f"{_DOCX_W}tab":
            parts.append(" ")
    return _clean_multiline("".join(parts))


def _docx_heading_level(p_el) -> int | None:
    ppr = p_el.find(f"{_DOCX_W}pPr")
    if ppr is None:
        return None
    pstyle = ppr.find(f"{_DOCX_W}pStyle")
    if pstyle is not None:
        val = pstyle.get(f"{_DOCX_W}val", "")
        if m := _DOCX_HEADING_RE.search(val):
            return int(m.group(1))
    outline = ppr.find(f"{_DOCX_W}outlineLvl")
    if outline is not None:
        val = (outline.get(f"{_DOCX_W}val") or "").strip()
        if val.isdigit() and 0 <= int(val) <= 5:
            return int(val) + 1
    return None


def _docx_table_grid(tbl_el) -> list[list[dict]]:
    trs = tbl_el.findall(f"{_DOCX_W}tr")
    if not trs:
        return []
    grid: dict[tuple[int, int], dict] = {}
    active_vmerge: dict[int, tuple[int, int]] = {}
    for r, tr in enumerate(trs):
        c = 0
        next_active: dict[int, tuple[int, int]] = {}
        for tc in tr.findall(f"{_DOCX_W}tc"):
            tc_pr = tc.find(f"{_DOCX_W}tcPr")
            cs = 1
            vmerge_state: str | None = None
            if tc_pr is not None:
                gs = tc_pr.find(f"{_DOCX_W}gridSpan")
                if gs is not None:
                    raw_cs = (gs.get(f"{_DOCX_W}val") or "").strip()
                    if raw_cs.isdigit() and int(raw_cs) > 1:
                        cs = min(int(raw_cs), _MAX_SPAN)
                vm = tc_pr.find(f"{_DOCX_W}vMerge")
                if vm is not None:
                    val = (vm.get(f"{_DOCX_W}val") or "").strip().lower()
                    vmerge_state = "restart" if val == "restart" else "continue"
            paras = [_docx_paragraph_text(p) for p in tc.findall(f"{_DOCX_W}p")]
            cell_text = "\n".join(p for p in paras if p)
            can_continue = False
            if vmerge_state == "continue" and c in active_vmerge:
                src_r, src_c = active_vmerge[c]
                origin = grid[(src_r, src_c)]
                if (
                    c == src_c
                    and cs == origin.get("col_span", 1)
                    and all(active_vmerge.get(c + dc) == (src_r, src_c) for dc in range(cs))
                ):
                    can_continue = True
            if can_continue:
                src_r, src_c = active_vmerge[c]
                origin = grid[(src_r, src_c)]
                origin["row_span"] = max(origin.get("row_span", 1), r - src_r + 1)
                for dc in range(cs):
                    grid[(r, c + dc)] = {"text": "", "covered_by": {"row": src_r, "col": src_c}}
                    next_active[c + dc] = (src_r, src_c)
            else:
                cell: dict = {"text": cell_text}
                if cs > 1:
                    cell["col_span"] = cs
                grid[(r, c)] = cell
                for dc in range(1, cs):
                    grid[(r, c + dc)] = {"text": "", "covered_by": {"row": r, "col": c}}
                if vmerge_state == "restart":
                    for dc in range(cs):
                        next_active[c + dc] = (r, c)
            c += cs
        active_vmerge = next_active
    if not grid:
        return []
    nrows = max(r for r, _ in grid) + 1
    ncols = max(c for _, c in grid) + 1
    return [[grid.get((r, c), {"text": ""}) for c in range(ncols)] for r in range(nrows)]


def parse_docx_to_document(
    raw: bytes,
    snapshot_ref: str,
    *,
    source_url: str | None = None,
    pipeline_version: str = DOCX_PIPELINE,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> tuple[dict, list[dict]]:
    """Convert DOCX bytes into a schema-valid (NormalizedDocument, warnings) with XXE & zip-bomb guards."""
    with _open_safe_ooxml_zip(raw, label="DOCX", max_bytes=max_bytes) as zf:
        xml_bytes = _read_zip_member_bytes(
            zf, "word/document.xml", label="DOCX", max_member_bytes=_MAX_DOCX_XML_BYTES, required=True,
        )
    assert xml_bytes is not None
    root = _parse_safe_xml(xml_bytes, label="DOCX")

    doc: dict = {
        "snapshot_ref": snapshot_ref,
        "pipeline_version": pipeline_version,
        "media_type": "office_document",
        "blocks": [],
    }
    if source_url:
        doc["source_url"] = source_url
    blocks = doc["blocks"]

    def add(block: dict) -> None:
        block["index"] = len(blocks)
        blocks.append(block)

    body = root.find(f"{_DOCX_W}body")
    if body is None:
        return doc, []
    for child in body:
        if child.tag == f"{_DOCX_W}p":
            text = _docx_paragraph_text(child)
            if not text:
                continue
            level = _docx_heading_level(child)
            if level is not None:
                add({"kind": "heading", "level": level, "text": _clean_inline(text)})
            else:
                for line in re.split(r"\n+", text):
                    cleaned = _HSPACE.sub(" ", line).strip()
                    if cleaned:
                        add({"kind": "paragraph", "text": cleaned})
        elif child.tag == f"{_DOCX_W}tbl":
            rows = _docx_table_grid(child)
            if rows:
                add({"kind": "table", "rows": rows})
    return doc, []


def docx_to_document(
    raw: bytes,
    snapshot_ref: str,
    source_url: str | None = None,
    pipeline_version: str = DOCX_PIPELINE,
) -> dict:
    """Convert DOCX bytes into a schema-valid NormalizedDocument (XXE- and zip-bomb-safe)."""
    doc, _warnings = parse_docx_to_document(
        raw, snapshot_ref, source_url=source_url, pipeline_version=pipeline_version,
    )
    return doc


def _local_tag(el) -> str:
    tag = el.tag
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _col_letters_to_idx(letters: str) -> int:
    col = 0
    for ch in letters.upper():
        col = col * 26 + (ord(ch) - ord("A") + 1)
    return col - 1


def _parse_cell_ref(ref: str) -> tuple[int, int] | None:
    m = _CELL_REF_RE.fullmatch(ref.strip())
    if m is None:
        return None
    row_num = int(m.group(2))
    col_idx = _col_letters_to_idx(m.group(1))
    if row_num < 1 or col_idx < 0:
        return None
    return row_num - 1, col_idx


def _normalize_xlsx_target(target: str) -> str:
    if "\\" in target or target.startswith("file:"):
        raise ValueError(f"XLSX 工作表路径非法：{target}")
    stripped = target.lstrip("/")
    joined = stripped if stripped.startswith("xl/") else f"xl/{stripped}"
    parts = [p for p in joined.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"XLSX 工作表路径包含越界段：{target}")
    return posixpath.normpath("/".join(parts))


def _xlsx_shared_strings(root) -> list[str]:
    strings: list[str] = []
    for si in root:
        if _local_tag(si) != "si":
            continue
        if len(strings) >= MAX_XLSX_SHARED_STRINGS:
            break
        text_parts = [node.text for node in si.iter() if _local_tag(node) == "t" and node.text]
        strings.append(_clean_multiline("".join(text_parts)))
    return strings


def _xlsx_sheet_entries(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    wb_bytes = _read_zip_member_bytes(zf, "xl/workbook.xml", label="XLSX", required=False)
    rels_bytes = _read_zip_member_bytes(zf, "xl/_rels/workbook.xml.rels", label="XLSX", required=False)
    rel_map: dict[str, str] = {}
    if rels_bytes is not None:
        rels_root = _parse_safe_xml(rels_bytes, label="XLSX")
        for rel in rels_root:
            if _local_tag(rel) != "Relationship":
                continue
            rid = rel.get("Id")
            target = rel.get("Target")
            if isinstance(rid, str) and isinstance(target, str) and rid and target:
                rel_map[rid] = _normalize_xlsx_target(target)
    entries: list[tuple[str, str]] = []
    if wb_bytes is not None:
        wb_root = _parse_safe_xml(wb_bytes, label="XLSX")
        for el in wb_root.iter():
            if _local_tag(el) != "sheet":
                continue
            name = (el.get("name") or "").strip() or f"Sheet{len(entries) + 1}"
            rid = None
            for k, v in el.attrib.items():
                if k == "r:id" or k.endswith("}id"):
                    rid = v
                    break
            target = rel_map.get(rid or "")
            if target and target in zf.namelist():
                entries.append((name, target))
    if entries:
        return entries
    fallback_paths = sorted(
        p for p in zf.namelist()
        if p.startswith("xl/worksheets/") and p.endswith(".xml")
    )
    return [(posixpath.splitext(posixpath.basename(p))[0], p) for p in fallback_paths]


def _xlsx_cell_value(cell_el, shared_strings: list[str]) -> str:
    ctype = (cell_el.get("t") or "").strip()
    if ctype == "inlineStr":
        parts = [node.text for node in cell_el.iter() if _local_tag(node) == "t" and node.text]
        return _clean_multiline("".join(parts))
    val_el = next((ch for ch in cell_el if _local_tag(ch) == "v"), None)
    raw_val = val_el.text if val_el is not None and val_el.text is not None else ""
    if ctype == "s":
        s_raw = raw_val.strip()
        if s_raw.isdigit():
            idx = int(s_raw)
            if 0 <= idx < len(shared_strings):
                return shared_strings[idx]
        return ""
    if ctype == "b":
        s_raw = raw_val.strip().lower()
        if s_raw in ("1", "true"):
            return "TRUE"
        if s_raw in ("0", "false"):
            return "FALSE"
        return _clean_inline(raw_val)
    return _clean_multiline(raw_val)


def _xlsx_sheet_table(
    sheet_root,
    shared_strings: list[str],
    *,
    max_rows: int = MAX_XLSX_ROWS_PER_SHEET,
    max_cols: int = MAX_XLSX_COLS,
) -> tuple[list[list[dict]], bool]:
    truncated = False
    raw_cells: dict[tuple[int, int], str] = {}
    merges: list[tuple[int, int, int, int]] = []
    seq_row = 0

    for child in sheet_root:
        ctag = _local_tag(child)
        if ctag == "sheetData":
            for row_el in child:
                if _local_tag(row_el) != "row":
                    continue
                r_attr = (row_el.get("r") or "").strip()
                row_idx = int(r_attr) - 1 if r_attr.isdigit() and int(r_attr) >= 1 else seq_row
                seq_row = max(seq_row + 1, row_idx + 1)
                if row_idx >= max_rows:
                    truncated = True
                    continue
                seq_col = 0
                for c_el in row_el:
                    if _local_tag(c_el) != "c":
                        continue
                    parsed = _parse_cell_ref(c_el.get("r") or "")
                    if parsed is not None:
                        c_row, c_col = parsed
                    else:
                        c_row, c_col = row_idx, seq_col
                    seq_col = max(seq_col + 1, c_col + 1)
                    if c_row >= max_rows or c_col >= max_cols:
                        truncated = True
                        continue
                    val = _xlsx_cell_value(c_el, shared_strings)
                    if val:
                        raw_cells[(c_row, c_col)] = val
        elif ctag == "mergeCells":
            for mc_el in child:
                if _local_tag(mc_el) != "mergeCell":
                    continue
                ref = (mc_el.get("ref") or "").strip()
                if ":" not in ref:
                    continue
                start_s, end_s = ref.split(":", 1)
                p1, p2 = _parse_cell_ref(start_s), _parse_cell_ref(end_s)
                if p1 is None or p2 is None:
                    continue
                r1, c1 = min(p1[0], p2[0]), min(p1[1], p2[1])
                r2, c2 = max(p1[0], p2[0]), max(p1[1], p2[1])
                if r1 >= max_rows or c1 >= max_cols:
                    continue
                r2_c = min(r2, max_rows - 1)
                c2_c = min(c2, max_cols - 1)
                if r2_c < r2 or c2_c < c2:
                    truncated = True
                if r2_c > r1 or c2_c > c1:
                    merges.append((r1, c1, r2_c, c2_c))

    if not raw_cells:
        return [], truncated

    max_r_seen = max(r for r, _ in raw_cells)
    max_c_seen = max(c for _, c in raw_cells)
    for r1, c1, r2, c2 in merges:
        if (r1, c1) in raw_cells:
            max_r_seen = max(max_r_seen, r2)
            max_c_seen = max(max_c_seen, c2)
    nrows = min(max_rows, max_r_seen + 1)
    ncols = min(max_cols, max_c_seen + 1)

    grid: dict[tuple[int, int], dict] = {}
    for (r, c), text in raw_cells.items():
        if r < nrows and c < ncols:
            grid[(r, c)] = {"text": text}

    for r1, c1, r2, c2 in merges:
        r2_eff, c2_eff = min(r2, nrows - 1), min(c2, ncols - 1)
        if r2_eff <= r1 and c2_eff <= c1:
            continue
        if any(
            (dr, dc) != (0, 0) and "covered_by" in grid.get((dr, dc), {})
            for dr in range(r1, r2_eff + 1)
            for dc in range(c1, c2_eff + 1)
        ):
            continue
        if any(
            (dr, dc) != (r1, c1) and grid.get((dr, dc), {}).get("text")
            for dr in range(r1, r2_eff + 1)
            for dc in range(c1, c2_eff + 1)
        ):
            continue
        origin = grid.setdefault((r1, c1), {"text": ""})
        rs = r2_eff - r1 + 1
        cs = c2_eff - c1 + 1
        if rs > 1:
            origin["row_span"] = rs
        if cs > 1:
            origin["col_span"] = cs
        for dr in range(r1, r2_eff + 1):
            for dc in range(c1, c2_eff + 1):
                if (dr, dc) != (r1, c1):
                    grid[(dr, dc)] = {"text": "", "covered_by": {"row": r1, "col": c1}}

    rows_out: list[list[dict]] = []
    has_row0_text = any(
        grid.get((0, c), {}).get("text") and "covered_by" not in grid.get((0, c), {})
        for c in range(ncols)
    )
    for r in range(nrows):
        line: list[dict] = []
        for c in range(ncols):
            cell = grid.get((r, c), {"text": ""})
            if r == 0 and has_row0_text and "covered_by" not in cell and cell.get("text"):
                cell = {**cell, "header": True}
            line.append(cell)
        rows_out.append(line)
    return rows_out, truncated


def parse_xlsx_to_document(
    raw: bytes,
    snapshot_ref: str,
    *,
    source_url: str | None = None,
    pipeline_version: str = XLSX_PIPELINE,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> tuple[dict, list[dict]]:
    """Parse XLSX bytes (stdlib zipfile + lxml) into a schema-valid (NormalizedDocument, warnings)."""
    warnings: list[dict] = []
    with _open_safe_ooxml_zip(raw, label="XLSX", max_bytes=max_bytes) as zf:
        ss_bytes = _read_zip_member_bytes(zf, "xl/sharedStrings.xml", label="XLSX", required=False)
        shared_strings = _xlsx_shared_strings(_parse_safe_xml(ss_bytes, label="XLSX")) if ss_bytes is not None else []
        sheets = _xlsx_sheet_entries(zf)
        if not sheets:
            raise ValueError("XLSX 缺少工作表")
        truncated = False
        if len(sheets) > MAX_XLSX_SHEETS:
            truncated = True
            sheets = sheets[:MAX_XLSX_SHEETS]
        sheet_xmls: list[tuple[str, bytes]] = []
        for name, target in sheets:
            xml_bytes = _read_zip_member_bytes(zf, target, label="XLSX", required=True)
            assert xml_bytes is not None
            sheet_xmls.append((name, xml_bytes))

    doc: dict = {
        "snapshot_ref": snapshot_ref,
        "pipeline_version": pipeline_version,
        "media_type": "office_document",
        "blocks": [],
    }
    if source_url:
        doc["source_url"] = source_url
    blocks = doc["blocks"]

    for name, xml_bytes in sheet_xmls:
        root = _parse_safe_xml(xml_bytes, label="XLSX")
        rows, sheet_truncated = _xlsx_sheet_table(root, shared_strings)
        truncated = truncated or sheet_truncated
        if not rows:
            continue
        blocks.append({"index": len(blocks), "kind": "heading", "level": 2, "text": name})
        blocks.append({"index": len(blocks), "kind": "table", "rows": rows})

    if truncated:
        warnings.append({
            "code": "XLSX_LIMIT_TRUNCATED",
            "message": f"XLSX 超出工作表/行列上限（{MAX_XLSX_SHEETS} 表 × {MAX_XLSX_ROWS_PER_SHEET} 行 × {MAX_XLSX_COLS} 列），已截断",
        })
    return doc, warnings


def xlsx_to_document(
    raw: bytes,
    snapshot_ref: str,
    source_url: str | None = None,
    pipeline_version: str = XLSX_PIPELINE,
) -> dict:
    """Convert XLSX bytes into a schema-valid NormalizedDocument (XXE- and zip-bomb-safe)."""
    doc, _warnings = parse_xlsx_to_document(
        raw, snapshot_ref, source_url=source_url, pipeline_version=pipeline_version,
    )
    return doc


def detect_document_format(
    media_type: str | None,
    filename: str | None,
    raw: bytes,
) -> Literal["pdf", "docx", "xlsx"] | None:
    """Detect supported rich-document format from MIME type, filename, and magic bytes."""
    mt = (media_type or "").split(";", 1)[0].strip().lower()
    fn = (filename or "").strip().lower()
    if mt == PDF_MEDIA_TYPE:
        return "pdf"
    if mt == DOCX_MEDIA_TYPE:
        return "docx"
    if mt == XLSX_MEDIA_TYPE:
        return "xlsx"
    if mt in ("text/html", "text/plain", "application/msword", "application/vnd.ms-excel"):
        return None
    if not isinstance(raw, (bytes, bytearray, memoryview)) or not raw:
        return None
    head = bytes(raw[:8])
    if head.startswith(_OLE2_MAGIC):
        return None
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"PK"):
        if fn.endswith(".docx"):
            return "docx"
        if fn.endswith(".xlsx"):
            return "xlsx"
        try:
            with zipfile.ZipFile(io.BytesIO(bytes(raw))) as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    return None
                names = {info.filename for info in infos}
        except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, RuntimeError):
            return None
        if "word/document.xml" in names:
            return "docx"
        if "xl/workbook.xml" in names:
            return "xlsx"
        return None
    if not mt:
        if fn.endswith(".pdf"):
            return "pdf"
        if fn.endswith(".docx"):
            return "docx"
        if fn.endswith(".xlsx"):
            return "xlsx"
    return None
