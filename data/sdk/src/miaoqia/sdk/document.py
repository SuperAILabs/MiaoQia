"""规范化文档的只读访问：遍历文本单元、按标签查找取值，并给出精确定位。

文本单元是可被定位的最小文本：段落 / 标题 / 列表项各为一个单元，表格的每个单元格为一个单元。
字符区间以 Unicode 码点计，左闭右开，与 contracts/schemas/evidence/normalized-document.schema.json 一致。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterator

# 标签与取值之间的分隔：全角或半角冒号（不跨空白换行）
SEP = r"[ \t\u3000]*[：:][ \t\u3000]*"
_OPT_LABEL_NUM_RE = r"(?:(?:\d+(?:\.\d+)*|[一二三四五六七八九十]+)[、.．]|[（(][一二三四五六七八九十\d]+[）)]|[①-⑳])?"
_CROSS_BLOCK_LABEL_REJECT_RE = re.compile(
    rf"^\s*{_OPT_LABEL_NUM_RE}\s*(?:[一-龥]{{2,12}}(?:\s*[（(][一-龥]{{1,6}}[）)])?|[一-龥（）()A-Za-z]{{2,12}}(?=\s*[：:]\s*$))\s*[：:]"
)
_ATTACHMENT_DEFER_RE = re.compile(
    r"^(?:请?详?见(?:本?公告)?(?:附件|附表|招标文件|采购文件|清单|明细|后续文件|下文|如下附件)[：:。\s]*|请?(?:查看|参见|参阅)(?:本?公告)?(?:附件|附表)[：:。\s]*)$"
)


@dataclass(frozen=True)
class Span:
    """文档中的一段原文及其定位。"""

    text: str
    block: int
    char_start: int
    char_end: int
    row: int | None = None
    col: int | None = None
    block_end: int | None = None        # 跨多个连续块时的最后一个块

    def locator(self) -> dict:
        loc = {"block": self.block, "char_start": self.char_start, "char_end": self.char_end}
        if self.row is not None:
            loc.update(row=self.row, col=self.col)
        if self.block_end is not None:
            loc["block_end"] = self.block_end
        return loc


@dataclass(frozen=True)
class TextUnit:
    text: str
    block: int
    row: int | None = None
    col: int | None = None

    def span(self, start: int, end: int) -> Span:
        return Span(self.text[start:end], self.block, start, end, self.row, self.col)


class Document:
    def __init__(self, data: dict):
        self.data = data
        self.blocks = data["blocks"]

    @property
    def snapshot_ref(self) -> str:
        return self.data["snapshot_ref"]

    @property
    def pipeline_version(self) -> str:
        return self.data["pipeline_version"]

    def units(self) -> Iterator[TextUnit]:
        for b in self.blocks:
            if b["kind"] == "table":
                for r, row in enumerate(b.get("rows", [])):
                    for c, cell in enumerate(row):
                        yield TextUnit(cell["text"], b["index"], r, c)
            elif b.get("text"):
                yield TextUnit(b["text"], b["index"])

    def quote(self, locator: dict) -> str:
        if "block_end" in locator:
            first, last = locator["block"], locator["block_end"]
            texts = [self.blocks[i].get("text", "") for i in range(first, last + 1)]
            head = sum(len(t) for t in texts[:-1])
            joined = "".join(texts)
            return joined[locator.get("char_start", 0): head + locator.get("char_end", len(texts[-1]))]
        b = self.blocks[locator["block"]]
        text = b["rows"][locator["row"]][locator["col"]]["text"] if "row" in locator else b.get("text", "")
        return text[locator.get("char_start", 0): locator.get("char_end", len(text))]

    def join_blocks(self, first: int, last: int) -> Span:
        """把连续多个文本块作为一段原文（如分两行排版的标题）。"""
        texts = [self.blocks[i]["text"] for i in range(first, last + 1)]
        return Span("".join(texts), first, 0, len(texts[-1]), block_end=last)

    def block_span(self, index: int) -> Span:
        text = self.blocks[index]["text"]
        s, e = _trim(text, 0, len(text))
        return Span(text[s:e], index, s, e)

    def table_grid(self, index: int) -> list[list[Span | None]]:
        """表格的完整网格；合并单元格覆盖的位置返回起始单元格的 Span，空单元格为 None。"""
        rows = self.blocks[index]["rows"]
        out = []
        for r, row in enumerate(rows):
            line = []
            for c, cell in enumerate(row):
                src_r, src_c = (cell["covered_by"]["row"], cell["covered_by"]["col"]) if "covered_by" in cell else (r, c)
                text = rows[src_r][src_c]["text"]
                s, e = _trim(text, 0, len(text))
                line.append(Span(text[s:e], index, s, e, src_r, src_c) if e > s else None)
            out.append(line)
        return out

    def find_labeled(self, labels: list[str], *, unwrap_org: bool = False, skip_horizontal_table_headers: bool = False) -> Span | None:
        """查找“标签：取值”。依次尝试：同一文本单元内的冒号分隔；表格中标签单元格右侧相邻单元格。

        取值截止到行尾或下一个“标签：”之前，并去掉首尾空白与句末标点。
        """
        alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
        placeholder_fallback: Span | None = None
        # 标签前可以是行首、空白、标点，或编号（“（1）招标人：”“6.2投标文件递交截止时间：”“②合同金额：”）
        inline = re.compile(rf"(?:^|[\s　，,；;。）)】\].、0-9\u2460-\u2473])(?:{alt}){SEP}")
        for u in self.units():
            for m in inline.finditer(u.text):
                start = m.end()
                nl0 = u.text.find("\n", start)
                if u.text[start : nl0 if nl0 >= 0 else len(u.text)].strip() == "":
                    if nl0 < 0:
                        continue
                    pos = nl0 + 1
                    blanks = 0
                    resolved_start: int | None = None
                    while pos < len(u.text):
                        nxt_nl = u.text.find("\n", pos)
                        lend = nxt_nl if nxt_nl >= 0 else len(u.text)
                        line_txt = u.text[pos:lend]
                        if line_txt.strip():
                            if not _CROSS_BLOCK_LABEL_REJECT_RE.match(line_txt):
                                resolved_start = pos
                            break
                        blanks += 1
                        if blanks > 2 or nxt_nl < 0:
                            break
                        pos = nxt_nl + 1
                    if resolved_start is None:
                        continue
                    start = resolved_start
                end = len(u.text)
                nxt = re.search(r"[\s　，,；;。]\s*[一-龥（）()A-Za-z]{2,12}" + SEP, u.text[start:])
                if nxt:
                    end = start + nxt.start()
                nl = u.text.find("\n", start)
                if 0 <= nl < end:
                    extend_nl = False
                    if unwrap_org:
                        from .canon.orgs import has_real_org_suffix

                        nl2 = u.text.find("\n", nl + 1)
                        line2_end = min(end, nl2) if nl2 >= 0 else end
                        l1 = u.text[start:nl].strip()
                        l2 = u.text[nl + 1 : line2_end].strip()
                        if (
                            l1
                            and l2
                            and len(l1) <= 40
                            and len(l2) <= 40
                            and not has_real_org_suffix(l1)
                            and not re.search(r"[。；;！？：:]", l1 + l2)
                            and not re.search(r"(?:联合体|牵头|成员|联系人|电话|地址|信用代码|报价|金额|标段)", l2)
                            and has_real_org_suffix(l1 + l2)
                            and len(l1 + l2) <= 64
                        ):
                            end = line2_end
                            extend_nl = True
                    if not extend_nl:
                        end = nl
                start, end = _trim(u.text, start, end)
                if end > start:
                    span = u.span(start, end)
                    if _ATTACHMENT_DEFER_RE.fullmatch(span.text.strip()):
                        if placeholder_fallback is None:
                            placeholder_fallback = span
                        continue
                    return span
        exact = re.compile(rf"^\s*(?:{alt})\s*[：:]?\s*$")
        exact_colon = re.compile(rf"^{_OPT_LABEL_NUM_RE}(?:{alt})[：:]$")
        horiz_hdr = re.compile(
            r"^(?:序号|项目名称|采购项目名称|招标项目名称|采购名称|标段名称|项目编号|采购编号|招标编号|招标人|采购人|合同签订时间|合同签署时间|签订时间|签约时间|合同金额|履约期限|合同名称|业绩名称|人员类别|开工日期|竣工日期|中标价|投标报价|报价|预算金额|最高限价|名称)$"
        )
        for b in self.blocks:
            if b["kind"] != "table":
                continue
            grid = self.table_grid(b["index"])
            for r, row in enumerate(grid):
                row_header_hits = (
                    sum(1 for cell in row if cell is not None and horiz_hdr.match(re.sub(r"\s+", "", cell.text)))
                    if skip_horizontal_table_headers and r == 0 and len(row) >= 3
                    else 0
                )
                for c, cell in enumerate(row):
                    if cell is None or cell.col != c or not exact.match(re.sub(r"[\s\u3000]+", "", cell.text)):
                        continue
                    c2 = c + 1
                    while c2 < len(row) and row[c2] is not None and (row[c2].row, row[c2].col) == (cell.row, cell.col):
                        c2 += 1
                    if c2 < len(row) and row[c2] is not None:
                        if skip_horizontal_table_headers and r == 0 and len(row) >= 3 and (
                            row_header_hits >= 2 or horiz_hdr.match(re.sub(r"\s+", "", row[c2].text))
                        ):
                            continue
                        if _ATTACHMENT_DEFER_RE.fullmatch(row[c2].text.strip()):
                            if placeholder_fallback is None:
                                placeholder_fallback = row[c2]
                            continue
                        return row[c2]
        for idx in range(len(self.blocks) - 1):
            cur = self.blocks[idx]
            if cur["kind"] == "table":
                continue
            if not exact_colon.match(re.sub(r"[\s\u3000]+", "", cur.get("text", ""))):
                continue
            blanks_skipped = 0
            for off in range(1, 4):
                if idx + off >= len(self.blocks):
                    break
                nxt_b = self.blocks[idx + off]
                if nxt_b["kind"] == "table":
                    break
                raw_nxt = nxt_b.get("text", "")
                if not raw_nxt.strip():
                    blanks_skipped += 1
                    if blanks_skipped > 2:
                        break
                    continue
                cand = _first_nonempty_line_span(raw_nxt, nxt_b["index"])
                if cand is None or _CROSS_BLOCK_LABEL_REJECT_RE.match(cand.text):
                    break
                if _ATTACHMENT_DEFER_RE.fullmatch(cand.text.strip()):
                    if placeholder_fallback is None:
                        placeholder_fallback = cand
                    break
                return cand
        return placeholder_fallback


def _first_nonempty_line_span(text: str, block_idx: int) -> Span | None:
    """Return a single-block Span covering the first non-empty trimmed line in text."""
    pos = 0
    while pos < len(text):
        nl = text.find("\n", pos)
        end = nl if nl >= 0 else len(text)
        if text[pos:end].strip():
            s, e = _trim(text, pos, end)
            if e > s:
                return TextUnit(text, block_idx).span(s, e)
            return None
        if nl < 0:
            break
        pos = nl + 1
    return None


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start] in " \t　":
        start += 1
    while end > start and text[end - 1] in " \t　。；;，,":
        end -= 1
    return start, end
