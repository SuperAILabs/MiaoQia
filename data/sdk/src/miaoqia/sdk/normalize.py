"""Production HTML normalizer (doc.html@1.0.0): decodes HTML bytes and converts HTML to NormalizedDocument.

Preserves contracts/schemas/evidence/normalized-document.schema.json invariants:
- Converts <br> into line breaks inside paragraphs/blocks and table cells (never collapses adjacent labels).
- Preserves inline/mixed content across <div>, <section>, <article>, <main>, <span>, <dl>/<dt>/<dd>, <pre>, etc.
- Recurses through inline wrappers around block elements (e.g. <div><span><table>...</table></span></div>).
- Unwraps layout/wrapper tables containing nested <table> elements so inner data tables stay proper table blocks.
- Keeps legacy doc.html-dev@0.1.0 in miaoqia.sdk.testing untouched for frozen reviewed corpus reproducibility.
"""
from __future__ import annotations

import io
import re
import zipfile
import zlib
from collections.abc import Iterable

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


def _cell_text(td) -> str:
    buf: list[str] = []
    _collect_text(td, buf, preserve_block_breaks=True)
    return _clean_multiline("".join(buf))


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

    def emit_lines(raw_text: str, kind: str) -> None:
        for line in re.split(r"\n+", raw_text):
            cleaned = _HSPACE.sub(" ", line).strip()
            if cleaned:
                add({"kind": kind, "text": cleaned})

    def walk_table(table_el) -> None:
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
                        walk_container(td, "paragraph")
            plain_chunk.clear()

        for tr in trs:
            if tr.xpath(".//table"):
                flush_chunk()
                for td in tr.xpath("./td|./th"):
                    walk_container(td, "paragraph")
            else:
                plain_chunk.append(tr)
        flush_chunk()

    def walk_container(el, default_kind: str) -> None:
        tag = _tag_name(el)
        item_kind = "list_item" if tag == "li" else default_kind
        buf: list[str] = []

        def flush() -> None:
            if not buf:
                return
            emit_lines("".join(buf), item_kind)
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
                walk(child, item_kind)
                if child.tail:
                    buf.append(child.tail)
            else:
                _collect_text(child, buf)
                if child.tail:
                    buf.append(child.tail)
        flush()

    def walk(el, default_kind: str = "paragraph") -> None:
        tag = _tag_name(el)
        if not tag or tag in SKIP_TAGS or tag == "hr":
            return
        if tag in HEADING_TAGS:
            buf: list[str] = []
            _collect_text(el, buf)
            t = _clean_inline("".join(buf))
            if t:
                add({"kind": "heading", "level": HEADING_TAGS[tag], "text": t})
            return
        if tag == "table":
            walk_table(el)
            return
        walk_container(el, default_kind)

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
    pipeline_version: str = "doc.pdf@1.0.0",
) -> dict:
    """Convert extracted PDF page texts into line-split blocks (avoiding giant single-page blocks)."""
    doc: dict = {
        "snapshot_ref": snapshot_ref,
        "pipeline_version": pipeline_version,
        "media_type": "application_pdf",
        "blocks": [],
    }
    if source_url:
        doc["source_url"] = source_url
    blocks = doc["blocks"]
    for page_text in pages:
        for line in re.split(r"\r?\n+", page_text or ""):
            cleaned = _HSPACE.sub(" ", line).strip()
            if cleaned:
                blocks.append({"index": len(blocks), "kind": "paragraph", "text": cleaned})
    return doc


def pdf_to_document(
    raw: bytes,
    snapshot_ref: str,
    source_url: str | None = None,
    pipeline_version: str = "doc.pdf@1.0.0",
) -> dict:
    """Normalize PDF bytes using optional pypdf when installed; raises ValueError otherwise."""
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ValueError("不支持的媒体类型：application/pdf（PDF 需提供经复核的规范化表示或安装 pypdf）") from exc
    try:
        reader = PdfReader(io.BytesIO(raw))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"PDF 解析失败：{type(exc).__name__}") from exc
    return pdf_text_to_document(pages, snapshot_ref, source_url=source_url, pipeline_version=pipeline_version)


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


def docx_to_document(
    raw: bytes,
    snapshot_ref: str,
    source_url: str | None = None,
    pipeline_version: str = "doc.docx@1.0.0",
) -> dict:
    """Convert DOCX bytes into a schema-valid NormalizedDocument (XXE- and zip-bomb-safe)."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            try:
                info = zf.getinfo("word/document.xml")
            except KeyError as exc:
                raise ValueError("DOCX 缺少 word/document.xml") from exc
            if info.file_size > _MAX_DOCX_XML_BYTES:
                raise ValueError("DOCX 正文 XML 超出大小上限")
            with zf.open(info) as fp:
                xml_bytes = fp.read(_MAX_DOCX_XML_BYTES + 1)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, RuntimeError) as exc:
        raise ValueError(f"无效或损坏的 DOCX 压缩包：{type(exc).__name__}") from exc
    if len(xml_bytes) > _MAX_DOCX_XML_BYTES:
        raise ValueError("DOCX 正文 XML 超出大小上限")
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        root = etree.fromstring(xml_bytes, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"DOCX XML 解析失败：{exc}") from exc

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
        return doc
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
    return doc
