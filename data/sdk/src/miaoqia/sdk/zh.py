"""中文公告常见取值的确定性解析：金额、时间。解析失败返回 None，由解析器决定降级或进入复核。"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

UNITS = {"元": Decimal(1), "万元": Decimal(10_000), "亿元": Decimal(100_000_000)}
MAX_PLAUSIBLE_CNY = Decimal("50000000000")
_VALID_GROUPED_NUM_RE = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")


def parse_strict_grouped_decimal(raw: object) -> Decimal | None:
    """Parse a decimal requiring strict 3-digit grouping whenever commas appear.

    Rejects malformed comma-concatenated strings like ``"100000,60000"`` or
    ``"111331,68431.9"`` instead of silently concatenating them into 10,000x values.
    """
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, float):
        try:
            d = Decimal(str(raw))
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    if not isinstance(raw, str):
        return None
    s = raw.strip().replace("，", ",").lstrip("￥¥").strip()
    if not s:
        return None
    if "," in s and not _VALID_GROUPED_NUM_RE.fullmatch(s):
        return None
    try:
        d = Decimal(s.replace(",", ""))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None
DIGIT = {"零": 0, "〇": 0, "壹": 1, "一": 1, "贰": 2, "二": 2, "两": 2, "叁": 3, "三": 3, "肆": 4, "四": 4,
         "伍": 5, "五": 5, "陆": 6, "六": 6, "柒": 7, "七": 7, "捌": 8, "八": 8, "玖": 9, "九": 9}
SMALL = {"拾": 10, "十": 10, "佰": 100, "百": 100, "仟": 1000, "千": 1000}
BIG = {"万": 10_000, "亿": 100_000_000}


def _upper_to_decimal(s: str) -> Decimal | None:
    """大写金额：叁佰贰拾万元整、壹仟零伍拾元伍角。"""
    s = s.replace("人民币", "").replace("整", "").replace("正", "").strip()
    if not s or any(ch not in DIGIT and ch not in SMALL and ch not in BIG and ch not in "元圆角分" for ch in s):
        return None
    if re.search(r"[元圆]", s):
        yuan_part, frac = re.split(r"[元圆]", s, maxsplit=1)
    else:
        yuan_part, frac = s, ""
    total, section, digit = 0, 0, 0
    for ch in yuan_part:
        if ch in DIGIT:
            digit = DIGIT[ch]
        elif ch in SMALL:
            section += (digit or 1) * SMALL[ch]
            digit = 0
        elif ch in BIG:
            section += digit
            total += section * BIG[ch]
            section, digit = 0, 0
    total += section + digit
    cents = Decimal(0)
    m = re.match(r"(?:([^角分])角)?(?:([^角分])分)?", frac or "")
    if m and m.group(1) in DIGIT:
        cents += Decimal(DIGIT[m.group(1)]) / 10
    if m and m.group(2) in DIGIT:
        cents += Decimal(DIGIT[m.group(2)]) / 100
    if not any(ch in DIGIT or ch in SMALL for ch in yuan_part) and cents == 0:
        return None
    return Decimal(total) + cents


def parse_money(text: str, default_unit: str | None = None) -> tuple[str, str] | None:
    """返回 (十进制字符串（人民币元）, 币种)。支持“320 万元”“￥3,200,000.00”“3200000 元”与大写金额。

    原文未写单位时不猜测，返回 None；除非调用方给出 default_unit（例如表头“投标保证金（万元）”）。
    """
    norm_text = re.sub(r"(?<=\d)\s*\.\s*(?=\d)", ".", text)
    norm_text = re.sub(r"(\.[0-9]+)\r?\n[ \t]*(?=[0-9])", r"\1", norm_text)
    norm_text = re.sub(r"(?<=\d)\.00\.00(?=\s*(?:亿元|万元|元|\(|（|$))", ".00", norm_text)
    if default_unit is not None and re.fullmatch(r"\s*(?:[￥¥]\s*)?[0-9][0-9,]*(?:\.[0-9]+)?\s*", norm_text):
        raw_num = norm_text.strip().lstrip("￥¥").strip()
        dec_num = parse_strict_grouped_decimal(raw_num)
        if dec_num is None:
            return None
        val = dec_num * UNITS[default_unit]
        if val > MAX_PLAUSIBLE_CNY:
            return None
        return _fmt(val), "CNY"
    t = norm_text.strip().replace("，", ",").replace("（", "(").replace("）", ")")
    m = re.search(
        r"(?:人民币|￥|¥|RMB)?\s*(?<![0-9.])([0-9][0-9,]*(?:\.[0-9]+)?)\s*"
        r"(?:\(\s*(?:人民币)?\s*(亿元|万元|元)\s*\)|(亿元|万元|元))",
        t,
    )
    if not m:
        m2 = re.search(r"[￥¥]\s*([0-9][0-9,]*(?:\.[0-9]+)?)", t)
        if m2:
            m = m2
            unit = Decimal(1)
        else:
            up = _upper_to_decimal(re.sub(r"[\s(（].*$", "", t))
            if up is None or up > MAX_PLAUSIBLE_CNY:
                return None
            return _fmt(up), "CNY"
    else:
        unit = UNITS[m.group(2) or m.group(3)]
    raw_num = m.group(1)
    dec_num = parse_strict_grouped_decimal(raw_num)
    if dec_num is None:
        return None
    value = dec_num * unit
    if unit == UNITS["万元"]:
        upper_m = re.search(
            r"[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿]{2,}(?:元|圆)(?:[零〇壹贰叁肆伍陆柒捌玖角分]*[整正]?)?",
            t,
        )
        if upper_m:
            up = _upper_to_decimal(upper_m.group(0))
            if up is not None and up >= Decimal("1000") and Decimal("9000") <= (value / up) <= Decimal("11000"):
                return (_fmt(up), "CNY") if up <= MAX_PLAUSIBLE_CNY else None
    if value > MAX_PLAUSIBLE_CNY:
        return None
    return _fmt(value), "CNY"


def _fmt(v: Decimal) -> str:
    s = format(v.normalize(), "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


_MULTI_LOT_LEAD_STRIP_RE = re.compile(
    r"^(?:(?:预算金额|最高限价|招标控制价|控制价|采购预算)\s*[：:]\s*)?"
    r"(?:人民币|RMB|约)?\s*"
)
_MULTI_LOT_MARKER_RE = re.compile(
    r"(?:"
    r"第\s*(?:[一二三四五六七八九十百]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2})\s*(?:标段|分包|标包|包件|标项|包)"
    r"|(?:[一二三四五六七八九十]+|[0-9]{1,2})\s*(?:标段|分包|标包|包件|标项|包)"
    r"|(?:标段|分包|标包|包件|标项|包)\s*(?:[一二三四五六七八九十]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2})"
    r")"
)
_MULTI_LOT_AMOUNT_RE = re.compile(
    r"(?:人民币|￥|¥|RMB)?\s*(?<![0-9.])([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*"
    r"(?:\(\s*(?:人民币)?\s*(亿元|万元|元)\s*\)|(亿元|万元|元))"
)
_MULTI_LOT_UNIT_RATE_AFTER_RE = re.compile(
    r"^\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)",
    re.IGNORECASE,
)


def parse_multi_lot_money_cny(text: str) -> Decimal | None:
    """Sum explicit per-lot CNY amounts when raw text lists lot allocations without a leading total."""
    if not isinstance(text, str):
        return None
    stripped = _MULTI_LOT_LEAD_STRIP_RE.sub("", text.strip(), count=1).strip()
    if not stripped:
        return None
    matches = list(_MULTI_LOT_MARKER_RE.finditer(stripped))
    if len(matches) < 2 or matches[0].start() != 0:
        return None

    total = Decimal(0)
    for idx, marker in enumerate(matches):
        seg_start = marker.end()
        seg_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(stripped)
        seg = stripped[seg_start:seg_end]
        if idx == len(matches) - 1 and "。" in seg:
            seg = seg.split("。", 1)[0]
        seg_norm = re.sub(
            r"(?<=\d)\s*\.\s*(?=\d)",
            ".",
            seg.replace("，", ",").replace("（", "(").replace("）", ")"),
        )
        amt_matches = list(_MULTI_LOT_AMOUNT_RE.finditer(seg_norm))
        if not amt_matches:
            return None
        chosen: Decimal | None = None
        for m in amt_matches:
            if _MULTI_LOT_UNIT_RATE_AFTER_RE.match(seg_norm[m.end():]):
                return None
            unit_key = m.group(2) or m.group(3)
            raw_num = re.sub(r"\s+", "", m.group(1))
            dec_num = parse_strict_grouped_decimal(raw_num)
            if dec_num is None:
                return None
            try:
                val = dec_num * UNITS[unit_key]
            except KeyError:
                return None
            prefix = seg_norm[max(0, m.start() - 12):m.start()]
            has_incl = "含税" in prefix and "不含税" not in prefix
            if has_incl:
                chosen = val
                break
            if chosen is None:
                chosen = val
        if chosen is None or chosen <= 0:
            return None
        total += chosen
    return total if 0 < total <= MAX_PLAUSIBLE_CNY else None


def parse_multi_lot_money(text: str) -> tuple[str, str] | None:
    """Return (formatted CNY decimal string, 'CNY') when text is a multi-lot allocation without leading total."""
    total = parse_multi_lot_money_cny(text)
    return (_fmt(total), "CNY") if total is not None else None


DATE = re.compile(
    r"(\d{4})\s*(?:年|-|/|\.)\s*(\d{1,2})\s*(?:月|-|/|\.)\s*(\d{1,2})\s*日?"
    r"(?:\s*(上午|下午)?\s*(\d{1,2})\s*(?:时|点|:|：)\s*(\d{1,2})?\s*(?:分)?\s*(?:(?::|：)\s*(\d{1,2})\s*秒?)?)?"
)
COMPACT_DATE = re.compile(r"(?<![A-Za-z0-9_-])(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?![A-Za-z0-9_-])")


_RANGE_TAIL_MONTH_DAY_RE = re.compile(
    r"^\s*起?\s*(?:至|到|~|～|—|–|-)\s*"
    r"(?:(\d{1,2})\s*月\s*(\d{1,2})\s*日?|(\d{1,2})\s*[-/.]\s*(\d{1,2}))"
    r"(?:\s*(上午|下午)?\s*(\d{1,2})\s*(?:时|点|:|：)\s*(\d{1,2})?\s*(?:分)?\s*(?:(?::|：)\s*(\d{1,2})\s*秒?)?)?"
)


def parse_datetime(
    text: str, tz: str = "+08:00", *, pick_last: bool = False, end_of_day: bool = False
) -> tuple[str, str, str] | None:
    """返回 (UTC 时间 RFC 3339, 精度 day|minute|second, 原始时区)。精度为日时默认取原始时区当日零点，end_of_day=True 取 23:59:59。"""
    sign = 1 if tz[0] == "+" else -1
    offset = timezone(sign * timedelta(hours=int(tz[1:3]), minutes=int(tz[4:6])))
    m = None
    if pick_last:
        all_dates = list(DATE.finditer(text))
        if all_dates:
            m = all_dates[-1]
    else:
        m = DATE.search(text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        ampm, hh, mm, ss = m.group(4), m.group(5), m.group(6), m.group(7)
        if pick_last:
            tail = _RANGE_TAIL_MONTH_DAY_RE.match(text[m.end():])
            if tail:
                mo_s = tail.group(1) or tail.group(3)
                d_s = tail.group(2) or tail.group(4)
                end_mo, end_d = int(mo_s), int(d_s)
                if 1 <= end_mo <= 12 and 1 <= end_d <= 31:
                    if (end_mo, end_d) < (mo, d):
                        y += 1
                    mo, d = end_mo, end_d
                    ampm, hh, mm, ss = tail.group(5), tail.group(6), tail.group(7), tail.group(8)
    else:
        cm = None
        if pick_last:
            all_compact = list(COMPACT_DATE.finditer(text))
            if all_compact:
                cm = all_compact[-1]
        else:
            cm = COMPACT_DATE.search(text)
        if not cm:
            return None
        y, mo, d = int(cm.group(1)), int(cm.group(2)), int(cm.group(3))
        ampm = hh = mm = ss = None
    try:
        if hh is None:
            if end_of_day:
                local = datetime(y, mo, d, 23, 59, 59, tzinfo=offset)
            else:
                local = datetime(y, mo, d, tzinfo=offset)
            precision = "day"
        else:
            h = int(hh)
            if ampm == "下午" and h < 12:
                h += 12
            local = datetime(y, mo, d, h, int(mm or 0), int(ss or 0), tzinfo=offset)
            precision = "second" if ss else "minute"
    except ValueError:
        return None
    utc = local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return utc, precision, tz
