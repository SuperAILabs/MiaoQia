"""采购公告混合提取（Extract-then-Verify）：模型提出原文引用候选，确定性规则逐字核验并登记证据。

本模块不包含任何网络或模型客户端依赖，只接收结构化候选字典（或可插拔 proposer 回调），
严格遵守“先提取、后逐字核验、核验失败即省略并告警”的证据不变式：
  - 所有字段必须经 miaoqia.sdk.verify_quote_span 精确命中规范化文档原文；
  - 无法逐字定位的候选字段一律省略并产出 UNVERIFIED_MODEL_QUOTE 告警，绝不写入 ctx.evidence；
  - 仅在事实满足 notice.schema.json 必填约束时才产出事实并合入 ctx.evidence，杜绝孤儿证据；
  - 所有金额经 ctx.money(..., method="model") 确定性解析，拒绝百分比/费率与不可解析文本（UNVERIFIED_MODEL_MONEY）；
  - USCC 须同时通过逐字定位与 18 位格式校验，附带 method="model" 的 uscc_prov；
  - “详见附件”绝不在任何组织槽位生成组织实体，结果槽位转为 result_details_pending + RESULT_DETAILS_PENDING；
  - candidate 阶段永不标记 is_winner=True，framework_shortlist 永不标记 is_winner=True。
"""
from __future__ import annotations

import math
import re
from collections.abc import Callable

from miaoqia.sdk import Document, ExtractionContext, ExtractionResult, verify_quote_span

SUPPORTED_NOTICE_TYPES = ("tender", "award", "candidate", "contract")
VALID_RESULT_KINDS = ("contract_award", "framework_shortlist")
VALID_PRICE_KINDS = ("total", "unit", "annual_unit_sum", "estimated_total")
USCC_RE = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$")
PENDING_RE = re.compile(r"详见(?:PDF|pdf)?附件|见(?:PDF|pdf)?附件")


def _validate_confidence(value: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or math.isnan(value)
        or not (0.0 <= value <= 1.0)
    ):
        raise ValueError(f"default_confidence must be a finite number in [0, 1], got {value!r}")
    return float(value)


def _scratch_ctx(ctx: ExtractionContext) -> ExtractionContext:
    return ExtractionContext(
        doc=ctx.doc,
        extractor=ctx.extractor,
        region_resolver=ctx.region_resolver,
    )


def _hint_block(mapping: dict, key: str) -> int | None:
    for candidate_key in (f"{key}_hint_block", f"{key}_block", "hint_block"):
        val = mapping.get(candidate_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def _unwrap_quote(raw: object, fallback_hint: int | None = None) -> tuple[str | None, int | None]:
    if raw is None:
        return None, fallback_hint
    if isinstance(raw, str):
        return raw, fallback_hint
    if isinstance(raw, dict):
        q = raw.get("quote")
        hb = raw.get("hint_block")
        hint = hb if isinstance(hb, int) and not isinstance(hb, bool) and hb >= 0 else fallback_hint
        return (q if isinstance(q, str) else ""), hint
    return "", fallback_hint


def _warn(warnings: list[dict], code: str, field_path: str, message: str) -> None:
    warnings.append({"code": code, "field_path": field_path, "message": message})


def _verify_text(
    doc: Document,
    ctx: ExtractionContext,
    raw: object,
    hint_block: int | None,
    field_path: str,
    confidence: float,
    warnings: list[dict],
) -> dict | None:
    quote, hb = _unwrap_quote(raw, hint_block)
    if quote is None:
        return None
    span = verify_quote_span(doc, quote, hint_block=hb)
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选文本未在原文逐字命中：{quote!r}")
        return None
    return ctx.text(span, confidence=confidence, method="model")


def _verify_money(
    doc: Document,
    ctx: ExtractionContext,
    raw: object,
    hint_block: int | None,
    field_path: str,
    confidence: float,
    warnings: list[dict],
) -> dict | None:
    quote, hb = _unwrap_quote(raw, hint_block)
    if quote is None:
        return None
    span = verify_quote_span(doc, quote, hint_block=hb)
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选金额未在原文逐字命中：{quote!r}")
        return None
    if "%" in span.text or "％" in span.text:
        _warn(warnings, "UNVERIFIED_MODEL_MONEY", field_path, f"百分比或费率不可写入金额字段：{span.text!r}")
        return None
    money_obj = ctx.money(span, confidence=confidence, method="model")
    if money_obj is None:
        _warn(warnings, "UNVERIFIED_MODEL_MONEY", field_path, f"模型候选金额无法确定性解析：{span.text!r}")
        return None
    return money_obj


def _verify_org(
    doc: Document,
    ctx: ExtractionContext,
    raw_name: object,
    name_hint: int | None,
    raw_uscc: object,
    uscc_hint: int | None,
    field_path: str,
    confidence: float,
    warnings: list[dict],
) -> dict | None:
    quote, hb = _unwrap_quote(raw_name, name_hint)
    if quote is None:
        return None
    if PENDING_RE.search(quote):
        _warn(warnings, "RESULT_DETAILS_PENDING", field_path,
              f"组织字段标注为详见附件，未伪造组织实体：{quote!r}")
        return None
    span = verify_quote_span(doc, quote, hint_block=hb)
    if span is None:
        _warn(warnings, "UNVERIFIED_MODEL_QUOTE", field_path, f"模型候选组织名未在原文逐字命中：{quote!r}")
        return None
    org_obj = ctx.org(span, confidence=confidence, method="model")
    if raw_uscc is not None:
        uscc_quote, u_hb = _unwrap_quote(raw_uscc, uscc_hint)
        uscc_span = verify_quote_span(doc, uscc_quote or "", hint_block=u_hb)
        if uscc_span is None:
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", f"{field_path}/uscc",
                  f"模型候选统一社会信用代码未在原文逐字命中：{uscc_quote!r}")
        elif not USCC_RE.fullmatch(uscc_span.text):
            _warn(warnings, "UNVERIFIED_MODEL_USCC", f"{field_path}/uscc",
                  f"模型候选统一社会信用代码格式不合法：{uscc_span.text!r}")
        else:
            org_obj["uscc"] = uscc_span.text
            org_obj["uscc_prov"] = ctx.prov(uscc_span, confidence=confidence, method="model")
    return org_obj


def verify_model_extraction(
    doc: Document,
    ctx: ExtractionContext,
    candidate: dict,
    *,
    default_confidence: float = 0.85,
) -> ExtractionResult:
    """对模型产出的采购公告候选 JSON 做确定性逐字核验与语义约束检查。"""
    confidence = _validate_confidence(default_confidence)

    res = ExtractionResult()
    if not isinstance(candidate, dict):
        _warn(res.warnings, "INVALID_MODEL_CANDIDATE", "", "模型候选输出必须为对象")
        return res

    notice_type = candidate.get("notice_type")
    if notice_type not in SUPPORTED_NOTICE_TYPES:
        _warn(res.warnings, "INVALID_MODEL_CANDIDATE", "/notice_type",
              f"不支持或缺失公告类型：{notice_type!r}")
        return res

    staged = _scratch_ctx(ctx)
    warnings: list[dict] = []
    fact: dict = {"notice_type": notice_type}

    if (title := _verify_text(doc, staged, candidate.get("title_quote"), _hint_block(candidate, "title"),
                              "/title", confidence, warnings)) is not None:
        fact["title"] = title

    if (code := _verify_text(doc, staged, candidate.get("project_code_quote"), _hint_block(candidate, "project_code"),
                             "/project_code", confidence, warnings)) is not None:
        fact["project_code"] = code

    if (buyer := _verify_org(doc, staged, candidate.get("buyer_quote"), _hint_block(candidate, "buyer"),
                             candidate.get("buyer_uscc_quote"), _hint_block(candidate, "buyer_uscc"),
                             "/buyer", confidence, warnings)) is not None:
        fact["buyer"] = buyer

    if (agency := _verify_org(doc, staged, candidate.get("agency_quote"), _hint_block(candidate, "agency"),
                              candidate.get("agency_uscc_quote"), _hint_block(candidate, "agency_uscc"),
                              "/agency", confidence, warnings)) is not None:
        fact["agency"] = agency

    if (owner := _verify_org(doc, staged, candidate.get("project_owner_quote"), _hint_block(candidate, "project_owner"),
                             candidate.get("project_owner_uscc_quote"), _hint_block(candidate, "project_owner_uscc"),
                             "/project_owner", confidence, warnings)) is not None:
        fact["project_owner"] = owner

    if (budget := _verify_money(doc, staged, candidate.get("budget_quote"), _hint_block(candidate, "budget"),
                                "/budget", confidence, warnings)) is not None:
        fact["budget"] = budget

    if (max_price := _verify_money(doc, staged, candidate.get("max_price_quote"), _hint_block(candidate, "max_price"),
                                   "/max_price", confidence, warnings)) is not None:
        fact["max_price"] = max_price

    if (award_amount := _verify_money(doc, staged, candidate.get("award_amount_quote"),
                                      _hint_block(candidate, "award_amount"),
                                      "/award_amount", confidence, warnings)) is not None:
        fact["award_amount"] = award_amount

    pub_quote, pub_hint = _unwrap_quote(candidate.get("published_at_quote"), _hint_block(candidate, "published_at"))
    if pub_quote is not None:
        pub_span = verify_quote_span(doc, pub_quote, hint_block=pub_hint)
        if pub_span is None:
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", "/published_at", "模型提供的发布时间原文未能逐字定位，已省略")
        else:
            parsed_pub = staged.instant(pub_span, confidence=confidence, method="model")
            if parsed_pub is not None:
                fact["published_at"] = parsed_pub
            else:
                _warn(warnings, "UNVERIFIED_MODEL_DATE", "/published_at", "模型提供的发布时间无法确定性解析，已省略")

    loc_quote, loc_hint = _unwrap_quote(candidate.get("location_quote"), _hint_block(candidate, "location"))
    if loc_quote is not None:
        loc_span = verify_quote_span(doc, loc_quote, hint_block=loc_hint)
        if loc_span is None:
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", "/location", "模型提供的项目地点原文未能逐字定位，已省略")
        else:
            parsed_loc = staged.region(loc_span, confidence=confidence, method="model")
            if parsed_loc is not None:
                fact["location"] = parsed_loc
            else:
                _warn(warnings, "UNVERIFIED_MODEL_REGION", "/location", "模型提供的项目地点无法映射国标区划码，已省略")

    pending_quote, pending_hint = _unwrap_quote(
        candidate.get("result_details_pending_quote"), _hint_block(candidate, "result_details_pending")
    )
    if pending_quote is not None and notice_type in ("award", "candidate"):
        if PENDING_RE.search(pending_quote) and verify_quote_span(doc, pending_quote, hint_block=pending_hint) is not None:
            fact["result_details_pending"] = True
            _warn(warnings, "RESULT_DETAILS_PENDING", "/result_details_pending", "模型定位到正文标注结果详见附件")
        else:
            _warn(warnings, "UNVERIFIED_MODEL_QUOTE", "/result_details_pending", "模型提供的详见附件原文未能逐字核验，已忽略")

    if notice_type == "contract":
        contract_cand = candidate.get("contract") if isinstance(candidate.get("contract"), dict) else candidate
        supplier_raw = contract_cand.get("supplier_quote")
        amount_raw = contract_cand.get("amount_quote", contract_cand.get("contract_amount_quote"))
        contract_staged = _scratch_ctx(staged)
        supplier = _verify_org(
            doc, contract_staged, supplier_raw, _hint_block(contract_cand, "supplier"),
            contract_cand.get("supplier_uscc_quote"), _hint_block(contract_cand, "supplier_uscc"),
            "/contract/supplier", confidence, warnings,
        )
        amount = _verify_money(
            doc, contract_staged, amount_raw, _hint_block(contract_cand, "amount"),
            "/contract/amount", confidence, warnings,
        )
        if supplier is not None and amount is not None:
            fact["contract"] = {
                "id": contract_staged.new_id("ctr", supplier["name_raw"], amount["value"]),
                "supplier": supplier,
                "amount": amount,
            }
            staged.evidence.update(contract_staged.evidence)

    lots: list[dict] = []
    seen_lot_keys: set[str] = set()
    raw_lots = candidate.get("lots")
    if isinstance(raw_lots, list):
        for lot_idx, raw_lot in enumerate(raw_lots):
            if not isinstance(raw_lot, dict):
                continue
            raw_key = raw_lot.get("lot_key")
            lot_key = str(raw_key).strip() if raw_key is not None and str(raw_key).strip() else str(lot_idx + 1)
            if lot_key in seen_lot_keys:
                continue
            seen_lot_keys.add(lot_key)

            lot_obj: dict = {"lot_key": lot_key}
            lot_path = f"/lots/{len(lots)}"
            bid_results: list[dict] = []

            raw_results = raw_lot.get("bid_results")
            if isinstance(raw_results, list):
                for br_idx, raw_br in enumerate(raw_results):
                    if not isinstance(raw_br, dict):
                        continue
                    br_path = f"{lot_path}/bid_results/{br_idx}"
                    bidder_quote, bidder_hb = _unwrap_quote(
                        raw_br.get("bidder_quote"), _hint_block(raw_br, "bidder")
                    )
                    if bidder_quote is None:
                        continue
                    if PENDING_RE.search(bidder_quote):
                        fact["result_details_pending"] = True
                        _warn(warnings, "RESULT_DETAILS_PENDING", f"{br_path}/bidder",
                              "结果主体标注为详见附件，未伪造组织实体")
                        continue

                    bidder = _verify_org(
                        doc, staged, raw_br.get("bidder_quote"), bidder_hb,
                        raw_br.get("bidder_uscc_quote"), _hint_block(raw_br, "bidder_uscc"),
                        f"{br_path}/bidder", confidence, warnings,
                    )
                    if bidder is None:
                        continue

                    raw_stage = raw_br.get("stage")
                    if notice_type == "candidate":
                        stage = "candidate"
                    elif notice_type == "award":
                        stage = "award"
                    elif raw_stage in ("opening", "candidate", "award"):
                        stage = raw_stage
                    else:
                        stage = "award"

                    entry: dict = {
                        "id": staged.new_id("bdr", lot_key, str(len(bid_results)), bidder["name_raw"]),
                        "stage": stage,
                        "bidder": bidder,
                    }

                    result_kind = raw_br.get("result_kind")
                    if result_kind in VALID_RESULT_KINDS:
                        entry["result_kind"] = result_kind

                    rank = raw_br.get("rank")
                    if isinstance(rank, int) and not isinstance(rank, bool) and rank >= 1:
                        entry["rank"] = rank

                    # 严格语义约束：候选人永不标 is_winner=True；框架入围永不标 is_winner=True
                    if stage == "candidate":
                        pass
                    elif entry.get("result_kind") == "framework_shortlist":
                        entry["is_winner"] = False
                    elif isinstance(raw_br.get("is_winner"), bool):
                        entry["is_winner"] = raw_br["is_winner"]
                    elif stage == "award":
                        entry["is_winner"] = True

                    if raw_br.get("price_quote") is not None:
                        price = _verify_money(
                            doc, staged, raw_br.get("price_quote"), _hint_block(raw_br, "price"),
                            f"{br_path}/price", confidence, warnings,
                        )
                        if price is not None:
                            entry["price"] = price
                            price_kind = raw_br.get("price_kind")
                            if price_kind in VALID_PRICE_KINDS:
                                entry["price_kind"] = price_kind
                                entry["price_kind_prov"] = price["prov"]

                    raw_members = raw_br.get("consortium_member_quotes")
                    if isinstance(raw_members, list):
                        members: list[dict] = []
                        seen_member_names: set[str] = set()
                        for m_idx, raw_member in enumerate(raw_members):
                            m_quote, m_hb = _unwrap_quote(raw_member, _hint_block(raw_br, "consortium_member"))
                            if m_quote is None:
                                continue
                            if PENDING_RE.search(m_quote):
                                fact["result_details_pending"] = True
                                _warn(warnings, "RESULT_DETAILS_PENDING",
                                      f"{br_path}/consortium_members/{m_idx}",
                                      "联合体成员标注为详见附件，未伪造组织实体")
                                continue
                            m_span = verify_quote_span(doc, m_quote, hint_block=m_hb)
                            if m_span is None:
                                _warn(warnings, "UNVERIFIED_MODEL_QUOTE",
                                      f"{br_path}/consortium_members/{m_idx}",
                                      f"模型候选联合体成员未在原文逐字命中：{m_quote!r}")
                                continue
                            if m_span.text in seen_member_names:
                                continue
                            seen_member_names.add(m_span.text)
                            members.append(staged.org(m_span, confidence=confidence, method="model"))
                        if members:
                            entry["consortium_members"] = members

                    bid_results.append(entry)

            if bid_results:
                lot_obj["bid_results"] = bid_results
            lots.append(lot_obj)

    fact["lots"] = lots or [{"lot_key": "1"}]

    # Enforce mandatory notice.schema.json invariants before emitting the fact or committing evidence.
    missing_required = False
    if "title" not in fact:
        missing_required = True
        _warn(warnings, "MISSING_REQUIRED_FIELD", "/title", "公告缺少通过逐字核验的标题，已丢弃该候选事实")
    if notice_type == "contract" and "contract" not in fact:
        missing_required = True
        _warn(warnings, "MISSING_REQUIRED_FIELD", "/contract", "合同公告缺少完整的已核验合同主体与金额，已丢弃该候选事实")
    if notice_type in ("award", "candidate"):
        has_bid_results = any(lot.get("bid_results") for lot in fact["lots"])
        if not has_bid_results and fact.get("result_details_pending") is not True:
            missing_required = True
            _warn(warnings, "MISSING_REQUIRED_FIELD", "/lots", "结果或候选人公告未核验到有效投标结果且未标注详见附件，已丢弃该候选事实")

    if missing_required:
        res.warnings.extend(warnings)
        return res

    ctx.evidence.update(staged.evidence)
    if warnings:
        fact["quality"] = {"status": "warning", "warnings": list(warnings)}
        res.warnings.extend(warnings)

    res.facts.append(fact)
    return res


class ModelVerifiedNoticeExtractor:
    """可插拔的混合提取器：通过外部 proposer 提供候选 JSON，经逐字核验生成带证据领域事实。"""

    id = "proc.llm-verified"
    version = "0.1.0"
    fact_types = ("tendering.notice",)

    def __init__(
        self,
        proposer: Callable[[Document], dict | None],
        *,
        default_confidence: float = 0.85,
    ) -> None:
        self._proposer = proposer
        self._default_confidence = _validate_confidence(default_confidence)

    def applies(self, doc: Document, source: dict) -> bool:
        return bool(doc.blocks)

    def extract(self, doc: Document, ctx: ExtractionContext) -> ExtractionResult:
        candidate = self._proposer(doc)
        if candidate is None:
            return ExtractionResult()
        return verify_model_extraction(
            doc, ctx, candidate, default_confidence=self._default_confidence
        )
