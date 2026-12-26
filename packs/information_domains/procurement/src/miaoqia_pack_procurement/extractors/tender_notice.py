"""招标公告解析器：面向“编号章节 + 标签：取值 + 附件包件表”结构的招标公告。

只依赖规范化文档，不依赖具体站点的页面结构；准确率以语料评测为准（mq-corpus check）。
输出 contracts/schemas/domains/procurement/notice.schema.json 中的领域字段（公共字段由平台补齐）。
"""
from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal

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
    is_junk_requirement_text,
    is_non_eligibility_slot_text,
    is_tender_disqualification_block,
)
from miaoqia.sdk.document import (
    _CROSS_BLOCK_LABEL_REJECT_RE,
    _OPT_LABEL_NUM_RE,
    Span,
    TextUnit,
    _first_nonempty_line_span,
)
from miaoqia.sdk.fingerprint import ALPHANUM_LOT_CODE_RE, is_footnote_or_junk_lot_key
from miaoqia.sdk.zh import parse_money, parse_multi_lot_money, parse_strict_grouped_decimal

from .spec_filter import is_valid_model_or_spec
from ._common import (
    CN_NUM,
    MAX_ORG_NAME_BYTES,
    PLACEHOLDER_TEXT,
    _PERF_CUE_RE,
    _eligible_buyer_block_indices,
    _iter_lines_with_offsets,
    attach_org_uscc,
    attach_procurement_category,
    attach_title_subject_categories,
    block_clause_prefix_before_span,
    clean_org_span,
    extract_buyer_and_agency,
    extract_emall_method,
    extract_lot_key_from_title_single,
    extract_multi_lot_allocations,
    extract_narrative_buyer,
    extract_published_at,
    extract_title_bracket_project_code,
    find_approval_code_span,
    find_labeled_money,
    is_implausible_service_budget,
    is_unit_rate_price,
    iter_labeled,
    narrow_code_span,
    parse_multi_lot_money_cny_with_unit,
    resolve_fallback_location,
    sanitize_lot_name,
    valid_code,
)
from miaoqia.sdk.canon.amount_policy import is_macro_total_investment_context, is_specialty_subpackage_title
from .table_grid import DOMTableGridParser, KvTableReader, _clean_kv_label
from .notice_title import FULL_TENDER_TITLE, NOT_TENDER, TENDER_MARK, primary_title

NOTICE_CODE_LABELS = ["招标编号", "项目编号", "采购编号"]
TIER1_BUDGET_LABELS = [
    "本次招标建安工程造价", "本次招标预算金额", "本次招标预算", "本次招标估算价", "本次招标概算",
    "本次采购预算", "本标段概算投资", "标段概算投资",
    "含税采购预算金额", "不含税采购预算金额", "采购项目预算", "采购预算金额", "招标预算金额", "项目预算金额",
    "预算总金额", "预算金额", "采购预算", "项目预算", "预算价", "发包价",
    "预估含税总金额", "预估不含税总金额",
    "合同估算价", "招标估算价", "招标建安工程造价",
    "预计采购金额", "预算审核价",
]
TIER2_BUDGET_LABELS = ["建安工程造价"]
TIER3_BUDGET_LABELS: list[str] = []
# Macro parent capex labels (项目总投资/工程概算/投资估算) are dropped from tender budget slots in Wave B.
BUDGET_LABELS = [*TIER1_BUDGET_LABELS, *TIER2_BUDGET_LABELS]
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
REQ_KINDS = [
    ("联合体", "consortium"),
    ("失信", "credit"),
    ("行贿", "credit"),
    ("犯罪记录", "credit"),
    ("信用", "credit"),
    ("信誉", "credit"),
    ("设计资质", "qualification"),
    ("施工资质", "qualification"),
    ("营业范围", "qualification"),
    ("特定资格", "qualification"),
    ("安全生产许可证", "qualification"),
    ("项目总负责人", "personnel"),
    ("项目负责人", "personnel"),
    ("项目经理", "personnel"),
    ("设计负责人", "personnel"),
    ("施工负责人", "personnel"),
    ("建造师", "personnel"),
    ("专职安全生产管理人员", "personnel"),
    ("业绩", "performance"),
    ("财务", "financial"),
    ("质量", "quality"),
    ("安全", "quality"),
    ("资质", "qualification"),
    ("许可证", "qualification"),
    ("资格", "qualification"),
    ("人员", "personnel"),
    ("授权", "authorization"),
]
MOBILE = re.compile(r"1[3-9]\d{9}|0\d{2,3}-?\d{7,8}")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
DATE_ONLY = re.compile(r"^(?:\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{4}-\d{1,2}-\d{1,2})$")
_RANGE_SEPS = ("至", "到", "~", "～", "—", "–", "-")
_EMPTY_REQ_TAIL_RE = re.compile(r"^[/／;；。、,，\-—_无暂无略详见附件\s]*$")
_SUB_REQ_BLOCK_RE = re.compile(
    r"^(?:\d+\.\d+(?:\.\d+)?|\d+[)）]|[\u2460-\u2473]|[a-zA-Z][)）.]|[（(](?:[一二三四五六七八九十甲乙丙丁]+|\d+)[）)])"
)
_TOP_REQ_HEADING_RE = re.compile(r"^[（(]\s*\d+\s*[）)]\s*[^：:]{2,14}[：:]")
_CN_TOP_SECTION_RE = re.compile(r"^[一二三四五六七八九十]+[、.．]\s*\S")
_BRACKET_ELIG_SECTION_RE = re.compile(r"^【[^】]*资格[^】]*】")
_UNCHECKED_BOX_RE = re.compile(r"^[□☐]\s*")
_DECIMAL_CLAUSE_RE = re.compile(r"^[☑✓✔√■]?\s*(\d+\.\d+(?:\.\d+)*)\s*(.+)$")
_CN_SUBHEADING_RE = re.compile(r"^[（(][一二三四五六七八九十]+[）)]")
_PROCEDURAL_ELIG_RE = re.compile(r"^(?:本次招标)?资格审查(?:方式)?(?:采用|实行|为)?\s*资格(?:后审|预审)(?:的方式)?[。；;]?$")
_ZCY_REQ_HEADING_RE = re.compile(r"^(\d+)[.．、](?!\d)\s*(.+)$", re.DOTALL)
_ELIG_TABLE_LOT_HDR_RE = re.compile(
    r"^(?:包号|标段|标段号|标包|标包号|分包|分包号|采购包"
    r"|关联标的(?:/标包)?(?:/标段)?|适用标段|适用标包|对应标段|对应标包|标的/标包/标段)$"
)
_ELIG_TABLE_REQ_HDR_RE = re.compile(r"资格|资质|条件|要求|业绩|信用|信誉|项目经理|项目负责人|财务")
_ELIG_TABLE_SEQ_HDR_RE = re.compile(r"^(?:序号|编号|项号|条目)$")
_ELIG_TABLE_CONTENT_HDR_RE = re.compile(r"^(?:内容|具体内容|要求内容|资格要求内容|主要内容|具体要求)$")
_ELIG_TABLE_ALL_LOTS_RE = re.compile(r"^(?:全部|所有|全部标段|全部标包|所有标段|所有标包|通用|均适用|/|—|-)$")
_ELIG_TABLE_JUNK_CELL_RE = re.compile(
    r"^(?:\d+(?:\.\d+)?|序号|编号|项号|内容|要求|备注|说明|标的|标段|标包|关联标的(?:/标包)?(?:/标段)?)$"
)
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
    version = "0.5.30"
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
        target_lot_key = extract_lot_key_from_title_single(title.text)
        attach_title_subject_categories(ctx, fact, title)
        attach_procurement_category(doc, fact, title)
        if self._valid_code(code := narrow_code_span(self._notice_code(doc))):
            fact["notice_code"] = ctx.text(code)
        if (method := self._method(doc, title)) is not None:
            fact["method"] = method
        code_span = narrow_code_span(doc.find_labeled(["采购项目编号", "项目编号", "采购编号", "工程编号", "交易编号"], skip_horizontal_table_headers=True))
        if not self._valid_code(code_span):
            code_span = narrow_code_span(extract_title_bracket_project_code(doc))
        if self._valid_code(code_span):
            fact["project_code"] = ctx.text(code_span)
        buyer_span, agency_span = extract_buyer_and_agency(doc, title_text=title.text)
        if buyer_span is not None:
            fact["buyer"] = ctx.org(buyer_span)
            attach_org_uscc(doc, ctx, fact["buyer"], span=buyer_span)
        if agency_span is not None:
            fact["agency"] = ctx.org(agency_span)
            attach_org_uscc(doc, ctx, fact["agency"], span=agency_span)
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
        mp_span, mp_unit = find_labeled_money(doc, MAX_PRICE_LABELS, allow_multi_lot=True, allow_next_block=True, target_lot_key=target_lot_key)
        if mp_span is not None and not is_unit_rate_price(mp_span.text, block_prefix=block_clause_prefix_before_span(doc, mp_span)) and (mp := _extract_money_or_multi_lot(ctx, mp_span, mp_unit)) is not None:
            fact["max_price"] = mp
            max_price_obj = mp
        bgt_span, bgt_unit = find_labeled_money(doc, TIER1_BUDGET_LABELS, allow_multi_lot=True, allow_next_block=True, target_lot_key=target_lot_key)
        bgt_is_macro = False
        if bgt_span is None:
            bgt_span, bgt_unit = find_labeled_money(doc, TIER2_BUDGET_LABELS, allow_multi_lot=True, allow_next_block=True, target_lot_key=target_lot_key)
            bgt_is_macro = bgt_span is not None
        if bgt_span is None and TIER3_BUDGET_LABELS:
            bgt_span, bgt_unit = find_labeled_money(doc, TIER3_BUDGET_LABELS, allow_multi_lot=True, allow_next_block=True, target_lot_key=target_lot_key)
            bgt_is_macro = bgt_span is not None
        if bgt_span is not None and not is_unit_rate_price(bgt_span.text, block_prefix=block_clause_prefix_before_span(doc, bgt_span)) and (m := _extract_money_or_multi_lot(ctx, bgt_span, bgt_unit)) is not None:
            label_txt = ""
            blk_txt = ""
            if 0 <= bgt_span.block < len(doc.blocks):
                blk = doc.blocks[bgt_span.block]
                if blk.get("kind") == "table":
                    rows = blk.get("rows") or []
                    r_i, c_i = getattr(bgt_span, "row", None), getattr(bgt_span, "col", None)
                    if r_i is not None and c_i is not None and 0 <= r_i < len(rows) and 0 <= c_i < len(rows[r_i]):
                        label_txt = " ".join(
                            (rows[r_i][prev_c].get("text") or "").strip()
                            for prev_c in range(max(0, c_i - 2), c_i)
                            if isinstance(rows[r_i][prev_c], dict)
                        )
                        blk_txt = rows[r_i][c_i].get("text") or ""
                else:
                    blk_txt = blk.get("text") or ""
            pre = blk_txt[max(0, bgt_span.char_start - 80) : bgt_span.char_start]
            post = blk_txt[bgt_span.char_end : bgt_span.char_end + 24]
            reject_macro = is_macro_total_investment_context(label_txt, pre, post)
            if not reject_macro and bgt_is_macro and is_specialty_subpackage_title(title.text):
                try:
                    if Decimal(str(m["value"])) >= Decimal("50000000"):
                        reject_macro = True
                except Exception:
                    pass
            if not reject_macro and bgt_is_macro and max_price_obj is not None:
                try:
                    mp_val = Decimal(str(max_price_obj["value"]))
                    if mp_val > 0 and Decimal(str(m["value"])) > mp_val * Decimal("2"):
                        reject_macro = True
                except Exception:
                    pass
            if not reject_macro and not is_implausible_service_budget(m, title.text, max_price_obj):
                fact["budget"] = m
        loc_span = find_region_span(doc, buyer_span=buyer_span)
        if loc_span is None:
            loc_span = find_title_region_span(doc, title)
        if loc_span is None:
            loc_span = find_buyer_region_span(doc, buyer_span)
        source_area_span = find_source_area_region_span(doc) if loc_span is None else None
        approval_code_span = find_approval_code_span(doc) if loc_span is None else None
        if (
            loc := resolve_fallback_location(
                doc,
                ctx,
                loc_span=loc_span,
                project_code_span=code_span if self._valid_code(code_span) else None,
                title_span=title,
                source_area_span=source_area_span,
                approval_code_span=approval_code_span,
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
        from ..invariants import NoticeInvariantSpec

        NoticeInvariantSpec.enforce_notice_money_invariants(fact)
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
        emall_m = extract_emall_method(title.text) if title is not None else None
        if (s := doc.find_labeled(["招标方式", "采购方式"])) and (method := unique(s.text)):
            if emall_m is not None and method in ("comparison", "inquiry", "other", "direct"):
                return emall_m
            return method
        if title is not None:
            tm = unique(title.text)
            if emall_m is not None and (tm is None or tm in ("comparison", "inquiry", "other", "direct")):
                return emall_m
            return tm
        return None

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
        if end <= mark:
            return None
        sp = doc.join_blocks(mark + 1, end)
        st = (sp.text or "").strip() if sp is not None else ""
        if len(st) < 4 or st.isdigit() or not any("\u4e00" <= ch <= "\u9fff" or ch.isalpha() for ch in st):
            return None
        return sp

    def _owner(self, doc: Document) -> Span | None:
        eligible = _eligible_buyer_block_indices(doc)
        for u in doc.units():
            if u.block not in eligible:
                continue
            for m in re.finditer(r"建设单位(?:为|：|:)\s*([^，,。；;（(]{4,40})", u.text):
                if _PERF_CUE_RE.search(u.text[max(0, m.start() - 60) : m.start()]):
                    continue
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
        name_colon_re = re.compile(rf"^{_OPT_LABEL_NUM_RE}(?:单位)?名\s*称[：:]$")
        in_section = False
        for idx, b in enumerate(doc.blocks):
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            if start_re.search(text):
                in_section = True
                continue
            if in_section:
                if (m := name_re.match(text)):
                    return TextUnit(text, b["index"]).span(m.start(1), m.end(1))
                elif name_colon_re.match(re.sub(r"[\s\u3000]+", "", text)):
                    blanks_skipped = 0
                    for off in range(1, 4):
                        if idx + off >= len(doc.blocks):
                            break
                        nxt_b = doc.blocks[idx + off]
                        if nxt_b["kind"] == "table":
                            break
                        raw_nxt = nxt_b.get("text", "")
                        if not raw_nxt.strip():
                            blanks_skipped += 1
                            if blanks_skipped > 2:
                                break
                            continue
                        if stop_re.search(raw_nxt):
                            break
                        cand = _first_nonempty_line_span(raw_nxt, nxt_b["index"])
                        if cand is None or _CROSS_BLOCK_LABEL_REJECT_RE.match(cand.text):
                            break
                        return cand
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
                if (t := ctx.instant(s, pick_last=(typ == "doc_obtain_end"), end_of_day=(typ == "doc_obtain_end"))):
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
                    if (t := ctx.instant(s, pick_last=True, end_of_day=True)):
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
                                    if (t := ctx.instant(inline_span, pick_last=True, end_of_day=True)):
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
                            if t := ctx.instant(val_span, pick_last=has_range, end_of_day=True):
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
        bid_sub_row = next((d for d in out if d.get("type") == "bid_submission" and isinstance(d.get("at"), dict)), None)
        if bid_sub_row is not None:
            try:
                bid_dt = datetime.fromisoformat(str(bid_sub_row["at"]["value"]).replace("Z", "+00:00"))
                for d in out:
                    if d.get("type") == "doc_obtain_end" and isinstance(d.get("at"), dict) and d["at"].get("precision") == "day":
                        doc_dt = datetime.fromisoformat(str(d["at"]["value"]).replace("Z", "+00:00"))
                        if doc_dt > bid_dt:
                            d["at"] = {**d["at"], "value": bid_sub_row["at"]["value"]}
            except (ValueError, TypeError, KeyError):
                pass
        return out

    def _requirements(
        self, doc: Document, ctx: ExtractionContext, lot_key: str, lot_obj: dict | None = None
    ) -> list[dict]:
        """资格要求章节中的条目：支持 (n)类别、3.1.1/3.3/3.4、政采 1./2./3. 及表格资格要求。"""
        _disq_stop_heads = disqualification_stop_headings()

        lot_group_num = lot_key.split("-", 1)[0] if "-" in lot_key else lot_key
        lot_scope_tokens: set[str] = set()

        def _add_scope_token(raw_tok: object) -> None:
            if not isinstance(raw_tok, str):
                return
            norm_tok = re.sub(r"\s+", "", raw_tok)
            if not norm_tok:
                return
            lot_scope_tokens.add(norm_tok)
            stripped_tag = re.sub(r"^【[^】]+】", "", norm_tok)
            if stripped_tag:
                lot_scope_tokens.add(stripped_tag)

        if isinstance(lot_obj, dict):
            _add_scope_token((lot_obj.get("name") or {}).get("value") if isinstance(lot_obj.get("name"), dict) else None)
            for it in lot_obj.get("items") or ():
                if isinstance(it, dict) and isinstance(it.get("name"), dict):
                    _add_scope_token(it["name"].get("value"))

        def _matches_lot_scope(raw_lk: str) -> bool:
            raw_norm = re.sub(r"\s+", "", raw_lk)
            if not raw_norm or _ELIG_TABLE_ALL_LOTS_RE.fullmatch(raw_norm):
                return True
            if not is_footnote_or_junk_lot_key(raw_lk) and (
                _TENDER_LOT_KEY_STRIP_RE.fullmatch(raw_norm)
                or ALPHANUM_LOT_CODE_RE.fullmatch(raw_norm.upper() if raw_norm.isascii() else raw_norm)
                or re.fullmatch(r"\d+(?:-\d+)?", raw_norm)
            ):
                norm_k = _normalize_tender_lot_key(raw_lk)
                return norm_k == lot_key or ("-" in lot_key and norm_k == lot_group_num)
            m_tag = re.match(r"^【\s*(\d+)\s*】", raw_norm)
            if m_tag and lot_group_num.isdigit():
                return m_tag.group(1) == lot_group_num
            if not lot_scope_tokens:
                return True
            return any(
                raw_norm == tok
                or (len(raw_norm) >= 4 and len(tok) >= 4 and (raw_norm in tok or tok in raw_norm))
                for tok in lot_scope_tokens
            )

        def _is_disq(txt: str) -> bool:
            return is_tender_disqualification_block(txt) or is_disqualification_reason_text(txt)

        def _is_bad_req(txt: str) -> bool:
            return _is_disq(txt) or is_junk_requirement_text(txt) or is_non_eligibility_slot_text(txt)

        def _classify_req_kind(label: str, full_text: str = "") -> str:
            for word, k in REQ_KINDS:
                if word in label:
                    return k
            if full_text:
                for word, k in REQ_KINDS:
                    if word in full_text:
                        return k
                if "第二十二条" in full_text or "资格" in full_text or "营业执照" in full_text:
                    return "qualification"
            return "other"

        def _is_top_section_end(txt: str, start_is_cn: bool) -> bool:
            stripped = txt.strip()
            if _BRACKET_ELIG_SECTION_RE.match(stripped):
                return False
            if stripped.startswith("【") and stripped.endswith("】") and len(stripped) <= 30:
                return True
            if start_is_cn:
                return bool(_CN_TOP_SECTION_RE.match(stripped))
            return bool(SECTION.match(stripped))

        def _extract_table_requirements(table_block: dict) -> list[dict]:
            pgrid = DOMTableGridParser.parse_block(doc, table_block["index"])
            if not pgrid.rows:
                return []
            tbl_reqs: list[dict] = []
            r0_cells = [c for c in pgrid.rows[0] if c is not None and c.text.strip()]
            r0_origins = {(c.origin_row, c.origin_col) for c in r0_cells}
            banner_text = ""
            hdr_row_idx = 0
            if len(r0_origins) == 1 and len(pgrid.rows[0]) >= 2 and len(pgrid.rows) >= 3:
                banner_text = _clean_kv_label(r0_cells[0].text)
                hdr_row_idx = 1
            data_start = hdr_row_idx + 1

            # 1. Check horizontal multi-column eligibility table (header row with req/lot columns)
            hdr_row = pgrid.rows[hdr_row_idx]
            hdr_texts = [_clean_kv_label(c.text) if c is not None else "" for c in hdr_row]
            all_th = bool(hdr_row) and all(c.is_header for c in hdr_row if c is not None and c.text.strip())
            lot_col = next((i for i, h in enumerate(hdr_texts) if _ELIG_TABLE_LOT_HDR_RE.fullmatch(h)), None)
            banner_has_req = bool(banner_text and _ELIG_TABLE_REQ_HDR_RE.search(banner_text))
            req_cols: list[tuple[int, str]] = []
            for i, h in enumerate(hdr_texts):
                if i == lot_col or not h or _ELIG_TABLE_SEQ_HDR_RE.fullmatch(h):
                    continue
                if _ELIG_TABLE_REQ_HDR_RE.search(h):
                    cell = hdr_row[i]
                    if cell is not None:
                        req_cols.append((i, cell.text.strip()))
                elif banner_has_req and _ELIG_TABLE_CONTENT_HDR_RE.fullmatch(h):
                    req_cols.append((i, banner_text))

            if (
                req_cols
                and (len(hdr_texts) >= 3 or all_th or lot_col is not None or bool(banner_text))
                and len(pgrid.rows) >= data_start + 1
            ):
                # Guard against KV table row0 where right cell of a req label is a long sentence
                looks_kv_row = (
                    not banner_text
                    and not all_th
                    and lot_col is None
                    and len(hdr_texts) == 2
                    and _ELIG_TABLE_REQ_HDR_RE.search(hdr_texts[0]) is not None
                )
                if not looks_kv_row:
                    for r in range(data_start, len(pgrid.rows)):
                        row = pgrid.rows[r]
                        if lot_col is not None and lot_col < len(row) and row[lot_col] is not None:
                            raw_lk = row[lot_col].text.strip()
                            if raw_lk and not _matches_lot_scope(raw_lk):
                                continue
                        for ci, hdr_lbl in req_cols:
                            cell = row[ci] if ci < len(row) else None
                            if cell is None or cell.origin_row != r or cell.origin_col != ci:
                                continue
                            val = cell.text.strip()
                            if (
                                not val
                                or len(val) <= 2
                                or _EMPTY_REQ_TAIL_RE.fullmatch(val)
                                or _ELIG_TABLE_JUNK_CELL_RE.fullmatch(val)
                                or _is_disq(hdr_lbl)
                                or _is_bad_req(val)
                            ):
                                continue
                            tbl_reqs.append({
                                "id": ctx.new_id("req", lot_key, f"{table_block['index']}_{r}_{ci}"),
                                "kind": _classify_req_kind(hdr_lbl, val),
                                "text": ctx.text(cell.span, confidence=0.88),
                            })
                    return tbl_reqs

            if banner_text:
                return []

            # 2. KV eligibility table (2-col or multi-pair KV rows)
            for r, c, k_cell, v_cell in KvTableReader.iter_kv_pairs(pgrid):
                lbl = _clean_kv_label(k_cell.text)
                if not lbl or _is_disq(lbl):
                    continue
                if re.search(r"时间|期限|日期|网址|网站|链接|地址|地点|递交|上传|下载|发售|获取|开标|方式|联系|电话|公告发布|发布日期", lbl):
                    continue
                if not any(w in lbl for w in ("资格", "资质", "条件", "要求", "业绩", "信用", "信誉", "负责人", "项目经理", "财务", "联合体", "安全")):
                    continue
                val = v_cell.text.strip()
                if not val or _EMPTY_REQ_TAIL_RE.fullmatch(val) or _is_bad_req(val):
                    continue
                tbl_reqs.append({
                    "id": ctx.new_id("req", lot_key, f"{table_block['index']}_{r}_{c}"),
                    "kind": _classify_req_kind(lbl, val),
                    "text": ctx.text(v_cell.span, confidence=0.88),
                })
            return tbl_reqs

        def _is_elig_heading(blk: dict) -> bool:
            if blk["kind"] == "table":
                return False
            txt = (blk.get("text") or "").strip()
            if (
                "资格" not in txt
                or len(txt) > 40
                or txt.endswith(("。", "；", ";"))
                or re.search(r"详?见[“\"「『]?[^”\"」』]*资格", txt)
                or any(k in txt for k in ("否决", "废标", "不通过", "不合格", "无效标", "淘汰"))
            ):
                return False
            return True

        start_block = next(
            (
                b
                for b in doc.blocks
                if _is_elig_heading(b)
                and (_CN_TOP_SECTION_RE.match((b.get("text") or "").strip()) or _BRACKET_ELIG_SECTION_RE.match((b.get("text") or "").strip()))
            ),
            None,
        ) or next(
            (
                b
                for b in doc.blocks
                if _is_elig_heading(b) and SECTION.match((b.get("text") or "").strip())
            ),
            None,
        )
        out: list[dict] = []
        if start_block is None:
            # Fallback: extract explicit eligibility KV/multi-lot tables even when section heading is absent
            for b in doc.blocks:
                if b["kind"] == "table":
                    out.extend(_extract_table_requirements(b))
            return out

        start_is_cn = bool(_CN_TOP_SECTION_RE.match(start_block.get("text", "").strip()))
        blocks = doc.blocks
        idx = start_block["index"] + 1
        while idx < len(blocks):
            b = blocks[idx]
            text = b.get("text", "")
            if b["kind"] == "table":
                out.extend(_extract_table_requirements(b))
                idx += 1
                continue
            if _is_top_section_end(text, start_is_cn):
                break
            stripped = text.strip()
            if any(k in stripped[:24] for k in _disq_stop_heads):
                break

            # Skip unchecked checkbox template clauses ("□3.3 ...", "□3.5 ...", "□3.6 ...《\n中小企业声明函》。")
            if _UNCHECKED_BOX_RE.match(stripped):
                idx += 1
                while idx < len(blocks):
                    nb = blocks[idx]
                    ntext = nb.get("text", "")
                    nstripped = ntext.strip()
                    if (
                        nb["kind"] == "table"
                        or not nstripped
                        or _is_top_section_end(ntext, start_is_cn)
                        or _UNCHECKED_BOX_RE.match(nstripped)
                        or _DECIMAL_CLAUSE_RE.match(nstripped)
                        or _CN_SUBHEADING_RE.match(nstripped)
                        or _TOP_REQ_HEADING_RE.match(nstripped)
                        or _ZCY_REQ_HEADING_RE.match(nstripped)
                        or any(k in nstripped[:24] for k in _disq_stop_heads)
                    ):
                        break
                    idx += 1
                continue

            # Pattern 1: （n）类别：... or (n) 类别：...
            m_paren = re.match(r"^[（(]\s*\d+\s*[）)]\s*([^：:]{2,14})[：:]", stripped)
            if m_paren:
                label = m_paren.group(1)
                if _is_disq(label) or _is_disq(stripped):
                    idx += 1
                    continue
                kind = _classify_req_kind(label, stripped)
                tail = stripped[m_paren.end():].strip()
                if tail and not _EMPTY_REQ_TAIL_RE.fullmatch(tail):
                    sp = doc.block_span(b["index"])
                    if not _is_bad_req(sp.text):
                        out.append({"id": ctx.new_id("req", lot_key, str(b["index"])), "kind": kind,
                                    "text": ctx.text(sp, confidence=0.9)})
                    idx += 1
                    continue
                end_block = b["index"]
                scan = idx + 1
                while scan < len(blocks) and (scan - idx) <= 8:
                    nb = blocks[scan]
                    ntext = nb.get("text", "")
                    if nb["kind"] == "table" or _is_top_section_end(ntext, start_is_cn) or _TOP_REQ_HEADING_RE.match(ntext):
                        break
                    nstripped = ntext.strip()
                    if (
                        not nstripped
                        or _UNCHECKED_BOX_RE.match(nstripped)
                        or _DECIMAL_CLAUSE_RE.match(nstripped)
                        or _CN_SUBHEADING_RE.match(nstripped)
                        or re.match(r"^[（(]\s*\d+\s*[）)]", nstripped)
                        or _EMPTY_REQ_TAIL_RE.fullmatch(nstripped)
                        or any(k in nstripped[:24] for k in _disq_stop_heads)
                    ):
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
                    if not _is_bad_req(joined_span.text):
                        out.append({"id": ctx.new_id("req", lot_key, str(b["index"])), "kind": kind,
                                    "text": ctx.text(joined_span, confidence=0.88)})
                    idx = scan
                else:
                    idx += 1
                continue

            # Pattern 2: Decimal clauses (e.g. ☑3.1 ..., 3.1.1 设计资质：..., 3.7 拟派项目负责人... (colonless))
            m_dec = _DECIMAL_CLAUSE_RE.match(stripped)
            if m_dec:
                sec_num, body = m_dec.group(1), (m_dec.group(2) or "").strip()
                c_indices = [p for ch in ("：", ":") if (p := body.find(ch)) >= 0]
                colon_pos = min(c_indices) if c_indices else -1
                if 0 < colon_pos <= 24:
                    dec_label = body[:colon_pos].strip()
                    dec_tail = body[colon_pos + 1 :].strip()
                else:
                    colon_pos = -1
                    dec_label = body
                    dec_tail = ""
                if _is_disq(dec_label) or _is_disq(stripped) or _PROCEDURAL_ELIG_RE.match(body):
                    idx += 1
                    continue
                next_blk = blocks[idx + 1] if idx + 1 < len(blocks) else None
                next_str = next_blk.get("text", "").strip() if isinstance(next_blk, dict) and next_blk.get("kind") != "table" else ""
                m_next_dec = _DECIMAL_CLAUSE_RE.match(next_str)
                # Skip parent wrapper headings ("3.1 投标人须具备：" / "4.2 要求投标人须具备以下条件：")
                if (
                    (m_next_dec and m_next_dec.group(1).startswith(sec_num + "."))
                    or (
                        stripped.endswith(("：", ":"))
                        and (
                            bool(_TOP_REQ_HEADING_RE.match(next_str))
                            or bool(re.search(r"(?:具备|满足|符合)(?:以下|下列|如下)(?:条件|要求|资格)[：:]$", stripped))
                            or (not dec_tail and bool(_CN_SUBHEADING_RE.match(next_str)))
                        )
                    )
                ):
                    idx += 1
                    continue
                if colon_pos > 0 and dec_tail and _EMPTY_REQ_TAIL_RE.fullmatch(dec_tail):
                    idx += 1
                    continue
                kind = _classify_req_kind(dec_label, stripped)
                # Gather continuation child blocks (e.g., ①②③ or wrapped PDF lines like [39]+[40]) up to 8 blocks
                end_block = b["index"]
                scan = idx + 1
                while scan < len(blocks) and (scan - idx) <= 8:
                    nb = blocks[scan]
                    ntext = nb.get("text", "")
                    if nb["kind"] == "table" or _is_top_section_end(ntext, start_is_cn):
                        break
                    nstripped = ntext.strip()
                    if (
                        not nstripped
                        or _UNCHECKED_BOX_RE.match(nstripped)
                        or _DECIMAL_CLAUSE_RE.match(nstripped)
                        or _CN_SUBHEADING_RE.match(nstripped)
                        or _TOP_REQ_HEADING_RE.match(nstripped)
                        or _EMPTY_REQ_TAIL_RE.fullmatch(nstripped)
                        or any(k in nstripped[:24] for k in _disq_stop_heads)
                    ):
                        break
                    if _is_disq(nstripped):
                        break
                    if (
                        nstripped.startswith("注")
                        or _SUB_REQ_BLOCK_RE.match(nstripped)
                        or (len(nstripped) >= 4 and (dec_tail or colon_pos == -1 or scan == idx + 1))
                    ):
                        if nstripped.startswith("注") and scan > idx + 1:
                            break
                        end_block = nb["index"]
                        scan += 1
                    else:
                        break
                span = doc.block_span(b["index"]) if end_block == b["index"] else doc.join_blocks(b["index"], end_block)
                # Ensure non-empty substance beyond a bare stub heading
                if colon_pos > 0:
                    has_substance = bool(dec_tail and not _EMPTY_REQ_TAIL_RE.fullmatch(dec_tail)) or end_block > b["index"]
                else:
                    has_substance = (len(body) >= 10 and not _EMPTY_REQ_TAIL_RE.fullmatch(body)) or end_block > b["index"]
                if has_substance and not _is_bad_req(span.text):
                    out.append({"id": ctx.new_id("req", lot_key, str(b["index"])), "kind": kind,
                                "text": ctx.text(span, confidence=0.88)})
                idx = scan if end_block > b["index"] else idx + 1
                continue

            # Pattern 3: ZCY/bracket eligibility Arabic clauses ("1. 满足...", "2. 落实...", "3. 本项目的特定资格要求：...")
            allow_zcy = start_is_cn or bool(_BRACKET_ELIG_SECTION_RE.match(start_block.get("text", "").strip()))
            m_zcy = _ZCY_REQ_HEADING_RE.match(stripped) if allow_zcy else None
            if m_zcy:
                zcy_body = m_zcy.group(2).strip()
                if not zcy_body or _EMPTY_REQ_TAIL_RE.fullmatch(zcy_body) or _is_disq(zcy_body):
                    idx += 1
                    continue
                lbl_part, colon_sep, tail_part = zcy_body.partition("：")
                if not colon_sep:
                    lbl_part, colon_sep, tail_part = zcy_body.partition(":")
                kind = _classify_req_kind(lbl_part, zcy_body)
                tail_s = tail_part.strip()
                is_empty_colon_head = bool(colon_sep) and (not tail_s or bool(_EMPTY_REQ_TAIL_RE.fullmatch(tail_s)))
                if is_empty_colon_head:
                    end_block = b["index"]
                    scan = idx + 1
                    # If tail is explicit placeholder ("：无" / "：/"), only extend for numbered sub-bullets, never prose
                    explicit_placeholder = bool(tail_s) and bool(_EMPTY_REQ_TAIL_RE.fullmatch(tail_s))
                    while scan < len(blocks) and (scan - idx) <= 8:
                        nb = blocks[scan]
                        ntext = nb.get("text", "")
                        if nb["kind"] == "table" or _is_top_section_end(ntext, start_is_cn) or _ZCY_REQ_HEADING_RE.match(ntext.strip()):
                            break
                        nstripped = ntext.strip()
                        if (
                            not nstripped
                            or _TOP_REQ_HEADING_RE.match(nstripped)
                            or _UNCHECKED_BOX_RE.match(nstripped)
                            or _DECIMAL_CLAUSE_RE.match(nstripped)
                            or _EMPTY_REQ_TAIL_RE.fullmatch(nstripped)
                            or _is_disq(nstripped)
                            or any(k in nstripped[:24] for k in _disq_stop_heads)
                        ):
                            break
                        if _SUB_REQ_BLOCK_RE.match(nstripped) or (not explicit_placeholder and len(nstripped) >= 6):
                            end_block = nb["index"]
                            scan += 1
                        else:
                            break
                    if end_block > b["index"]:
                        joined_span = doc.join_blocks(b["index"], end_block)
                        if not _is_bad_req(joined_span.text):
                            out.append({"id": ctx.new_id("req", lot_key, str(b["index"])), "kind": kind,
                                        "text": ctx.text(joined_span, confidence=0.88)})
                        idx = scan
                    else:
                        idx += 1
                    continue
                end_block = b["index"]
                scan = idx + 1
                while scan < len(blocks) and (scan - idx) <= 6:
                    nb = blocks[scan]
                    ntext = nb.get("text", "")
                    if nb["kind"] == "table" or _is_top_section_end(ntext, start_is_cn):
                        break
                    nstripped = ntext.strip()
                    if (
                        _ZCY_REQ_HEADING_RE.match(nstripped)
                        or _TOP_REQ_HEADING_RE.match(nstripped)
                        or _UNCHECKED_BOX_RE.match(nstripped)
                        or _DECIMAL_CLAUSE_RE.match(nstripped)
                    ):
                        break
                    if not nstripped or _EMPTY_REQ_TAIL_RE.fullmatch(nstripped) or _is_disq(nstripped) or any(k in nstripped[:24] for k in _disq_stop_heads):
                        break
                    if _SUB_REQ_BLOCK_RE.match(nstripped):
                        end_block = nb["index"]
                        scan += 1
                    else:
                        break
                span = doc.block_span(b["index"]) if end_block == b["index"] else doc.join_blocks(b["index"], end_block)
                chained_spans: list[Span] = []
                if end_block == b["index"] and re.search(r"[；;。]\s*(?=[2-9]\d*[.、．](?!\d)|注[：:])", text):
                    split_pts = [0]
                    for sm in re.finditer(r"(?<=[；;。])\s*(?=(?:\d+[.、．](?!\d)|注[：:]))", text):
                        split_pts.append(sm.start())
                    split_pts.append(len(text))
                    for si in range(len(split_pts) - 1):
                        ss, se = split_pts[si], split_pts[si + 1]
                        while ss < se and (text[ss].isspace() or text[ss] in "；;"):
                            ss += 1
                        while se > ss and (text[se - 1].isspace() or text[se - 1] in "；;"):
                            se -= 1
                        if ss >= se:
                            continue
                        sub_txt = text[ss:se]
                        if sub_txt.startswith("注"):
                            continue
                        sub_sp = Span(text=sub_txt, block=b["index"], char_start=ss, char_end=se)
                        if doc.quote(sub_sp.locator()) == sub_sp.text:
                            chained_spans.append(sub_sp)
                if len(chained_spans) >= 2:
                    for sub_idx, sub_sp in enumerate(chained_spans):
                        if _is_bad_req(sub_sp.text):
                            continue
                        sub_m = _ZCY_REQ_HEADING_RE.match(sub_sp.text)
                        sub_body = sub_m.group(2).strip() if sub_m else sub_sp.text
                        sub_lbl = re.split(r"[：:]", sub_body, maxsplit=1)[0]
                        sub_kind = _classify_req_kind(sub_lbl, sub_body)
                        out.append({
                            "id": ctx.new_id("req", lot_key, f"{b['index']}_{sub_idx}"),
                            "kind": sub_kind,
                            "text": ctx.text(sub_sp, confidence=0.88),
                        })
                elif not _is_bad_req(span.text):
                    out.append({"id": ctx.new_id("req", lot_key, str(b["index"])), "kind": kind,
                                "text": ctx.text(span, confidence=0.88)})
                idx = scan if end_block > b["index"] else idx + 1
                continue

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
        dec = parse_strict_grouped_decimal(m.group(1))
        return float(dec) if dec is not None else None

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
            if match := re.search(r"[☑✓✔√■]\s*(不接受|接受|不允许|允许)联合体(?:投标|响应|参与)?", text):
                answers.add(match[1] in {"接受", "允许"})
            elif match := re.search(r"(?:^|[。；;、.．：①②③④⑤⑥⑦⑧⑨⑩)\d])(?:本项目|本标段)?是否接受联合体(?:投标|响应|参与)?[：:]\s*(是|否|接受|不接受|允许|不允许)(?=$|[（(，,。；;、])", text):
                answers.add(match[1] in {"是", "接受", "允许"})
            elif match := re.search(r"(?:^|[。；;、.．：:①②③④⑤⑥⑦⑧⑨⑩)\d])(?:本项目|本次招标|本次采购|本标段)?(不接受|不允许|接受|允许)联合体(?:投标|响应|参与)?(?=$|[（(，,。；;、])", text):
                answers.add(match[1] in {"接受", "允许"})
        for s in iter_labeled(doc, ["是否接受联合体投标", "是否接受联合体响应", "是否接受联合体", "联合体投标"]):
            v = re.sub(r"\s+", "", s.text).rstrip("。；;.")
            if re.fullmatch(r"(是|接受|允许)(?:[（(].*)?", v):
                answers.add(True)
            elif re.fullmatch(r"(否|不接受|不允许)(?:[（(].*)?", v):
                answers.add(False)
        return answers.pop() if len(answers) == 1 else None

    @staticmethod
    def _evaluation_method(doc: Document) -> str | None:
        from miaoqia.sdk.canon.taxonomy import map_evaluation_method

        answers: set[str] = set()
        for sp in iter_labeled(doc, ["评标方法", "评标办法", "评审方法", "评审办法", "定标办法"]):
            val = (sp.text or "").strip()
            if not val:
                continue
            mapped = map_evaluation_method(val)
            if mapped in ("comprehensive_scoring", "lowest_price"):
                answers.add(mapped)
        if not answers:
            for unit in doc.units():
                t = unit.text or ""
                if any(k in t for k in ("综合评分法", "综合评估法")):
                    answers.add("comprehensive_scoring")
                if any(k in t for k in ("最低评标价法", "经评审的最低投标价法", "最低投标价法", "合理低价法", "最低价法")):
                    answers.add("lowest_price")
        return answers.pop() if len(answers) == 1 else None

    def _lots(self, doc: Document, ctx: ExtractionContext, res: ExtractionResult) -> list[dict]:
        consortium = self._consortium_allowed(doc)
        eval_method = self._evaluation_method(doc)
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
            lot_budget_col = next(
                (
                    i for i, h in enumerate(norm_header)
                    if any(k in h for k in ("标包金额", "预算金额", "预计金额", "采购金额", "采购预算"))
                    and not is_macro_total_investment_context(h)
                ),
                None,
            )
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
                if "规格型号" in col and (sp_cell := row[col["规格型号"]]) is not None:
                    if is_valid_model_or_spec(sp_cell.text, is_model=False):
                        item["spec"] = ctx.text(sp_cell)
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
        para_lots = self._paragraph_multi_lots(doc, ctx)
        if not lots and para_lots:
            lots = para_lots
        elif lots and para_lots:
            for lk, p_lot in para_lots.items():
                if lk in lots:
                    for mf in ("budget", "max_price"):
                        if mf not in lots[lk] and mf in p_lot:
                            lots[lk][mf] = p_lot[mf]
        if not lots:
            title_sp = self._title(doc)
            fallback_lk = extract_lot_key_from_title_single(title_sp.text if title_sp is not None else "") or "1"
            lots[fallback_lk] = {"lot_key": fallback_lk}
        for key, lot in lots.items():
            if consortium is not None:
                lot["consortium_allowed"] = consortium
            if eval_method is not None and not lot.get("evaluation_method"):
                lot["evaluation_method"] = eval_method
            if (dl := self._deadlines(doc, ctx, key)):
                lot["deadlines"] = dl
            if (rq := self._requirements(doc, ctx, key, lot)):
                lot["requirements"] = rq
        return list(lots.values())

    @staticmethod
    def _paragraph_multi_lots(doc: Document, ctx: ExtractionContext) -> dict[str, dict]:
        """Extract explicit paragraph-form multi-lots (e.g. '第一包：超声设备，预算金额：200万元' or '四、采购预算金额：第一包：119万元。第二包：20万元。') only when >= 2 distinct lots exist."""
        parsed: dict[str, dict] = {}
        current_key: str | None = None
        section_money_field: str | None = None
        _hdr_budget_re = re.compile(r"(?:采购预算金额|预算金额|采购预算|项目预算|招标预算|总预算)\s*(?:[（(][^）)]{1,16}[）)])?\s*[：:]\s*")
        _hdr_max_re = re.compile(r"(?:最高限价|招标控制价|控制价|最高投标限价)\s*(?:[（(][^）)]{1,16}[）)])?\s*[：:]\s*")
        _bare_money_re = re.compile(r"^\s*(?:人民币|￥|¥|RMB)?\s*(?<![0-9.])([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))\s*[。；;，,]?\s*$")
        for b in doc.blocks:
            if b["kind"] == "table":
                continue
            text = b.get("text", "")
            unit = TextUnit(text, b["index"])
            for offset_base, line in _iter_lines_with_offsets(text):
                # Check inline section money heading with >= 2 lot allocations (e.g. "四、采购预算金额：第一包：119万元。第二包：20万元。").
                hdr_m = _hdr_budget_re.search(line)
                hdr_field = "budget"
                if hdr_m is None:
                    hdr_m = _hdr_max_re.search(line)
                    hdr_field = "max_price"
                if hdr_m is not None:
                    section_money_field = hdr_field
                    tail_s = offset_base + hdr_m.end()
                    tail_e = offset_base + len(line)
                    # Only split inline multi-lot allocations when the value starts with a lot marker
                    # (never hijack single-lot parenthetical totals like "4850万元（其中一包：2200万元；二包：2650万元）").
                    if re.match(r"^\s*(?:第\s*(?:[一二三四五六七八九十百]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2})\s*(?:标段|分包|标包|包件|标项|包)|(?:标段|分包|标包|包件|标项|包)\s*(?:[一二三四五六七八九十]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2}))", line[hdr_m.end():]):
                        allocs = extract_multi_lot_allocations(unit, tail_s, tail_e)
                        if len(allocs) >= 2:
                            for lk, sp, u_hint in allocs:
                                lot_entry = parsed.setdefault(lk, {"lot_key": lk})
                                if (money := _extract_money_or_multi_lot(ctx, sp, u_hint)) is not None:
                                    lot_entry.setdefault(hdr_field, money)
                            continue
                if (
                    section_money_field is not None
                    and re.match(r"^\s*(?:第\s*(?:[一二三四五六七八九十百]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2})\s*(?:标段|分包|标包|包件|标项|包)|(?:标段|分包|标包|包件|标项|包)\s*(?:[一二三四五六七八九十]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2}))", line)
                ):
                    allocs = extract_multi_lot_allocations(unit, offset_base, offset_base + len(line))
                    if len(allocs) >= 2:
                        for lk, sp, u_hint in allocs:
                            lot_entry = parsed.setdefault(lk, {"lot_key": lk})
                            if (money := _extract_money_or_multi_lot(ctx, sp, u_hint)) is not None:
                                lot_entry.setdefault(section_money_field, money)
                        continue
                if (m := _PARA_LOT_BLOCK_RE.match(line)):
                    tok = next((g for g in m.groups()[:2] if g), "")
                    key = _normalize_tender_lot_key(tok)
                    tail = m.group(3).strip()
                    if not tail or PLACEHOLDER_TEXT.fullmatch(tail) or re.match(r"^(?:废标|流标|终止|详见)", tail):
                        continue
                    current_key = key
                    name_part = re.split(r"[，,；;。]\s*(?:预算|采购预算|最高限价|控制价|概算|数量|简要技术要求)", tail, maxsplit=1)[0].strip()
                    lot_entry = parsed.setdefault(key, {"lot_key": key})
                    # Never store a pure money string as lot["name"].
                    if (bm_pure := _bare_money_re.match(name_part)) is not None:
                        target_field = section_money_field or "budget"
                        ns = line.find(bm_pure.group(1), m.start(3))
                        if ns >= 0:
                            m_sp = unit.span(offset_base + ns, offset_base + ns + len(bm_pure.group(1)))
                            if (money := _extract_money_or_multi_lot(ctx, m_sp)) is not None:
                                lot_entry.setdefault(target_field, money)
                    elif (
                        parse_money(name_part) is None
                        and sanitize_lot_name(name_part)
                        and 2 <= len(name_part) <= 64
                        and not name_part.isdigit()
                    ):
                        ns = line.find(name_part, m.start(3))
                        if ns >= 0:
                            lot_entry.setdefault("name", ctx.text(unit.span(offset_base + ns, offset_base + ns + len(name_part))))
                    if (bm := re.search(r"(?:预算金额|采购预算|预算)\s*[：:]\s*(?:人民币)?\s*(?<![0-9.])([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))", line)):
                        if (money := _extract_money_or_multi_lot(ctx, unit.span(offset_base + bm.start(1), offset_base + bm.end(1)))) is not None:
                            lot_entry.setdefault("budget", money)
                    if (mm := re.search(r"(?:最高限价|招标控制价|控制价|最高投标限价)\s*[：:]\s*(?:人民币)?\s*(?<![0-9.])([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))", line)):
                        if (money := _extract_money_or_multi_lot(ctx, unit.span(offset_base + mm.start(1), offset_base + mm.end(1)))) is not None:
                            lot_entry.setdefault("max_price", money)
                elif current_key is not None and current_key in parsed:
                    if re.search(r"^\s*(?:第[一二三四五六七八九十\d]+|[一二三四五六七八九十]+)[、.．]", line):
                        current_key = None
                        if hdr_m is None:
                            section_money_field = None
                        continue
                    lot_entry = parsed[current_key]
                    if "budget" not in lot_entry and (bm := re.search(r"(?:预算金额|采购预算|预算)\s*[：:]\s*(?:人民币)?\s*(?<![0-9.])([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))", line)):
                        if (money := _extract_money_or_multi_lot(ctx, unit.span(offset_base + bm.start(1), offset_base + bm.end(1)))) is not None:
                            lot_entry["budget"] = money
                    if "max_price" not in lot_entry and (mm := re.search(r"(?:最高限价|招标控制价|控制价|最高投标限价)\s*[：:]\s*(?:人民币)?\s*(?<![0-9.])([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))", line)):
                        if (money := _extract_money_or_multi_lot(ctx, unit.span(offset_base + mm.start(1), offset_base + mm.end(1)))) is not None:
                            lot_entry["max_price"] = money
                elif re.search(r"^\s*(?:第[一二三四五六七八九十\d]+|[一二三四五六七八九十]+)[、.．]", line) and hdr_m is None:
                    section_money_field = None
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
