"""招标公告解析器：面向“编号章节 + 标签：取值 + 附件包件表”结构的招标公告。

只依赖规范化文档，不依赖具体站点的页面结构；准确率以语料评测为准（mq-corpus check）。
输出 contracts/schemas/domains/procurement/notice.schema.json 中的领域字段（公共字段由平台补齐）。
"""
from __future__ import annotations

import re

from miaoqia.sdk import (
    Document,
    ExtractionContext,
    ExtractionResult,
    find_buyer_region_span,
    find_region_span,
    find_source_area_region_span,
    find_title_region_span,
)
from miaoqia.sdk.canon import (
    clean_org_name,
    disqualification_stop_headings,
    is_disqualification_reason_text,
    is_junk_org,
    is_tender_disqualification_block,
)
from miaoqia.sdk.document import Span, TextUnit
from miaoqia.sdk.fingerprint import ALPHANUM_LOT_CODE_RE, is_footnote_or_junk_lot_key
from miaoqia.sdk.zh import parse_money, parse_multi_lot_money

from ._common import (
    CN_NUM,
    MAX_ORG_NAME_BYTES,
    PLACEHOLDER_TEXT,
    _iter_lines_with_offsets,
    attach_org_uscc,
    attach_procurement_category,
    attach_title_subject_categories,
    clean_org_span,
    extract_narrative_buyer,
    extract_published_at,
    extract_title_bracket_project_code,
    find_labeled_money,
    is_implausible_service_budget,
    is_unit_rate_price,
    iter_labeled,
    parse_multi_lot_money_cny_with_unit,
    resolve_fallback_location,
    sanitize_lot_name,
    valid_code,
)
from .notice_title import FULL_TENDER_TITLE, NOT_TENDER, TENDER_MARK, primary_title

NOTICE_CODE_LABELS = ["招标编号", "项目编号", "采购编号"]
BUDGET_LABELS = [
    "含税采购预算金额", "不含税采购预算金额", "采购预算金额", "项目预算金额",
    "预算总金额", "预算金额", "采购预算", "项目预算",
    "预估含税总金额", "预估不含税总金额",
    "本标段概算投资", "标段概算投资", "合同估算价", "项目估算价", "招标估算价", "估算价",
    "招标建安工程造价", "建安工程造价", "工程概算", "项目概算", "概算投资", "投资估算",
    "预计采购金额", "预算审核价",
]
MAX_PRICE_LABELS = [
    "最高投标限价", "最高报价限价", "最高总价限价", "最高限价", "招标控制价", "最高控制价", "控制价",
]
PUBLISHED_LABELS = ["公告时间", "发布时间", "发布日期", "公示时间", "公告日期", "公告发布时间", "信息时间"]
BRACKETED_CODE = re.compile(
    rf"[（(]\s*(?:{'|'.join(NOTICE_CODE_LABELS)})\s*[：:]\s*([A-Za-z0-9][A-Za-z0-9_./-]*)\s*[）)]"
)
SECTION = re.compile(r"^(?:[一二三四五六七八九十]+|\d+)[.．、](?!\d)\s*\S")                # 一级章节“5.招标文件的获取”或“三、获取招标文件”，不含“5.1”
METHODS = [("邀请招标", "invited_tender"), ("公开招标", "open_tender"), ("竞争性谈判", "negotiation"),
           ("竞争性磋商", "consultation"), ("询价", "inquiry"), ("单一来源", "single_source")]
REQ_KINDS = [("营业范围", "qualification"), ("资质", "qualification"), ("财务", "financial"),
             ("质量", "quality"), ("信用", "credit"), ("信誉", "credit"), ("业绩", "performance"),
             ("人员", "personnel"), ("授权", "authorization"), ("联合体", "consortium")]
MOBILE = re.compile(r"1[3-9]\d{9}|0\d{2,3}-?\d{7,8}")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
DATE_ONLY = re.compile(r"^(?:\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{4}-\d{1,2}-\d{1,2})$")
_RANGE_SEPS = ("至", "到", "~", "～", "—", "–", "-")
_EMPTY_REQ_TAIL_RE = re.compile(r"^[/／;；。、,，\-—_无暂无略详见附件\s]*$")
_SUB_REQ_BLOCK_RE = re.compile(
    r"^(?:\d+\.\d+(?:\.\d+)?|\d+[)）]|[\u2460-\u2473]|[a-zA-Z][)）.]|[（(][一二三四五六七八九十甲乙丙丁][）)])"
)
_TOP_REQ_HEADING_RE = re.compile(r"^[（(]\s*\d+\s*[）)]\s*[^：:]{2,14}[：:]")
_DEADLINE_SECTION_ALT_RE = re.compile(r"^(?:【[^】]{2,30}】|（[一二三四五六七八九十]+）\s*\S|[一二三四五六七八九十]+\s*[、.．]\s*\S)")
_PARA_LOT_BLOCK_RE = re.compile(
    r"^\s*(?:第\s*([一二三四五六七八九十\d]+)\s*(?:采购包|包件|标段|标包|分包|包)"
    r"|(?:采购包|包件|标段|标包|分包|包)\s*([一二三四五六七八九十\dA-Za-z]+))\s*[：:]\s*([^\n]{2,120})"
)
_TENDER_LOT_KEY_STRIP_RE = re.compile(
    r"^(?:第\s*)?([一二三四五六七八九十]+|[0-9]+|[A-Za-z])(?:\s*(?:标段|标包|分包|包件|标项|包))?$"
    r"|^(?:标段|标包|分包|包件|标项|包)\s*(?:[（(]([一二三四五六七八九十]+|[0-9]+|[A-Za-z])[）)]|([一二三四五六七八九十]+|[0-9]+|[A-Za-z]))$"
)
_SINGLE_SOURCE_SUPPLIER_LABELS = [
    "拟定唯一供应商名称", "唯一供应商名称", "拟定供应商名称", "拟定供应商",
    "单一来源供应商", "推荐供应商名称", "供应商名称",
]


def _normalize_tender_lot_key(raw: str) -> str:
    s = re.sub(r"\s+", "", raw or "").rstrip("：:")
    if not s:
        return "1"
    if (am := ALPHANUM_LOT_CODE_RE.fullmatch(s.upper() if s.isascii() else s)):
        return am.group(1)
    m = _TENDER_LOT_KEY_STRIP_RE.fullmatch(s)
    if m:
        tok = next((g for g in m.groups() if g), s)
        if tok.isdigit():
            return str(int(tok))
        if tok in CN_NUM:
            return str(CN_NUM[tok])
        return tok.upper() if tok.isascii() else tok
    return str(CN_NUM[s]) if s in CN_NUM else s


def _extract_money_or_multi_lot(ctx: ExtractionContext, span: Span, default_unit: str | None = None) -> dict | None:
    if (multi := parse_multi_lot_money_cny_with_unit(span.text, default_unit)) is not None:
        return {"value": multi[0], "currency": multi[1], "raw": span.text, "prov": ctx.prov(span, 0.95)}
    if default_unit is not None and any(u in span.text for u in ("亿元", "万元", "元")):
        default_unit = None
    return ctx.money(span, default_unit=default_unit)


class TenderNoticeExtractor:
    id = "proc.tender-notice"
    version = "0.5.17"
    fact_types = ("tendering.notice",)

    def applies(self, doc: Document, source: dict) -> bool:
        if primary := primary_title(doc):
            return primary.kind in ("tender", "tender_marker")
        return (any(TENDER_MARK.match(b.get("text", "")) for b in doc.blocks[:5])
                or self._full_title(doc) is not None)

    @staticmethod
    def _full_title(doc: Document):
        return next((b for b in doc.blocks[:5] if FULL_TENDER_TITLE.match(b.get("text", ""))
                     and not NOT_TENDER.search(b.get("text", ""))), None)

    @staticmethod
    def _valid_code(span: Span | None) -> bool:
        return valid_code(span)

    def extract(self, doc: Document, ctx: ExtractionContext) -> ExtractionResult:
        res = ExtractionResult()
        title = self._title(doc)
        if title is None:
            res.warnings.append({"code": "MISSING_KEY_FIELD", "message": "未识别标题"})
            return res
        fact: dict = {"notice_type": "tender", "title": ctx.text(title)}
        attach_title_subject_categories(ctx, fact, title)
        attach_procurement_category(doc, fact, title)
        if self._valid_code(code := self._notice_code(doc)):
            fact["notice_code"] = ctx.text(code)
        if (method := self._method(doc, title)) is not None:
            fact["method"] = method
        code_span = doc.find_labeled(["采购项目编号", "项目编号", "采购编号", "工程编号", "交易编号"], skip_horizontal_table_headers=True)
        if not self._valid_code(code_span):
            code_span = extract_title_bracket_project_code(doc)
        if self._valid_code(code_span):
            fact["project_code"] = ctx.text(code_span)
        buyer_span: Span | None = None
        for key, labels, summary_label, sec_start, sec_stop in (
            (
                "buyer",
                ["招标人", "招标人名称", "招标单位", "采购人", "采购人名称", "发包人", "需求单位"],
                "采购单位",
                r"采购人信息|招标人信息|采购单位信息|招标单位信息|集中采购(?:实施)?机构信息",
                r"代理机构信息|项目联系方式|联系方法",
            ),
            (
                "agency",
                ["招标组织单位", "招标代理机构", "采购代理机构", "代理机构"],
                "代理机构名称",
                r"(?:采购|招标)?代理机构信息",
                r"项目联系方式|联系方法|采购人信息|招标人信息",
            ),
        ):
            chosen: Span | None = None
            for raw_cand in (
                doc.find_labeled(labels),
                doc.find_labeled([summary_label]),
                self._section_org(doc, sec_start, sec_stop),
                extract_narrative_buyer(doc) if key == "buyer" else None,
            ):
                s = raw_cand
                if s is not None and "->" in s.text and s.block_end is None:
                    prefix = next((seg.strip() for seg in s.text.split("->") if seg.strip()), "")
                    if prefix:
                        start = s.text.find(prefix)
                        sub = Span(
                            text=prefix,
                            block=s.block,
                            char_start=s.char_start + start,
                            char_end=s.char_start + start + len(prefix),
                            row=s.row,
                            col=s.col,
                        )
                        if doc.quote(sub.locator()) == sub.text:
                            s = sub
                    else:
                        s = None
                s = clean_org_span(s)
                if s is not None and len(s.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES:
                    chosen = s
                    break
            if chosen is not None:
                fact[key] = ctx.org(chosen)
                attach_org_uscc(doc, ctx, fact[key], span=chosen)
                if key == "buyer":
                    buyer_span = chosen
        if (s := self._owner(doc)):
            fact["project_owner"] = ctx.org(s, confidence=0.9)
            attach_org_uscc(doc, ctx, fact["project_owner"], span=s, confidence=0.9)
        if fact.get("method") == "single_source" or (title is not None and "单一来源" in title.text):
            existing_org_norms = {
                clean_org_name((fact[k] or {}).get("name_raw", "")) or (fact[k] or {}).get("name_raw", "")
                for k in ("buyer", "agency", "project_owner")
                if isinstance(fact.get(k), dict)
            }
            for raw_sup in iter_labeled(doc, _SINGLE_SOURCE_SUPPLIER_LABELS, skip_horizontal_table_headers=True, unwrap_org=True):
                cleaned_sup = clean_org_span(raw_sup)
                if cleaned_sup is None:
                    continue
                sup_txt = cleaned_sup.text.strip()
                if (
                    not sup_txt
                    or PLACEHOLDER_TEXT.fullmatch(sup_txt)
                    or is_junk_org(sup_txt)
                    or len(sup_txt.encode("utf-8")) > MAX_ORG_NAME_BYTES
                ):
                    continue
                if (clean_org_name(sup_txt) or sup_txt) in existing_org_norms:
                    continue
                fact["single_source_supplier"] = ctx.org(cleaned_sup, confidence=0.9)
                attach_org_uscc(doc, ctx, fact["single_source_supplier"], span=cleaned_sup, confidence=0.9)
                break
        max_price_obj = None
        mp_span, mp_unit = find_labeled_money(doc, MAX_PRICE_LABELS, allow_multi_lot=True)
        if mp_span is not None and not is_unit_rate_price(mp_span.text) and (mp := _extract_money_or_multi_lot(ctx, mp_span, mp_unit)) is not None:
            fact["max_price"] = mp
            max_price_obj = mp
        bgt_span, bgt_unit = find_labeled_money(doc, BUDGET_LABELS, allow_multi_lot=True)
        if bgt_span is not None and not is_unit_rate_price(bgt_span.text) and (m := _extract_money_or_multi_lot(ctx, bgt_span, bgt_unit)) is not None:
            if not is_implausible_service_budget(m, title.text, max_price_obj):
                fact["budget"] = m
        loc_span = find_region_span(doc, buyer_span=buyer_span)
        if loc_span is None:
            loc_span = find_title_region_span(doc, title)
        if loc_span is None:
            loc_span = find_buyer_region_span(doc, buyer_span)
        if loc_span is None:
            loc_span = find_source_area_region_span(doc)
        if (
            loc := resolve_fallback_location(
                doc,
                ctx,
                loc_span=loc_span,
                project_code_span=code_span if self._valid_code(code_span) else None,
                title_span=title,
            )
        ) is not None:
            fact["location"] = loc
        published = extract_published_at(doc, ctx)
        if published is not None:
            fact["published_at"] = published
        fact["lots"] = self._lots(doc, ctx, res)
        if "budget" not in fact:
            # Derive notice-level budget from confirmed lot-table budgets if top-level budget absent.
            derived_bgt = self._sum_cny_lot_money(fact["lots"], "budget")
            if derived_bgt is not None and not is_implausible_service_budget(derived_bgt, title.text, max_price_obj):
                fact["budget"] = derived_bgt
        if "max_price" not in fact:
            derived_mp = self._sum_cny_lot_money(fact["lots"], "max_price")
            if derived_mp is not None and not is_implausible_service_budget(derived_mp, title.text):
                fact["max_price"] = derived_mp
        contacts = self._contacts(doc, ctx)
        if contacts:
            fact["contacts"] = contacts
        if "buyer" not in fact:
            res.warnings.append({"code": "MISSING_KEY_FIELD", "message": "未识别标题或招标人"})
        res.facts.append(fact)
        return res

    # ---------- 字段 ----------
    @staticmethod
    def _notice_code(doc: Document) -> Span | None:
        if (code := doc.find_labeled(NOTICE_CODE_LABELS)) is not None:
            return code
        for unit in doc.units():
            if match := BRACKETED_CODE.search(unit.text):
                return unit.span(*match.span(1))
        return None

    @staticmethod
    def _method(doc: Document, title: Span | None) -> str | None:
        """方式标签的取值只含一种方式时采用；页面把全部选项列在一起（勾选标记丢失）时改看标题，仍不唯一则不填。"""
        def unique(text: str) -> str | None:
            found = {code for word, code in METHODS if word in text}
            return found.pop() if len(found) == 1 else None
        if (s := doc.find_labeled(["招标方式", "采购方式"])) and (method := unique(s.text)):
            return method
        return unique(title.text) if title is not None else None

    def _title(self, doc: Document) -> Span | None:
        """优先使用完整公告标题。独立类型标记之后的居中标题行可跨多块。"""
        primary = primary_title(doc)
        if primary is not None and primary.kind != "tender_marker":
            return primary.span if primary.kind == "tender" else None
        mark = primary.span.block if primary is not None else next(
            (b["index"] for b in doc.blocks[:5] if TENDER_MARK.match(b.get("text", ""))), None,
        )
        if mark is None:
            title = self._full_title(doc)
            return doc.block_span(title["index"]) if title else None
        if mark > 0 and doc.blocks[0]["kind"] == "heading":
            head_txt = (doc.blocks[0].get("text") or "").strip()
            if (
                len(head_txt) >= 4
                and not TENDER_MARK.match(head_txt)
                and not SECTION.match(head_txt)
                and not re.match(r"^(?:[一二三四五六七八九十]+[、.．]|(?:信息发布|交易信息|招标信息|项目概况)$)", head_txt)
            ):
                return doc.block_span(0)
        end = mark
        for b in doc.blocks[mark + 1: mark + 4]:
            text = b.get("text", "")
            if not text or "：" in text or ":" in text or SECTION.match(text):
                break
            end = b["index"]
        return doc.join_blocks(mark + 1, end) if end > mark else None

    def _owner(self, doc: Document) -> Span | None:
        for u in doc.units():
            m = re.search(r"建设单位(?:为|：|:)\s*([^，,。；;（(]{4,40})", u.text)
            if m:
                cand = clean_org_span(u.span(m.start(1), m.end(1)))
                if cand is not None:
                    return cand
        return None

    def _signature_date(self, doc: Document) -> Span | None:
        """落款日期：附件之前最后一个只有日期的段落。"""
        last = None
        for b in doc.blocks:
            text = b.get("text", "")
            if text.startswith("附件"):
                break
            if b["kind"] == "paragraph" and DATE_ONLY.match(text.strip()):
                last = doc.block_span(b["index"])
        return last

    @staticmethod
    def _section_org(doc: Document, start_pat: str, stop_pat: str) -> Span | None:
        """CCGP “采购人信息 / 代理机构信息” 小节中的 “名 称：X”。"""
        start_re = re.compile(start_pat)
        stop_re = re.compile(stop_pat)
        name_re = re.compile(r"^\s*(?:单位)?名\s*称[：:]\s*(\S.{1,80}?)\s*$")
        in_section = False
        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            if start_re.search(text):
                in_section = True
                continue
            if in_section:
                if (m := name_re.match(text)):
                    return TextUnit(text, b["index"]).span(m.start(1), m.end(1))
                if stop_re.search(text):
                    break
        cell_re = re.compile(rf"(?:{start_pat})\s+(?:单位)?名\s*称[：:]\s*([^\n]+)")
        for u in doc.units():
            if (m := cell_re.search(u.text)):
                return u.span(m.start(1), m.end(1))
        return None

    def _deadlines(self, doc: Document, ctx: ExtractionContext, lot_key: str) -> list[dict]:
        out: list[dict] = []
        found_types: set[str] = set()
        for typ, labels in (
            (
                "bid_submission",
                [
                    "投标文件递交截止时间",
                    "提交投标文件截止时间",
                    "电子投标文件递交截止时间",
                    "响应文件提交截止时间",
                    "响应文件递交截止时间",
                    "响应文件递交（提交）截止时间",
                    "投标（响应）文件递交截止时间",
                    "磋商响应文件递交截止时间",
                    "谈判响应文件递交截止时间",
                    "询价响应文件递交截止时间",
                    "比选文件递交截止时间",
                    "递交响应文件截止时间",
                    "递交投标文件截止时间",
                    "文件递交截止时间",
                    "文件提交截止时间",
                    "开标及投标截止时间",
                    "开标时间（投标截止时间）",
                    "截标/开标时间",
                    "投标截止时间",
                    "递交截止时间",
                    "提交截止时间",
                    "竞价截止时间",
                    "截标时间",
                    "报价截止时间",
                ],
            ),
            ("bid_opening", ["开标时间", "开启时间", "开标（开启）时间", "开标及投标截止时间", "电子投标文件解密时间", "解密时间"]),
            (
                "doc_obtain_end",
                [
                    "招标文件售卖截止时间为",
                    "招标文件获取截止时间",
                    "招标文件售卖截止时间",
                    "文件下载截止时间",
                    "采购文件获取截止时间",
                ],
            ),
        ):
            for s in iter_labeled(doc, labels):
                if (t := ctx.instant(s, pick_last=(typ == "doc_obtain_end"))):
                    out.append({"id": ctx.new_id("ddl", lot_key, typ), "type": typ, "at": t})
                    found_types.add(typ)
                    break
        if "doc_obtain_end" not in found_types:
            for s in iter_labeled(doc, [
                "招标文件获取时间",
                "获取招标文件时间",
                "文件获取时间",
                "采购文件获取时间",
                "磋商文件获取时间",
                "谈判文件获取时间",
                "询价文件获取时间",
                "招标文件发售时间",
                "文件发售时间",
                "文件下载时间",
            ]):
                if any(sep in s.text for sep in _RANGE_SEPS):
                    if (t := ctx.instant(s, pick_last=True)):
                        out.append({"id": ctx.new_id("ddl", lot_key, "doc_obtain_end"), "type": "doc_obtain_end", "at": t})
                        found_types.add("doc_obtain_end")
                        break

        # Section-scoped headings followed by "时间 / 截止时间 / 获取时间：..." blocks.
        section_mode: str | None = None
        section_has_opening = False
        for b_idx, b in enumerate(doc.blocks):
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            unit = TextUnit(text, b["index"])
            lines_with_off = list(_iter_lines_with_offsets(text))
            for line_idx, (offset_base, line) in enumerate(lines_with_off):
                stripped = line.strip()
                if SECTION.match(stripped) or _DEADLINE_SECTION_ALT_RE.match(stripped):
                    if re.search(r"获取(?:招标|采购|磋商|谈判|询价|竞价)文件", stripped):
                        section_mode = "doc_obtain"
                        section_has_opening = False
                        if "doc_obtain_end" not in found_types and (im := re.search(r"[：:]\s*(.+)$", stripped)):
                            inline_txt = im.group(1)
                            if any(sep in inline_txt for sep in _RANGE_SEPS):
                                pos_in_line = line.find(inline_txt)
                                if pos_in_line >= 0:
                                    inline_span = unit.span(offset_base + pos_in_line, offset_base + pos_in_line + len(inline_txt))
                                    if (t := ctx.instant(inline_span, pick_last=True)):
                                        out.append({"id": ctx.new_id("ddl", lot_key, "doc_obtain_end"), "type": "doc_obtain_end", "at": t})
                                        found_types.add("doc_obtain_end")
                    elif re.search(r"(?:提交(?:投标|响应)?文件|递交(?:投标|响应)?文件|响应文件递交|投标文件递交|开启|开标)(?:[、/及与]?(?:开启|开标|截止时间))?", stripped):
                        section_mode = "bid"
                        section_has_opening = bool(re.search(r"开标|开启", stripped))
                    else:
                        section_mode = None
                        section_has_opening = False
                if section_mode is not None and (tm := re.match(r"^\s*((?:截止|递交|提交|开启|开标|获取|发售|下载)?时间)\s*[：:]\s*(.*?)\s*$", line)):
                    lbl_tok = tm.group(1)
                    raw_val = tm.group(2)
                    val_start = offset_base + tm.start(2)
                    val_end = offset_base + tm.end(2)
                    val_span: Span | None = unit.span(val_start, val_end) if raw_val else None
                    if not raw_val or raw_val.rstrip().endswith(("至", "到", "~", "～", "—", "–", "-")):
                        if line_idx + 1 < len(lines_with_off):
                            nxt_off, nxt_line = lines_with_off[line_idx + 1]
                            nxt_trim = nxt_line.rstrip()
                            if nxt_trim and re.match(r"^\s*\d{4}\s*[年\-/.]", nxt_trim):
                                if raw_val:
                                    val_span = unit.span(val_start, nxt_off + len(nxt_trim))
                                else:
                                    ns = nxt_off + (len(nxt_line) - len(nxt_line.lstrip()))
                                    val_span = unit.span(ns, nxt_off + len(nxt_trim))
                        elif b_idx + 1 < len(doc.blocks) and doc.blocks[b_idx + 1]["kind"] != "table":
                            nb = doc.blocks[b_idx + 1]
                            nb_text = nb.get("text", "")
                            nb_trim = nb_text.rstrip()
                            if nb_trim and re.match(r"^\s*\d{4}\s*[年\-/.]", nb_trim):
                                if raw_val:
                                    val_span = Span(
                                        text=text[val_start:] + nb_text[:len(nb_trim)],
                                        block=b["index"],
                                        char_start=val_start,
                                        char_end=len(nb_trim),
                                        block_end=nb["index"],
                                    )
                                else:
                                    val_span = TextUnit(nb_text, nb["index"]).span(len(nb_text) - len(nb_text.lstrip()), len(nb_trim))
                    if val_span is None:
                        continue
                    if section_mode == "doc_obtain":
                        if "doc_obtain_end" not in found_types:
                            has_range = any(sep in val_span.text for sep in _RANGE_SEPS)
                            if not has_range and any(k in val_span.text for k in ("起", "开始", "发售开始")) and not any(k in val_span.text for k in ("止", "截止", "结束")):
                                continue
                            if t := ctx.instant(val_span, pick_last=has_range):
                                out.append({"id": ctx.new_id("ddl", lot_key, "doc_obtain_end"), "type": "doc_obtain_end", "at": t})
                                found_types.add("doc_obtain_end")
                    elif section_mode == "bid":
                        is_open_lbl = lbl_tok in ("开标时间", "开启时间")
                        if not is_open_lbl and "bid_submission" not in found_types:
                            if t := ctx.instant(val_span):
                                out.append({"id": ctx.new_id("ddl", lot_key, "bid_submission"), "type": "bid_submission", "at": t})
                                found_types.add("bid_submission")
                        if "bid_opening" not in found_types and (is_open_lbl or section_has_opening or "开标" in text):
                            if t := ctx.instant(val_span):
                                out.append({"id": ctx.new_id("ddl", lot_key, "bid_opening"), "type": "bid_opening", "at": t})
                                found_types.add("bid_opening")
                if "bid_submission" not in found_types:
                    for nar_pat in (
                        r"(?:投标文件递交|提交投标文件|响应文件递交|递交投标文件|投标文件提交|响应文件提交)[^。\n]{0,16}?截止(?:时间|日期)?[^。\n]{0,12}?(?:为|至)\s*([^\n。；;]+)",
                        r"于\s*(\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?[^\n。；;]{0,20}?)\s*(?:前|之前|截止)[^。\n]{0,16}?(?:递交|提交|上传|送达)",
                    ):
                        if (nm := re.search(nar_pat, line)) is not None:
                            val_span = unit.span(offset_base + nm.start(1), offset_base + nm.end(1))
                            if t := ctx.instant(val_span):
                                out.append({"id": ctx.new_id("ddl", lot_key, "bid_submission"), "type": "bid_submission", "at": t})
                                found_types.add("bid_submission")
                                break
        return out

    def _requirements(self, doc: Document, ctx: ExtractionContext, lot_key: str) -> list[dict]:
        """资格要求章节中的“（n）类别：要求”条目。"""
        _disq_stop_heads = disqualification_stop_headings()

        def _is_disq(txt: str) -> bool:
            return is_tender_disqualification_block(txt) or is_disqualification_reason_text(txt)

        start = next(
            (
                b["index"]
                for b in doc.blocks
                if b["kind"] != "table"
                and "资格" in b.get("text", "")
                and SECTION.match(b.get("text", ""))
                and not any(k in b.get("text", "") for k in ("否决", "废标", "不通过", "不合格", "无效标", "淘汰"))
            ),
            None,
        )
        if start is None:
            return []
        out = []
        blocks = doc.blocks
        idx = start + 1
        while idx < len(blocks):
            b = blocks[idx]
            text = b.get("text", "")
            if b["kind"] == "table" or SECTION.match(text):
                break
            if any(k in text.strip()[:24] for k in _disq_stop_heads):
                break
            m = re.match(r"^[（(]\s*\d+\s*[）)]\s*([^：:]{2,10})[：:]", text)
            if not m:
                idx += 1
                continue
            label = m.group(1)
            if _is_disq(label) or _is_disq(text):
                idx += 1
                continue
            kind = next((k for word, k in REQ_KINDS if word in label), "other")
            tail = text[m.end():].strip()
            if tail and not _EMPTY_REQ_TAIL_RE.fullmatch(tail):
                sp = doc.block_span(b["index"])
                if not _is_disq(sp.text):
                    out.append({"id": ctx.new_id("req", lot_key, str(b["index"])), "kind": kind,
                                "text": ctx.text(sp, confidence=0.9)})
                idx += 1
                continue
            end_block = b["index"]
            scan = idx + 1
            while scan < len(blocks):
                nb = blocks[scan]
                ntext = nb.get("text", "")
                if nb["kind"] == "table" or SECTION.match(ntext) or _TOP_REQ_HEADING_RE.match(ntext):
                    break
                nstripped = ntext.strip()
                if not nstripped or _EMPTY_REQ_TAIL_RE.fullmatch(nstripped) or any(k in nstripped[:24] for k in _disq_stop_heads):
                    break
                if _is_disq(nstripped):
                    break
                if _SUB_REQ_BLOCK_RE.match(nstripped) or len(nstripped) >= 8:
                    end_block = nb["index"]
                    scan += 1
                else:
                    break
            if end_block > b["index"]:
                joined_span = doc.join_blocks(b["index"], end_block)
                if not _is_disq(joined_span.text):
                    out.append({"id": ctx.new_id("req", lot_key, str(b["index"])), "kind": kind,
                                "text": ctx.text(joined_span, confidence=0.88)})
                idx = scan
            else:
                idx += 1
        return out

    _SUMMARY_ROW_LABEL_RE = re.compile(
        r"^(?:合计|总计|小计|汇总|总金额|预算合计|限价合计|金额合计)(?:[：:（(].*)?$"
    )
    _SUBTOTAL_ROW_LABEL_RE = re.compile(r"^小计(?:[：:（(].*)?$")
    _SUMMARY_NUMERIC_QTY_RE = re.compile(
        r"^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:[台套件批项个包只张本份套/／]+)?\s*$"
    )

    @classmethod
    def _is_summary_label(cls, raw: str | None) -> bool:
        if not raw:
            return False
        compact = re.sub(r"\s+", "", raw)
        return bool(cls._SUMMARY_ROW_LABEL_RE.match(compact))

    @classmethod
    def _is_subtotal_label(cls, raw: str | None) -> bool:
        if not raw:
            return False
        compact = re.sub(r"\s+", "", raw)
        return bool(cls._SUBTOTAL_ROW_LABEL_RE.match(compact))

    @classmethod
    def _parse_numeric_qty(cls, raw: object) -> float | None:
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        if not isinstance(raw, str):
            return None
        m = cls._SUMMARY_NUMERIC_QTY_RE.match(raw.strip())
        if not m:
            return None
        try:
            return float(m.group(1).replace(",", ""))
        except ValueError:
            return None

    @staticmethod
    def _format_cny_money_sum(vals: list[dict], *, prov_override: dict | None = None) -> dict | None:
        from decimal import Decimal

        if not vals or any(not isinstance(v, dict) or v.get("currency") != "CNY" for v in vals):
            return None
        total = sum(Decimal(str(v["value"])) for v in vals)
        if total <= 0:
            return None
        val_str = format(total.normalize(), "f")
        if "." in val_str:
            val_str = val_str.rstrip("0").rstrip(".") or "0"
        return {"value": val_str, "currency": "CNY", "prov": prov_override or vals[0]["prov"]}

    @classmethod
    def _sum_cny_lot_money(cls, lots: list[dict], field_name: str) -> dict | None:
        vals = [lt[field_name] for lt in lots if isinstance(lt.get(field_name), dict) and lt[field_name].get("currency") == "CNY"]
        if not vals or len(vals) != len(lots):
            return None
        return cls._format_cny_money_sum(vals)

    @staticmethod
    def _consortium_allowed(doc: Document) -> bool | None:
        answers = set()
        for unit in doc.units():
            text = re.sub(r"\s+", "", unit.text).rstrip("。；;.")
            if match := re.fullmatch(r"(?:本项目)?是否接受联合体(?:投标|响应)?[：:](是|否|接受|不接受)", text):
                answers.add(match[1] in {"是", "接受"})
            elif match := re.search(r"(?:^|[。；;、.．：:])(?:本项目|本次招标|本次采购)?(不接受|接受)联合体(?:投标|响应)?$", text):
                answers.add(match[1] == "接受")
        return answers.pop() if len(answers) == 1 else None

    def _lots(self, doc: Document, ctx: ExtractionContext, res: ExtractionResult) -> list[dict]:
        consortium = self._consortium_allowed(doc)
        lots: dict[str, dict] = {}
        for b in doc.blocks:
            if b["kind"] != "table":
                continue
            grid = doc.table_grid(b["index"])
            if len(grid) < 2:
                continue
            header_idx = 0
            for scan_idx in range(min(3, len(grid) - 1)):
                uniq = {(s.row, s.col): s.text.strip() for s in grid[scan_idx] if s is not None and s.text.strip()}
                if len(uniq) > 1:
                    header_idx = scan_idx
                    break
            header = [s.text if s else "" for s in grid[header_idx]]
            norm_header = [re.sub(r"\s+", "", h) for h in header]
            col = {name: i for i, name in enumerate(norm_header)}
            item_name_col = next(
                (col[k] for k in ("物资名称", "标的名称", "包名称", "采购包名称", "采购内容", "标段名称", "分包名称", "品目名称", "货物名称", "设备名称", "项目名称") if k in col),
                None,
            )
            if item_name_col is None:
                item_name_col = next(
                    (i for i, h in enumerate(norm_header) if any(k in h for k in ("物资名称", "标的名称", "包名称", "采购包名称", "采购内容", "标段名称", "分包名称", "品目名称", "货物名称", "设备名称"))),
                    None,
                )
            lot_name_col = next(
                (col[k] for k in ("标段名称", "包名称", "标包名称", "采购包名称", "分包名称", "标项名称", "标段（包）名称", "标段(包)名称") if k in col),
                None,
            )
            key_col = next(
                (col[k] for k in (
                    "采购包号", "包件号", "标包号", "包号", "标段编号", "标包编号", "分包编号", "包件编号",
                    "标段号", "分包号", "采购包", "标段", "标包", "分包", "包件", "标段（包）号", "标段(包)号", "品目号",
                ) if k in col),
                None,
            )
            if key_col is None and "序号" in col and item_name_col is not None and any(
                k in norm_header[item_name_col] for k in ("物资名称", "标的名称", "包名称", "采购包名称", "采购内容", "标段名称", "分包名称", "品目名称", "货物名称", "设备名称")
            ):
                key_col = col["序号"]
            if key_col is None or item_name_col is None:
                continue
            fee_col = next((i for i, h in enumerate(norm_header) if "招标文件售价" in h), None)
            bond_col = next((i for i, h in enumerate(norm_header) if "投标保证金" in h), None)
            bond_unit = "万元" if bond_col is not None and "万元" in norm_header[bond_col] else "元"
            lot_budget_col = next((i for i, h in enumerate(norm_header) if any(k in h for k in ("标包金额", "预算金额", "预计金额", "采购金额", "采购预算", "估算价", "概算"))), None)
            lot_budget_unit = (
                "亿元" if lot_budget_col is not None and "亿元" in norm_header[lot_budget_col]
                else ("万元" if lot_budget_col is not None and "万元" in norm_header[lot_budget_col] else ("元" if lot_budget_col is not None and "元" in norm_header[lot_budget_col] else None))
            )
            lot_mp_col = next((i for i, h in enumerate(norm_header) if any(k in h for k in ("最高限价", "控制价", "最高总价限价", "最高投标限价", "限价金额"))), None)
            lot_mp_unit = (
                "亿元" if lot_mp_col is not None and "亿元" in norm_header[lot_mp_col]
                else ("万元" if lot_mp_col is not None and "万元" in norm_header[lot_mp_col] else ("元" if lot_mp_col is not None and "元" in norm_header[lot_mp_col] else None))
            )
            from decimal import Decimal

            total_raw: str | None = None
            total_qty_val: float | None = None
            footer_budget_cell: tuple[Span, str, str, str | None] | None = None
            footer_mp_cell: tuple[Span, str, str, str | None] | None = None
            lot_budget_cells: dict[str, list[tuple[tuple[int, int], Span, str, str, str | None]]] = {}
            lot_mp_cells: dict[str, list[tuple[tuple[int, int], Span, str, str, str | None]]] = {}
            table_lot_keys: list[str] = []

            for row in grid[header_idx + 1 :]:
                first_cell = row[0] if row else None
                first = first_cell.text if first_cell else ""
                raw_key_cell = row[key_col] if (key_col < len(row) and row[key_col]) else None
                raw_key = raw_key_cell.text if raw_key_cell else ""
                name_cell = row[item_name_col] if (item_name_col < len(row) and row[item_name_col]) else None
                name_txt = name_cell.text if name_cell else ""

                summary_lbl = next(
                    (txt for txt in (first, raw_key, name_txt) if self._is_summary_label(txt)),
                    None,
                )
                if summary_lbl is not None:
                    if not self._is_subtotal_label(summary_lbl):
                        lbl_coords = {
                            (c.row, c.col)
                            for c in (first_cell, raw_key_cell, name_cell)
                            if c is not None and self._is_summary_label(c.text)
                        }
                        qcol = col.get("包件数量", col.get("数量"))
                        if qcol is not None and qcol < len(row) and (qc := row[qcol]) is not None and (qc.row, qc.col) not in lbl_coords:
                            parsed_q = self._parse_numeric_qty(qc.text)
                            if parsed_q is not None:
                                total_raw = qc.text.strip()
                                total_qty_val = parsed_q
                        if (
                            lot_budget_col is not None
                            and lot_budget_col < len(row)
                            and (bc := row[lot_budget_col]) is not None
                            and (bc.row, bc.col) not in lbl_coords
                            and not is_unit_rate_price(bc.text, header=norm_header[lot_budget_col])
                        ):
                            b_unit = None if any(u in bc.text for u in ("亿元", "万元", "元")) else lot_budget_unit
                            if (bm := parse_money(bc.text, b_unit)) is not None:
                                footer_budget_cell = (bc, bm[0], bm[1], b_unit)
                        if (
                            lot_mp_col is not None
                            and lot_mp_col < len(row)
                            and (mc := row[lot_mp_col]) is not None
                            and (mc.row, mc.col) not in lbl_coords
                            and not is_unit_rate_price(mc.text, header=norm_header[lot_mp_col])
                        ):
                            m_unit = None if any(u in mc.text for u in ("亿元", "万元", "元")) else lot_mp_unit
                            if (mm := parse_money(mc.text, m_unit)) is not None:
                                footer_mp_cell = (mc, mm[0], mm[1], m_unit)
                    continue

                if raw_key.strip() and is_footnote_or_junk_lot_key(raw_key):
                    continue
                if first.strip() and is_footnote_or_junk_lot_key(first) and (
                    not raw_key.strip()
                    or len({(c.row, c.col) for c in row if c is not None}) == 1
                ):
                    continue
                key = _normalize_tender_lot_key(raw_key) if raw_key.strip() else "1"
                if is_footnote_or_junk_lot_key(key):
                    continue
                lot = lots.setdefault(key, {"lot_key": key, "items": []})
                if key not in table_lot_keys:
                    table_lot_keys.append(key)
                if lot_name_col is not None and lot_name_col < len(row) and (ln := row[lot_name_col]) is not None:
                    lt = sanitize_lot_name(ln.text)
                    if lt and len(lt) >= 2 and not lt.isdigit() and not self._is_summary_label(lt):
                        lot.setdefault("name", ctx.text(ln))
                name = name_cell
                if name is None:
                    continue
                item = {"id": ctx.new_id("itm", key, str(len(lot["items"]))), "name": ctx.text(name)}
                if "规格型号" in col and row[col["规格型号"]]:
                    item["spec"] = ctx.text(row[col["规格型号"]])
                qcol = col.get("包件数量", col.get("数量"))
                if qcol is not None and row[qcol]:
                    unit = row[col["计量单位"]] if "计量单位" in col else None
                    if (q := ctx.quantity(row[qcol], unit)):
                        item["quantity"] = q
                lot["items"].append(item)
                if fee_col is not None and row[fee_col] and "document_fee" not in lot:
                    if (m := ctx.money(row[fee_col], default_unit="元")):
                        lot["document_fee"] = m
                if bond_col is not None and row[bond_col] and "bid_bond" not in lot:
                    if (m := ctx.money(row[bond_col], default_unit=bond_unit)):
                        lot["bid_bond"] = m
                if lot_budget_col is not None and lot_budget_col < len(row) and (bcell := row[lot_budget_col]) is not None:
                    if not is_unit_rate_price(bcell.text, header=norm_header[lot_budget_col]):
                        coord = (bcell.row, bcell.col)
                        seen_coords = {c for c, *_ in lot_budget_cells.get(key, ())}
                        if coord not in seen_coords:
                            b_unit = None if any(u in bcell.text for u in ("亿元", "万元", "元")) else lot_budget_unit
                            if (bm := parse_money(bcell.text, b_unit)) is not None:
                                lot_budget_cells.setdefault(key, []).append((coord, bcell, bm[0], bm[1], b_unit))
                if lot_mp_col is not None and lot_mp_col < len(row) and (mcell := row[lot_mp_col]) is not None:
                    if not is_unit_rate_price(mcell.text, header=norm_header[lot_mp_col]):
                        coord = (mcell.row, mcell.col)
                        seen_coords = {c for c, *_ in lot_mp_cells.get(key, ())}
                        if coord not in seen_coords:
                            m_unit = None if any(u in mcell.text for u in ("亿元", "万元", "元")) else lot_mp_unit
                            if (mm := parse_money(mcell.text, m_unit)) is not None:
                                lot_mp_cells.setdefault(key, []).append((coord, mcell, mm[0], mm[1], m_unit))

            def _reconcile_table_lot_money(
                field_name: str,
                cells_by_lot: dict[str, list[tuple[tuple[int, int], Span, str, str, str | None]]],
                footer_cell: tuple[Span, str, str, str | None] | None,
            ) -> None:
                if not cells_by_lot:
                    return
                has_multi = any(len(entries) >= 2 for entries in cells_by_lot.values())
                sum_mode = False
                if has_multi and all(
                    all(curr == "CNY" for _, _, _, curr, _ in entries)
                    for entries in cells_by_lot.values()
                ):
                    once_total = sum(Decimal(entries[0][2]) for entries in cells_by_lot.values())
                    all_total = sum(
                        Decimal(val)
                        for entries in cells_by_lot.values()
                        for _, _, val, _, _ in entries
                    )
                    if footer_cell is not None and footer_cell[2] == "CNY":
                        f_dec = Decimal(footer_cell[1])
                        if f_dec > 0:
                            all_err = abs(all_total - f_dec) / f_dec
                            once_err = abs(once_total - f_dec) / f_dec
                            if all_err <= Decimal("0.01") and all_err < once_err:
                                sum_mode = True
                    else:
                        if any(
                            len({Decimal(val) for _, _, val, _, _ in entries}) >= 2
                            for entries in cells_by_lot.values()
                            if len(entries) >= 2
                        ):
                            sum_mode = True

                single_lot_footer = (
                    len(table_lot_keys) == 1
                    and len(cells_by_lot) == 1
                    and footer_cell is not None
                    and footer_cell[2] == "CNY"
                )
                for lkey, entries in cells_by_lot.items():
                    target_lot = lots.get(lkey)
                    if target_lot is None or field_name in target_lot or not entries:
                        continue
                    if len(entries) == 1 or not sum_mode:
                        if (built := ctx.money(entries[0][1], default_unit=entries[0][4])) is not None:
                            target_lot[field_name] = built
                    else:
                        if single_lot_footer and footer_cell is not None:
                            if (built := ctx.money(footer_cell[0], default_unit=footer_cell[3])) is not None:
                                target_lot[field_name] = built
                        elif sum(Decimal(val) for _, _, val, _, _ in entries) > 0:
                            first_money = ctx.money(entries[0][1], default_unit=entries[0][4])
                            if first_money is not None:
                                summed = self._format_cny_money_sum(
                                    [{"value": val, "currency": curr, "prov": first_money["prov"]} for _, _, val, curr, _ in entries]
                                )
                                if summed is not None:
                                    target_lot[field_name] = summed

            _reconcile_table_lot_money("budget", lot_budget_cells, footer_budget_cell)
            _reconcile_table_lot_money("max_price", lot_mp_cells, footer_mp_cell)

            if total_qty_val is not None:
                got_vals = [
                    self._parse_numeric_qty(i["quantity"].get("value"))
                    for lt in lots.values()
                    for i in lt["items"]
                    if isinstance(i.get("quantity"), dict)
                ]
                if got_vals and all(v is not None for v in got_vals):
                    got = sum(v for v in got_vals if v is not None)
                    if abs(got - total_qty_val) > 1e-6:
                        res.warnings.append({"code": "QUANTITY_TOTAL_MISMATCH", "message": f"数量合计 {got} 与表中合计 {total_raw} 不一致"})
        if not lots:
            para_lots = self._paragraph_multi_lots(doc, ctx)
            if para_lots:
                lots = para_lots
        if not lots:
            lots["1"] = {"lot_key": "1"}
        for key, lot in lots.items():
            if consortium is not None:
                lot["consortium_allowed"] = consortium
            if (dl := self._deadlines(doc, ctx, key)):
                lot["deadlines"] = dl
            if (rq := self._requirements(doc, ctx, key)):
                lot["requirements"] = rq
        return list(lots.values())

    @staticmethod
    def _paragraph_multi_lots(doc: Document, ctx: ExtractionContext) -> dict[str, dict]:
        """Extract explicit paragraph-form multi-lots (e.g. '第一包：超声设备，预算金额：200万元') only when >= 2 distinct lots exist."""
        parsed: dict[str, dict] = {}
        current_key: str | None = None
        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            unit = TextUnit(text, b["index"])
            for offset_base, line in _iter_lines_with_offsets(text):
                if (m := _PARA_LOT_BLOCK_RE.match(line)):
                    tok = next((g for g in m.groups()[:2] if g), "")
                    key = _normalize_tender_lot_key(tok)
                    tail = m.group(3).strip()
                    if not tail or PLACEHOLDER_TEXT.fullmatch(tail) or re.match(r"^(?:废标|流标|终止|详见)", tail):
                        continue
                    current_key = key
                    name_part = re.split(r"[，,；;。]\s*(?:预算|采购预算|最高限价|控制价|概算|数量|简要技术要求)", tail, maxsplit=1)[0].strip()
                    lot_entry = parsed.setdefault(key, {"lot_key": key})
                    if sanitize_lot_name(name_part) and 2 <= len(name_part) <= 64 and not name_part.isdigit():
                        ns = line.find(name_part, m.start(3))
                        if ns >= 0:
                            lot_entry.setdefault("name", ctx.text(unit.span(offset_base + ns, offset_base + ns + len(name_part))))
                    if (bm := re.search(r"(?:预算金额|采购预算|预算)\s*[：:]\s*(?:人民币)?\s*([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))", line)):
                        if (money := _extract_money_or_multi_lot(ctx, unit.span(offset_base + bm.start(1), offset_base + bm.end(1)))) is not None:
                            lot_entry.setdefault("budget", money)
                    if (mm := re.search(r"(?:最高限价|招标控制价|控制价|最高投标限价)\s*[：:]\s*(?:人民币)?\s*([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))", line)):
                        if (money := _extract_money_or_multi_lot(ctx, unit.span(offset_base + mm.start(1), offset_base + mm.end(1)))) is not None:
                            lot_entry.setdefault("max_price", money)
                elif current_key is not None and current_key in parsed:
                    if re.search(r"^\s*(?:第[一二三四五六七八九十\d]+|[一二三四五六七八九十]+)[、.．]", line):
                        current_key = None
                        continue
                    lot_entry = parsed[current_key]
                    if "budget" not in lot_entry and (bm := re.search(r"(?:预算金额|采购预算|预算)\s*[：:]\s*(?:人民币)?\s*([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))", line)):
                        if (money := _extract_money_or_multi_lot(ctx, unit.span(offset_base + bm.start(1), offset_base + bm.end(1)))) is not None:
                            lot_entry["budget"] = money
                    if "max_price" not in lot_entry and (mm := re.search(r"(?:最高限价|招标控制价|控制价|最高投标限价)\s*[：:]\s*(?:人民币)?\s*([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))", line)):
                        if (money := _extract_money_or_multi_lot(ctx, unit.span(offset_base + mm.start(1), offset_base + mm.end(1)))) is not None:
                            lot_entry["max_price"] = money
        if len(parsed) < 2:
            return {}
        # Ensure at least two lots carry substantive lot names or amounts.
        substantive = sum(1 for lt in parsed.values() if "name" in lt or "budget" in lt or "max_price" in lt)
        return parsed if substantive >= 2 else {}

    def _contacts(self, doc: Document, ctx: ExtractionContext) -> list[dict]:
        """“招标人……联系方式”与“招标组织单位/代理……联系方式”小节中的联系人、电话、邮箱。"""
        out: list[dict] = []
        role = None
        cur: dict | None = None
        for b in doc.blocks:
            text = b.get("text", "")
            if b["kind"] == "table":
                break
            if "联系方式" in text and len(text) <= 30:
                if "招标人" in text and "相关方" not in text:
                    role = "buyer"
                elif "组织" in text or "代理" in text:
                    role = "agency"
                cur = None
                continue
            if role is None:
                continue
            if (m := re.search(r"联系人[：:]\s*([一-龥·]{2,4})", text)):
                cur = {"role": role, "name": m.group(1), "name_prov": ctx.prov(Span(m.group(1), b["index"], m.start(1), m.end(1)), 0.95)}
                out.append(cur)
            if cur is not None:
                if (m := MOBILE.search(text)) and "phone" not in cur and "技术支持" not in text:
                    cur["phone"] = m.group(0)
                    cur["phone_prov"] = ctx.prov(Span(m.group(0), b["index"], m.start(), m.end()), 0.95)
                if (m := EMAIL.search(text)) and "email" not in cur:
                    cur["email"] = m.group(0)
                    cur["email_prov"] = ctx.prov(Span(m.group(0), b["index"], m.start(), m.end()), 0.95)
        return out
