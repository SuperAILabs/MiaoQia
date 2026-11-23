"""采购公告首级标题的类型与证据定位。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from miaoqia.sdk import Document
from miaoqia.sdk.document import Span

EDITION = r"(?:[(（](?:第\S{1,3}次|二次|三次|重新招标|重招)[)）]|\[\d{4}\])?"
TRAILING_CODE = r"(?:[(（]?[A-Z0-9][A-Z0-9_-]{5,30}[)）]?)?"
TENDER_MARK = re.compile(r"^(招标公告|采购公告|招标采购公告|公开招标公告)$")
TENDER_METHOD = r"(?:公开招标|邀请招标|竞争性磋商|竞争性谈判|询比采购|询比|比选|竞价|遴选|磋商|谈判|询价|招标|采购)"
TENDER_SUFFIX = rf"{TENDER_METHOD}公告|(?:招标)?邀请书"
FULL_TENDER_TITLE = re.compile(rf"\S{{4,}}(?:{TENDER_SUFFIX})\s*{EDITION}\s*{TRAILING_CODE}$")
NOT_TENDER = re.compile(
    rf"(?:更正|变更|澄清|补充|终止|废标|流标|失败|验收|合同|结果|中标|成交|入围|候选(?:人|供应商))"
    rf"(?:结果)?(?:{TENDER_METHOD})?(?:公告|公示|通知|邀请书)"
    r"|采购意向"
)
RESULT_MARK = r"中标|成交|入围"
RESULT_SUFFIX = r"(?:结果)?(?:公告|公示)"
CANDIDATE = re.compile(r"(?:候选人|候选供应商)(?:结果)?(?:公示|公告)")
PRIMARY_RESULT = re.compile(
    rf"(?:(?P<candidate>{CANDIDATE.pattern})|(?P<framework>入围){RESULT_SUFFIX}"
    rf"|(?:{RESULT_MARK}){RESULT_SUFFIX}|中标[(（]成交[)）]{RESULT_SUFFIX}|采购(?:的)?结果公告){EDITION}{TRAILING_CODE}$"
)
OTHER_TITLE = re.compile(
    rf"(?:(?:更正|变更|澄清|补充|终止|废标|流标|失败|验收|合同)(?:结果)?(?:{TENDER_METHOD})?(?:公告|公示|通知)"
    rf"|采购意向(?:公开|公告|公示)?){EDITION}{TRAILING_CODE}$"
)


@dataclass(frozen=True)
class PrimaryTitle:
    kind: Literal["tender", "tender_marker", "award", "candidate", "framework", "other"]
    span: Span


def primary_title(doc: Document) -> PrimaryTitle | None:
    if not doc.blocks:
        return None
    first = doc.blocks[0]
    if first["kind"] != "heading" or first.get("level") not in (1, 2, 3):
        return None
    span = doc.block_span(first["index"])
    title = "".join(span.text.split())
    if TENDER_MARK.fullmatch(title):
        return PrimaryTitle("tender_marker", span)
    if OTHER_TITLE.search(title):
        return PrimaryTitle("other", span)
    if FULL_TENDER_TITLE.fullmatch(title) and not NOT_TENDER.search(title):
        return PrimaryTitle("tender", span)
    if match := PRIMARY_RESULT.search(title):
        if match["candidate"]:
            return PrimaryTitle("candidate", span)
        if match["framework"]:
            return PrimaryTitle("framework", span)
        return PrimaryTitle("award", span)
    return None
