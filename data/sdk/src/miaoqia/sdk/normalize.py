"""Production HTML normalizer (doc.html@1.0.0): decodes HTML bytes and converts HTML to NormalizedDocument.

Preserves contracts/schemas/evidence/normalized-document.schema.json invariants:
- Converts <br> into line breaks inside paragraphs/blocks and table cells (never collapses adjacent labels).
- Preserves inline/mixed content across <div>, <section>, <article>, <main>, <span>, <dl>/<dt>/<dd>, <pre>, etc.
- Recurses through inline wrappers around block elements (e.g. <div><span><table>...</table></span></div>).
- Unwraps layout/wrapper tables containing nested <table> elements so inner data tables stay proper table blocks.
- Keeps legacy doc.html-dev@0.1.0 in miaoqia.sdk.testing untouched for frozen reviewed corpus reproducibility.
"""
from __future__ import annotations

import re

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
