"""更正 / 变更 / 澄清 / 补充公告解析器。

只依赖规范化文档，不依赖具体站点结构；输出 contracts/schemas/domains/procurement/notice.schema.json 中的领域字段。
前序公告尚未归并时 amends_notice_ids 保持为空数组，保留 original_reference 原文证据，不伪造公告标识或变更路径。
"""
from __future__ import annotations

import copy
import re

from miaoqia.sdk import Document, ExtractionContext, ExtractionResult
from miaoqia.sdk.document import Span, TextUnit
from miaoqia.sdk.zh import parse_money

from ._common import (
    PLACEHOLDER_TEXT,
    attach_common_metadata,
    extract_lot_key_from_title,
    extract_title_span,
    has_strong_body_termination,
)

CLARIFICATION_ONLY = re.compile(r"(?:澄清|答疑)")
AMENDMENT_STRONG = re.compile(r"(?:更正|变更|修改|延期)")
URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'*+,;=%-]+")
ORIG_REF_LABELS = [
    "原公告的采购项目名称",
    "原公告项目名称",
    "原公告名称",
    "原项目名称",
    "原公告标题",
    "原公告的采购项目编号",
    "原采购项目编号",
    "原项目编号",
    "首次公告日期",
]
SUMMARY_LABELS = [
    "更正内容",
    "变更内容",
    "澄清内容",
    "答疑内容",
    "补充内容",
    "补遗内容",
    "修改内容",
]
SUMMARY_SECTION_HEAD = re.compile(
    r"(?:更正内容|变更内容|更正信息|变更信息|澄清内容|答疑内容|补充内容|补遗内容|修改内容)"
)
STOP_SECTION = re.compile(
    r"^(?:[二三四五六七八九十]+[、.．]\s*)?(?:其他补充事宜|凡对本次公告|联系|采购人信息|招标人信息|附件)"
)
SKIP_LINE = re.compile(
    r"^(?:更正事项|变更事项|更正日期|变更日期|澄清日期|首次公告日期|原公告)[：:]"
)
ATTACHMENT_LINE = re.compile(r"^\s*(?:历史)?附件")
_POSTPONE_DEADLINE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "bid_submission",
        re.compile(
            r"(?:(?:投标(?:文件)?(?:递交|提交)?截止时间|响应文件(?:提交|递交)?截止时间|截标时间|递交截止时间)"
            r"[^。\n；;]{0,40}?(?:变更为|更改为|更正为|延期至|顺延至|调整为|修改为|延迟至|改期至)"
            r"|(?:原定于[^。\n]{0,40}?(?:投标|递交|提交)[^。\n]{0,30}?(?:现(?:调整为|延期至|变更为|更正为|顺延至|改期至|延迟至)))"
            r"|原(?:投标(?:文件)?(?:递交|提交)?截止时间|响应文件(?:提交|递交)?截止时间)[^。\n]{0,35}(?:现|更正后|变更后|修改后|调整后)?\s*(?:变更为|更改为|更正为|延期至|顺延至|调整为|修改为|延迟至))"
            r"\s*[：:]?\s*([^。\n；;，,]{6,60})"
        ),
    ),
    (
        "bid_opening",
        re.compile(
            r"(?:(?:开标时间|开启时间|评审时间)"
            r"[^。\n；;]{0,40}?(?:变更为|更改为|更正为|延期至|顺延至|调整为|修改为|延迟至|改期至)"
            r"|(?:原定于[^。\n]{0,40}?(?:开标|开启)[^。\n]{0,30}?(?:现(?:调整为|延期至|变更为|更正为|顺延至|改期至|延迟至)))"
            r"|原(?:开标|开启|评审)时间[^。\n]{0,35}(?:现|更正后|变更后|修改后|调整后)?\s*(?:变更为|更改为|更正为|延期至|顺延至|调整为|修改为|延迟至))"
            r"\s*[：:]?\s*([^。\n；;，,]{6,60})"
        ),
    ),
    (
        "doc_obtain_end",
        re.compile(
            r"(?:(?:招标文件|采购文件|磋商文件|谈判文件)(?:获取|下载|发售|售卖)(?:截止)?时间|获取(?:招标|采购|磋商|谈判)文件(?:截止)?时间)"
            r"[^。\n；;]{0,40}?(?:变更为|更改为|更正为|延期至|顺延至|调整为|修改为|延迟至|改期至)\s*[：:]?\s*([^。\n；;，,]{6,60})"
        ),
    ),
)

_PAIR_INLINE_RE = re.compile(
    r"(?:^|[\n；;。]\s*)(?:\d+[、.．]\s*|[（(]?\d+[）)]\s*)?"
    r"(?:原(?:公告)?(?:内容|事项|条款|采购文件)|更正前(?:内容|事项)?|变更前(?:内容|事项)?|修改前(?:内容|事项)?|原为)\s*[：:]\s*"
    r"([^\n]{2,180}?)\s*(?:[；;。]\s*)?(?:现?(?:更正为|变更为|更改为|修改为|调整为)|更正后(?:内容|事项)?|变更后(?:内容|事项)?|修改后(?:内容|事项)?)\s*[：:]\s*([^\n]{2,180})"
)
_PAIR_BEFORE_PREFIX_RE = re.compile(
    r"^\s*(?:\d+[、.．]\s*|[（(]?\d+[）)]\s*)?(?:原(?:公告)?(?:内容|事项|条款)|更正前(?:内容|事项)?|变更前(?:内容|事项)?|修改前(?:内容|事项)?|原事项)\s*[：:]\s*(.+?)\s*$"
)
_PAIR_AFTER_PREFIX_RE = re.compile(
    r"^\s*(?:现?(?:更正为|变更为|更改为|修改为|调整为)|更正后(?:内容|事项)?|变更后(?:内容|事项)?|修改后(?:内容|事项)?|现更正内容)\s*[：:]\s*(.+?)\s*$"
)
_PAIR_DDL_CUES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bid_submission", re.compile(r"投标(?:文件)?(?:递交|提交)?截止|响应文件(?:提交|递交)?截止|截标|递交截止")),
    ("bid_opening", re.compile(r"开标|开启")),
    ("doc_obtain_end", re.compile(r"(?:招标|采购|磋商|谈判)文件(?:获取|下载|发售|售卖)|获取(?:招标|采购|磋商|谈判)文件")),
)


_AMENDED_MONEY_RE = re.compile(
    r"(?P<labels>(?:预算金额|采购预算|招标控制价|最高(?:投标)?限价|拦标价)"
    r"(?:[、/／与和及\s]*(?:预算金额|采购预算|招标控制价|最高(?:投标)?限价|拦标价))*)"
    r"[^。\n]{0,80}?(?:更正为|变更为|更改为|修改为|调整为)\s*[：:“\"「『]?\s*"
    r"(?:(?:预算金额|采购预算|招标控制价|最高(?:投标)?限价|拦标价|人民币)[、/／与和及：:\s]*)*"
    r"(?P<amount>[0-9][0-9,]*(?:\s*\.\s*[0-9]+)?\s*(?:亿元|万元|元))"
)
_BUDGET_LABEL_RE = re.compile(r"预算金额|采购预算")
_MAX_PRICE_LABEL_RE = re.compile(r"最高(?:投标)?限价|招标控制价|拦标价")


class AmendmentNoticeExtractor:
    id = "proc.amendment-notice"
    version = "0.1.8"
    fact_types = ("tendering.notice",)

    def applies(self, doc: Document, source: dict) -> bool:
        return extract_title_span(doc, "amendment") is not None and has_strong_body_termination(doc) is None

    def extract(self, doc: Document, ctx: ExtractionContext) -> ExtractionResult:
        res = ExtractionResult()
        title_span = extract_title_span(doc, "amendment")
        if title_span is None:
            res.warnings.append({"code": "MISSING_KEY_FIELD", "message": "未识别更正公告标题"})
            return res

        is_clarification = bool(
            CLARIFICATION_ONLY.search(title_span.text) and not AMENDMENT_STRONG.search(title_span.text)
        )
        notice_type = "clarification" if is_clarification else "amendment"
        orig_ref_span = self._original_reference(doc, title_span)
        summary_span = self._summary(doc)

        lot_key = extract_lot_key_from_title(title_span.text) or "1"
        amendment: dict = {
            "amends_notice_ids": [],
            "original_reference": ctx.text(orig_ref_span),
            "changes": [],
        }
        if summary_span is not None:
            amendment["summary"] = ctx.text(summary_span, confidence=0.9)

        lot_entry: dict = {"lot_key": lot_key}
        changes: list[dict] = []
        deadlines = self._deadlines(doc, ctx, lot_key)
        found_ddl_types = {d["type"] for d in deadlines}
        if deadlines:
            lot_entry["deadlines"] = deadlines
            for idx, ddl in enumerate(deadlines):
                changes.append({
                    "id": ctx.new_id("amd", lot_key, "deadline", ddl["type"]),
                    "field_path": f"/lots/0/deadlines/{idx}/at",
                    "after": copy.deepcopy(ddl["at"]),
                    "prov": copy.deepcopy(ddl["at"]["prov"]),
                })
        self._paired_changes(doc, ctx, lot_key, lot_entry, changes, found_ddl_types)
        amended_budget, amended_max_price = self._amended_amounts(doc, ctx)
        if amended_budget is not None:
            lot_entry["budget"] = dict(amended_budget)
            changes.append({
                "id": ctx.new_id("amd", lot_key, "budget"),
                "field_path": "/budget",
                "after": copy.deepcopy(amended_budget),
                "prov": copy.deepcopy(amended_budget["prov"]),
            })
        if amended_max_price is not None:
            lot_entry["max_price"] = dict(amended_max_price)
            changes.append({
                "id": ctx.new_id("amd", lot_key, "max_price"),
                "field_path": "/max_price",
                "after": copy.deepcopy(amended_max_price),
                "prov": copy.deepcopy(amended_max_price["prov"]),
            })
        amendment["changes"] = changes
        fact: dict = {
            "notice_type": notice_type,
            "title": ctx.text(title_span),
            "lots": [lot_entry],
            "amendment": amendment,
        }
        if amended_budget is not None:
            fact["budget"] = dict(amended_budget)
        if amended_max_price is not None:
            fact["max_price"] = dict(amended_max_price)
        attach_common_metadata(
            doc,
            ctx,
            fact,
            extra_published_labels=["更正日期", "变更日期", "澄清日期", "补充公告日期"],
            title_span=title_span,
        )
        res.facts.append(fact)
        return res

    @staticmethod
    def _original_reference(doc: Document, title_span: Span) -> Span:
        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            if ATTACHMENT_LINE.match(text):
                break
            if m := URL_RE.search(text):
                url = m.group(0).rstrip("。；;，,.")
                if url:
                    return TextUnit(text, b["index"]).span(m.start(), m.start() + len(url))
        found = doc.find_labeled(ORIG_REF_LABELS)
        if found is not None and not PLACEHOLDER_TEXT.fullmatch(found.text.strip()):
            return found
        return title_span

    @staticmethod
    def _summary(doc: Document) -> Span | None:
        labeled = doc.find_labeled(SUMMARY_LABELS)
        if labeled is not None and not PLACEHOLDER_TEXT.fullmatch(labeled.text.strip()):
            return labeled
        in_section = False
        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "").strip()
            if not text:
                continue
            if ATTACHMENT_LINE.match(text):
                break
            if not in_section:
                if SUMMARY_SECTION_HEAD.search(text):
                    in_section = True
                continue
            if STOP_SECTION.match(text):
                break
            if SKIP_LINE.match(text) or PLACEHOLDER_TEXT.fullmatch(text):
                continue
            span = doc.block_span(b["index"])
            if not span.text:
                continue
            return span
        return None

    @staticmethod
    def _find_amended_labeled_deadline(doc: Document, labels: list[str]) -> Span | None:
        alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
        sep = r"\s*[：:]\s*"
        orig_guard = re.compile(r"(?:原公告|首次|更正前|变更前|延期前|(?<![一-龥])原)")
        explicit_amended = ("更正后", "变更后", "延期后")
        inline = re.compile(rf"(?:^|[\s　，,；;。）)】\].、0-9\u2460-\u2473现])({alt}){sep}")
        for u in doc.units():
            for m in inline.finditer(u.text):
                matched_label = m.group(1)
                prefix_ctx = u.text[max(0, m.start() - 12) : m.start(1)]
                if not matched_label.startswith(explicit_amended) and orig_guard.search(prefix_ctx):
                    continue
                start = m.end()
                end = len(u.text)
                nxt = re.search(r"[\s　，,；;。]\s*[一-龥（）()A-Za-z]{2,12}" + sep, u.text[start:])
                if nxt:
                    end = start + nxt.start()
                nl = u.text.find("\n", start)
                if 0 <= nl < end:
                    end = nl
                while start < end and u.text[start] in " \t　":
                    start += 1
                while end > start and u.text[end - 1] in " \t　。；;，,":
                    end -= 1
                if end > start:
                    span = u.span(start, end)
                    if not PLACEHOLDER_TEXT.fullmatch(span.text.strip()):
                        return span
        exact = re.compile(rf"^\s*(?:{alt})\s*[：:]?\s*$")
        exact_colon = re.compile(rf"^\s*(?:{alt})\s*[：:]\s*$")
        for b in doc.blocks:
            if b["kind"] != "table":
                continue
            grid = doc.table_grid(b["index"])
            for row in grid:
                for c, cell in enumerate(row):
                    if cell is None or cell.col != c or orig_guard.search(cell.text) or not exact.match(cell.text):
                        continue
                    c2 = c + 1
                    while c2 < len(row) and row[c2] is not None and (row[c2].row, row[c2].col) == (cell.row, cell.col):
                        c2 += 1
                    if c2 < len(row) and row[c2] is not None and not PLACEHOLDER_TEXT.fullmatch(row[c2].text.strip()):
                        return row[c2]
        for idx in range(len(doc.blocks) - 1):
            cur = doc.blocks[idx]
            nxt_b = doc.blocks[idx + 1]
            if cur["kind"] == "table" or nxt_b["kind"] == "table":
                continue
            cur_text = cur.get("text", "")
            if orig_guard.search(cur_text) or not exact_colon.match(cur_text):
                continue
            cand = doc.block_span(nxt_b["index"])
            if cand.text and "\n" not in cand.text and not PLACEHOLDER_TEXT.fullmatch(cand.text.strip()):
                return cand
        return None

    @classmethod
    def _deadlines(cls, doc: Document, ctx: ExtractionContext, lot_key: str) -> list[dict]:
        out: list[dict] = []
        found_types: set[str] = set()
        for typ, pat in _POSTPONE_DEADLINE_PATTERNS:
            last_t: str | None = None
            for b in doc.blocks:
                if b["kind"] == "table":
                    continue
                text = b.get("text", "")
                if ATTACHMENT_LINE.match(text):
                    break
                unit = TextUnit(text, b["index"])
                for m in pat.finditer(text):
                    sub_raw = m.group(1)
                    ltrim = len(sub_raw) - len(sub_raw.lstrip())
                    rtrim = len(sub_raw.rstrip())
                    if rtrim > ltrim:
                        sub_span = unit.span(m.start(1) + ltrim, m.start(1) + rtrim)
                        use_last = any(tok in sub_span.text for tok in ("至", "~", "～", "到"))
                        if (t := ctx.instant(sub_span, pick_last=use_last)) is not None:
                            last_t = t
            if last_t is not None:
                out.append({"id": ctx.new_id("ddl", lot_key, typ), "type": typ, "at": last_t})
                found_types.add(typ)
        for typ, labels in (
            (
                "bid_submission",
                [
                    "更正后投标截止时间", "变更后投标截止时间", "延期后投标截止时间",
                    "投标文件递交截止时间", "提交投标文件截止时间", "响应文件提交截止时间",
                    "递交响应文件截止时间", "递交投标文件截止时间", "投标截止时间",
                ],
            ),
            ("bid_opening", ["更正后开标时间", "变更后开标时间", "开标时间", "开启时间"]),
            ("doc_obtain_end", ["更正后招标文件获取截止时间", "招标文件获取截止时间", "招标文件售卖截止时间"]),
        ):
            if typ in found_types:
                continue
            s = cls._find_amended_labeled_deadline(doc, labels)
            if s and (t := ctx.instant(s, pick_last=True)):
                out.append({"id": ctx.new_id("ddl", lot_key, typ), "type": typ, "at": t})
                found_types.add(typ)
        return out

    @staticmethod
    def _amended_amounts(doc: Document, ctx: ExtractionContext) -> tuple[dict | None, dict | None]:
        budget_span: Span | None = None
        max_price_span: Span | None = None
        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            stripped = text.strip()
            if not stripped:
                continue
            if ATTACHMENT_LINE.match(stripped) or STOP_SECTION.match(stripped):
                break
            unit = TextUnit(text, b["index"])
            for m in _AMENDED_MONEY_RE.finditer(text):
                labels_text = m.group("labels")
                is_budget = bool(_BUDGET_LABEL_RE.search(labels_text))
                is_max_price = bool(_MAX_PRICE_LABEL_RE.search(labels_text))
                if not is_budget and not is_max_price:
                    continue
                amt_span = unit.span(m.start("amount"), m.end("amount"))
                if parse_money(amt_span.text) is None:
                    continue
                if is_budget:
                    budget_span = amt_span
                if is_max_price:
                    max_price_span = amt_span
        amended_budget = ctx.money(budget_span) if budget_span is not None else None
        amended_max_price = ctx.money(max_price_span) if max_price_span is not None else None
        return amended_budget, amended_max_price

    @staticmethod
    def _paired_changes(
        doc: Document,
        ctx: ExtractionContext,
        lot_key: str,
        lot_entry: dict,
        changes: list[dict],
        found_ddl_types: set[str],
    ) -> None:
        raw_pairs: list[tuple[Span | None, Span, str]] = []
        blocks = doc.blocks
        for b_idx, b in enumerate(blocks):
            if b["kind"] == "table":
                grid = doc.table_grid(b["index"])
                if len(grid) < 2:
                    continue
                hdr = [re.sub(r"\s+", "", c.text) if c else "" for c in grid[0]]
                before_col = next((i for i, h in enumerate(hdr) if re.search(r"原(?:公告)?(?:内容|信息|事项)|更正前|变更前|修改前", h)), None)
                after_col = next((i for i, h in enumerate(hdr) if re.search(r"更正后|更正内容|变更后|变更内容|修改后|修改内容|调整后|更正为", h)), None)
                label_col = next((i for i, h in enumerate(hdr) if re.search(r"更正事项|变更事项|修改事项|项目|事项", h) and i not in (before_col, after_col)), None)
                if after_col is None:
                    continue
                for row in grid[1:]:
                    if after_col >= len(row) or row[after_col] is None:
                        continue
                    a_sp = row[after_col]
                    if PLACEHOLDER_TEXT.fullmatch(a_sp.text.strip()):
                        continue
                    b_sp = row[before_col] if (before_col is not None and before_col < len(row) and row[before_col] is not None and not PLACEHOLDER_TEXT.fullmatch(row[before_col].text.strip())) else None
                    lbl_txt = row[label_col].text if (label_col is not None and label_col < len(row) and row[label_col] is not None) else ""
                    raw_pairs.append((b_sp, a_sp, f"{lbl_txt} {b_sp.text if b_sp else ''}"))
                continue

            text = b.get("text", "")
            stripped = text.strip()
            if ATTACHMENT_LINE.match(stripped) or STOP_SECTION.match(stripped):
                break
            unit = TextUnit(text, b["index"])
            for m in _PAIR_INLINE_RE.finditer(text):
                b_raw, a_raw = m.group(1), m.group(2)
                b_l = len(b_raw) - len(b_raw.lstrip())
                b_r = len(b_raw.rstrip(" ；;。"))
                a_l = len(a_raw) - len(a_raw.lstrip())
                a_r = len(a_raw.rstrip(" ；;。"))
                if a_r > a_l:
                    b_sp = unit.span(m.start(1) + b_l, m.start(1) + b_r) if b_r > b_l else None
                    a_sp = unit.span(m.start(2) + a_l, m.start(2) + a_r)
                    raw_pairs.append((b_sp, a_sp, b_sp.text if b_sp else ""))
            if (bm := _PAIR_BEFORE_PREFIX_RE.match(text)) and b_idx + 1 < len(blocks) and blocks[b_idx + 1]["kind"] != "table":
                nb = blocks[b_idx + 1]
                ntext = nb.get("text", "")
                if (am := _PAIR_AFTER_PREFIX_RE.match(ntext)):
                    b_sp = unit.span(bm.start(1), bm.end(1))
                    a_sp = TextUnit(ntext, nb["index"]).span(am.start(1), am.end(1))
                    raw_pairs.append((b_sp, a_sp, b_sp.text))

        seen_pairs: set[tuple[str, str]] = set()
        text_idx = 0
        for b_sp, a_sp, cue_text in raw_pairs:
            a_val = a_sp.text.strip()
            b_val = b_sp.text.strip() if b_sp is not None else ""
            if len(a_val) < 2 or PLACEHOLDER_TEXT.fullmatch(a_val) or a_val == b_val:
                continue
            pk = (b_val, a_val)
            if pk in seen_pairs:
                continue
            seen_pairs.add(pk)
            matched_typ = next((typ for typ, pat in _PAIR_DDL_CUES if pat.search(cue_text)), None)
            if matched_typ and matched_typ not in found_ddl_types:
                if (after_at := ctx.instant(a_sp, pick_last=True)) is not None:
                    deadlines = lot_entry.setdefault("deadlines", [])
                    ddl_idx = len(deadlines)
                    deadlines.append({"id": ctx.new_id("ddl", lot_key, matched_typ), "type": matched_typ, "at": after_at})
                    found_ddl_types.add(matched_typ)
                    chg: dict = {
                        "id": ctx.new_id("amd", lot_key, "pair_ddl", matched_typ, str(ddl_idx)),
                        "field_path": f"/lots/0/deadlines/{ddl_idx}/at",
                        "after": copy.deepcopy(after_at),
                        "prov": copy.deepcopy(after_at["prov"]),
                    }
                    if b_sp is not None and not PLACEHOLDER_TEXT.fullmatch(b_val):
                        before_val = ctx.instant(b_sp, pick_last=True) or ctx.text(b_sp, 0.9)
                        chg["before"] = before_val
                    changes.append(chg)
                    continue
            if text_idx >= 10:
                continue
            after_txt = ctx.text(a_sp, 0.9)
            chg = {
                "id": ctx.new_id("amd", lot_key, "pair", str(text_idx)),
                "field_path": "/amendment/summary",
                "after": after_txt,
                "prov": copy.deepcopy(after_txt["prov"]),
            }
            if b_sp is not None and not PLACEHOLDER_TEXT.fullmatch(b_val):
                chg["before"] = ctx.text(b_sp, 0.9)
            changes.append(chg)
            text_idx += 1
