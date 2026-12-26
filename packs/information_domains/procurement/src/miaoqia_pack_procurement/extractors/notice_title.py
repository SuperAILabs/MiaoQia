"""采购公告首级标题的类型与证据定位。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from miaoqia.sdk import Document
from miaoqia.sdk import canon as _canon
from miaoqia.sdk.document import Span

EDITION = r"(?:[(（](?:第\S{1,3}次|二次|三次|重新招标|重招|预采购(?:项目)?|(?:采购包|包|标段)[A-Za-z0-9、,，-]+|[A-Za-z0-9]+包|[一二三四五六七八九十\d]+)[)）]|\[\d{4}\]|\[(?:不见面开标|电子标|电子化|重新招标|二次|三次)\]|【(?:不见面开标|电子标|电子化|重新招标|二次|三次|预采购)】)*"
TRAILING_CODE = r"(?:[(（\[]?[A-Z0-9][A-Z0-9_-]{5,30}[)）\]]?)?"
TENDER_MARK = re.compile(r"^(招标公告|施工招标公告|采购公告|招标采购公告|公开招标公告)$")
TENDER_METHOD = r"(?:公开招标|邀请招标|竞争性磋商|竞争性谈判|单一来源|询比采购|询比|比选|竞价|遴选|磋商|谈判|询价|征集|招标|采购)"
TENDER_SUFFIX = (
    rf"{TENDER_METHOD}(?:[(（][^）)\n]{{1,40}}[)）])?公告"
    rf"|单一来源(?:采购)?(?:公告|公示)"
    rf"|(?:招标)?邀请书"
    rf"|(?:集采|采购|招标|询价)\S{{0,24}}任务(?:去报名)?"
)
FULL_TENDER_TITLE = re.compile(rf"\S{{4,}}(?:{TENDER_SUFFIX})\s*{EDITION}\s*{TRAILING_CODE}$")
NOT_TENDER = re.compile(
    rf"(?:更正|变更|澄清|补充|补遗|答疑|延期|暂停|修改|终止|中止|废标|流标|失败|取消|验收|合同|结果|中标|成交|候选(?:人|供应商))"
    rf"(?:开标|评审|评标|结果)?(?:{TENDER_METHOD})?(?:公告|公示|通知|函|纪要)"
    r"|合同(?:公开信息|信息公开|备案|订立信息)"
    r"|入围(?:结果)?(?:公告|公示|通知)"
    r"|采购意向|(?:采购|招标|项目)?计划(?:公开|公告|公示)?|采前公示"
    r"|(?:招标控制价|最高投标限价|最高限价|控制价)(?:及[^\n公告公示]{1,12})?(?:公告|公示|通知)"
    r"|(?:招标|采购)文件(?:答疑|澄清|补遗)"
)
RESULT_MARK = r"中标|成交|入围"
RESULT_SUFFIX = r"(?:结果)?(?:公告|公示)"
CANDIDATE = re.compile(r"(?:候选人|候选供应商)(?:结果)?(?:公示|公告)")
_QUAL_OR_AUDIT_RESULT = re.compile(r"(?:资格(?:预审|后审|审查)|核查|抽查|比对|检查)结果(?:公告|公示)")
PRIMARY_RESULT = re.compile(
    rf"(?:(?P<candidate>{CANDIDATE.pattern})|(?P<framework>入围){RESULT_SUFFIX}"
    rf"|(?:{RESULT_MARK}){RESULT_SUFFIX}|(?:中标|成交)信息|中标[(（]成交[)）]{RESULT_SUFFIX}|采购(?:的)?结果公告){EDITION}{TRAILING_CODE}$"
)
_GENERIC_AWARD_RESULT_SUFFIX = re.compile(
    rf"(?:\S{{4,}}结果(?:公告|公示){EDITION}{TRAILING_CODE}|^结果公告[（(][^）)]{{4,}}[）)]{EDITION}{TRAILING_CODE})$"
)
AMENDMENT_TITLE = re.compile(
    rf"(?:(?:更正|变更|澄清|补充|补遗|答疑|延期|暂停|修改)(?:[(（](?:更正|变更|澄清|补充|补遗|答疑|暂停)[)）])?"
    rf"(?:开标|评审|评标|结果)?(?:{TENDER_METHOD})?(?:公告|公示|通知|函|纪要){EDITION}"
    rf"|(?:招标控制价|最高投标限价|最高限价|控制价)(?:及[^\n公告公示]{{1,12}})?(?:公告|公示|通知){EDITION}"
    rf"|(?:招标|采购)文件(?:答疑|澄清|补遗)(?:公告|公示|通知|函|纪要)?{EDITION}"
    rf"|(?:公告|公示)[(（](?:更正|变更|澄清|补充|补遗|答疑|延期|暂停)[)）]){TRAILING_CODE}$"
)
TERMINATION_TITLE = re.compile(
    rf"(?:终止|中止|废标|流标|失败|取消)(?:[(（](?:终止|废标|流标|失败)[)）])?"
    rf"(?:采购项目|项目)?(?:的)?(?:结果)?(?:{TENDER_METHOD})?(?:处理)?(?:公告|公示|通知){EDITION}{TRAILING_CODE}$"
)
CONTRACT_TITLE = re.compile(
    rf"(?:采购|政府采购|工程|服务|货物)?合同(?:结果)?(?:公告|公示|公开|信息公开|公开信息|备案|订立信息){EDITION}{TRAILING_CODE}$"
)
INTENT_TITLE = re.compile(
    rf"(?:采购意向(?:公开|公告|公示)?|(?:采购|招标|项目)?计划(?:公开|公告|公示)?|采前公示){EDITION}{TRAILING_CODE}$"
)
OTHER_TITLE = re.compile(
    rf"(?:验收)(?:结果)?(?:{TENDER_METHOD})?(?:公告|公示|通知){EDITION}{TRAILING_CODE}$"
)

TitleKind = Literal[
    "tender",
    "tender_marker",
    "award",
    "candidate",
    "framework",
    "amendment",
    "termination",
    "contract",
    "intent",
    "other",
]


@dataclass(frozen=True)
class PrimaryTitle:
    kind: TitleKind
    span: Span


def classify_title_text(raw_title: str) -> TitleKind | None:
    """按严格优先级判定单行标题所属公告阶段，确保各解析器互斥。"""
    title = "".join(raw_title.split())
    if not title:
        return None
    if TENDER_MARK.fullmatch(title):
        return "tender_marker"
    if TERMINATION_TITLE.search(title):
        return "termination"
    if AMENDMENT_TITLE.search(title):
        return "amendment"
    if CONTRACT_TITLE.search(title):
        return "contract"
    if INTENT_TITLE.search(title):
        return "intent"
    if OTHER_TITLE.search(title):
        return "other"
    if _canon.is_non_award_rejection_title(title):
        return "other"
    if FULL_TENDER_TITLE.fullmatch(title) and not NOT_TENDER.search(title):
        return "tender"
    if match := PRIMARY_RESULT.search(title):
        if match["candidate"]:
            return "candidate"
        if match["framework"]:
            return "framework"
        return "award"
    if not _QUAL_OR_AUDIT_RESULT.search(title) and _GENERIC_AWARD_RESULT_SUFFIX.search(title):
        return "award"
    return None


def primary_title(doc: Document) -> PrimaryTitle | None:
    if not doc.blocks:
        return None
    first = doc.blocks[0]
    if first["kind"] != "heading" or first.get("level") not in (1, 2, 3):
        return None
    span = doc.block_span(first["index"])
    kind = classify_title_text(span.text)
    return PrimaryTitle(kind, span) if kind is not None else None
