"""Deterministic GB/T 2260 administrative region resolver and verbatim document span finder.

Never fabricates region codes: only resolves curated province/municipality/prefecture names
and always returns verbatim sub-Spans satisfying doc.quote(span.locator()) == span.text.
"""
from __future__ import annotations

import re

from .document import Document, Span

# 31 provincial-level divisions (full & standard short names).
PROVINCES: dict[str, str] = {
    "北京市": "110000", "北京": "110000",
    "天津市": "120000", "天津": "120000",
    "河北省": "130000", "河北": "130000",
    "山西省": "140000", "山西": "140000",
    "内蒙古自治区": "150000", "内蒙古": "150000",
    "辽宁省": "210000", "辽宁": "210000",
    "吉林省": "220000", "吉林": "220000",
    "黑龙江省": "230000", "黑龙江": "230000",
    "上海市": "310000", "上海": "310000",
    "江苏省": "320000", "江苏": "320000",
    "浙江省": "330000", "浙江": "330000",
    "安徽省": "340000", "安徽": "340000",
    "福建省": "350000", "福建": "350000",
    "江西省": "360000", "江西": "360000",
    "山东省": "370000", "山东": "370000",
    "河南省": "410000", "河南": "410000",
    "湖北省": "420000", "湖北": "420000",
    "湖南省": "430000", "湖南": "430000",
    "广东省": "440000", "广东": "440000",
    "广西壮族自治区": "450000", "广西": "450000",
    "海南省": "460000", "海南": "460000",
    "重庆市": "500000", "重庆": "500000",
    "四川省": "510000", "四川": "510000",
    "贵州省": "520000", "贵州": "520000",
    "云南省": "530000", "云南": "530000",
    "西藏自治区": "540000", "西藏": "540000",
    "陕西省": "610000", "陕西": "610000",
    "甘肃省": "620000", "甘肃": "620000",
    "青海省": "630000", "青海": "630000",
    "宁夏回族自治区": "640000", "宁夏": "640000",
    "新疆维吾尔自治区": "650000", "新疆": "650000",
}

# Curated prefecture-level & county-level cities plus the 4 direct-administered municipalities
# (exact GB/T 2260 codes). Including municipalities here ensures leftmost city-tier matching
# resolves e.g. "上海市南京东路100号" to 310000 rather than 320100.
CITIES: dict[str, str] = {
    # Direct-administered municipalities & districts
    "北京市": "110000", "北京": "110000",
    "天津市": "120000", "天津": "120000",
    "上海市": "310000", "上海": "310000",
    "重庆市": "500000", "重庆": "500000",
    "万州区": "500101", "万州": "500101",
    # All 16 Anhui prefecture-level cities
    "合肥市": "340100", "合肥": "340100",
    "芜湖市": "340200", "芜湖": "340200",
    "蚌埠市": "340300", "蚌埠": "340300",
    "淮南市": "340400", "淮南": "340400",
    "马鞍山市": "340500", "马鞍山": "340500",
    "淮北市": "340600", "淮北": "340600",
    "铜陵市": "340700", "铜陵": "340700",
    "安庆市": "340800", "安庆": "340800",
    "黄山市": "341000", "黄山": "341000",
    "滁州市": "341100", "滁州": "341100",
    "阜阳市": "341200", "阜阳": "341200",
    "宿州市": "341300", "宿州": "341300",
    "六安市": "341500", "六安": "341500",
    "亳州市": "341600", "亳州": "341600",
    "池州市": "341700", "池州": "341700",
    "宣城市": "341800", "宣城": "341800",
    # All 13 Jiangsu prefecture-level cities
    "南京市": "320100", "南京": "320100",
    "无锡市": "320200", "无锡": "320200",
    "徐州市": "320300", "徐州": "320300",
    "常州市": "320400", "常州": "320400",
    "苏州市": "320500", "苏州": "320500",
    "南通市": "320600", "南通": "320600",
    "连云港市": "320700", "连云港": "320700",
    "淮安市": "320800", "淮安": "320800",
    "盐城市": "320900", "盐城": "320900",
    "扬州市": "321000", "扬州": "321000",
    "镇江市": "321100", "镇江": "321100",
    "泰州市": "321200", "泰州": "321200",
    "宿迁市": "321300", "宿迁": "321300",
    # Major Sichuan cities
    "成都市": "510100", "成都": "510100",
    "泸州市": "510500", "泸州": "510500",
    "德阳市": "510600", "德阳": "510600",
    "绵阳市": "510700", "绵阳": "510700",
    "南充市": "511300", "南充": "511300",
    "宜宾市": "511500", "宜宾": "511500",
    # Major Hubei cities
    "武汉市": "420100", "武汉": "420100",
    "宜昌市": "420500", "宜昌": "420500",
    "襄阳市": "420600", "襄阳": "420600",
    # Major Hunan cities
    "长沙市": "430100", "长沙": "430100",
    "株洲市": "430200", "株洲": "430200",
    "湘潭市": "430300", "湘潭": "430300",
    "衡阳市": "430400", "衡阳": "430400",
    "岳阳市": "430600", "岳阳": "430600",
    # Major Henan cities
    "郑州市": "410100", "郑州": "410100",
    "洛阳市": "410300", "洛阳": "410300",
    # Major Shaanxi cities
    "西安市": "610100", "西安": "610100",
    "宝鸡市": "610300", "宝鸡": "610300",
    "咸阳市": "610400", "咸阳": "610400",
    # Major Shanxi cities
    "太原市": "140100", "太原": "140100",
    "大同市": "140200", "大同": "140200",
    # Major Jiangxi cities & counties
    "南昌市": "360100", "南昌": "360100",
    "景德镇市": "360200", "景德镇": "360200",
    "萍乡市": "360300", "萍乡": "360300",
    "九江市": "360400", "九江": "360400",
    "湖口县": "360429",
    "新余市": "360500", "新余": "360500",
    "鹰潭市": "360600", "鹰潭": "360600",
    "赣州市": "360700", "赣州": "360700",
    "吉安市": "360800", "吉安": "360800",
    "万安县": "360828",
    "宜春市": "360900", "宜春": "360900",
    "抚州市": "361000", "抚州": "361000",
    "南城县": "361021",
    "乐安县": "361025",
    "上饶市": "361100", "上饶": "361100",
    "玉山县": "361123",
    # Additional Sichuan / Xinjiang divisions
    "北川羌族自治县": "510726",
    "胡杨河市": "659010",
    "民丰县": "653227",
    # Major Guangdong cities
    "广州市": "440100", "广州": "440100",
    "深圳市": "440300", "深圳": "440300",
    "珠海市": "440400", "珠海": "440400",
    "佛山市": "440600", "佛山": "440600",
    "湛江市": "440800", "湛江": "440800",
    "惠州市": "441300", "惠州": "441300",
    "东莞市": "441900", "东莞": "441900",
    # Major Zhejiang cities
    "杭州市": "330100", "杭州": "330100",
    "宁波市": "330200", "宁波": "330200",
    "温州市": "330300", "温州": "330300",
    "嘉兴市": "330400", "嘉兴": "330400",
    "绍兴市": "330600", "绍兴": "330600",
    "金华市": "330700", "金华": "330700",
    "衢州市": "330800", "衢州": "330800",
    "江山市": "330881",
    # Major Shandong cities
    "济南市": "370100", "济南": "370100",
    "青岛市": "370200", "青岛": "370200",
    "烟台市": "370600", "烟台": "370600",
    "潍坊市": "370700", "潍坊": "370700",
    # Major Fujian cities
    "福州市": "350100", "福州": "350100",
    "厦门市": "350200", "厦门": "350200",
    "泉州市": "350500", "泉州": "350500",
    # Other provincial capitals & major cities
    "昆明市": "530100", "昆明": "530100",
    "贵阳市": "520100", "贵阳": "520100",
    "南宁市": "450100", "南宁": "450100",
    "海口市": "460100", "海口": "460100",
    "沈阳市": "210100", "沈阳": "210100",
    "大连市": "210200", "大连": "210200",
    "长春市": "220100", "长春": "220100",
    "哈尔滨市": "230100", "哈尔滨": "230100",
    "石家庄市": "130100", "石家庄": "130100",
    "唐山市": "130200", "唐山": "130200",
    "保定市": "130600", "保定": "130600",
    "呼和浩特市": "150100", "呼和浩特": "150100",
    "兰州市": "620100", "兰州": "620100",
    "银川市": "640100", "银川": "640100",
    "西宁市": "630100", "西宁": "630100",
    "乌鲁木齐市": "650100", "乌鲁木齐": "650100",
    "拉萨市": "540100", "拉萨": "540100",
    # Expanded prefecture-level cities, autonomous prefectures & counties
    "内江市": "511000", "内江": "511000",
    "乐山市": "511100", "乐山": "511100",
    "眉山市": "511400", "眉山": "511400",
    "广安市": "511600", "广安": "511600",
    "达州市": "511700", "达州": "511700",
    "自贡市": "510300", "自贡": "510300",
    "攀枝花市": "510400", "攀枝花": "510400",
    "遂宁市": "510900", "遂宁": "510900",
    "广元市": "510800", "广元": "510800",
    "资阳市": "512000", "资阳": "512000",
    "凉山彝族自治州": "513400",
    "金堂县": "510121",
    "江门市": "440700", "江门": "440700",
    "韶关市": "440200", "韶关": "440200",
    "中山市": "442000", "中山": "442000",
    "汕头市": "440500", "汕头": "440500",
    "茂名市": "440900", "茂名": "440900",
    "化州市": "440982",
    "肇庆市": "441200", "肇庆": "441200",
    "梅州市": "441400", "梅州": "441400",
    "清远市": "441800", "清远": "441800",
    "揭阳市": "445200", "揭阳": "445200",
    "湘西土家族苗族自治州": "433100",
    "永顺县": "433127",
    "邵阳市": "430500", "邵阳": "430500",
    "城步苗族自治县": "430529",
    "常德市": "430700", "常德": "430700",
    "益阳市": "430900", "益阳": "430900",
    "郴州市": "431000", "郴州": "431000",
    "永州市": "431100", "永州": "431100",
    "怀化市": "431200", "怀化": "431200",
    "娄底市": "431300", "娄底": "431300",
    "开封市": "410200", "开封": "410200",
    "焦作市": "410800", "焦作": "410800",
    "新乡市": "410700", "新乡": "410700",
    "安阳市": "410500", "安阳": "410500",
    "平顶山市": "410400", "平顶山": "410400",
    "许昌市": "411000", "许昌": "411000",
    "南阳市": "411300", "南阳": "411300",
    "商丘市": "411400", "商丘": "411400",
    "信阳市": "411500", "信阳": "411500",
    "周口市": "411600", "周口": "411600",
    "驻马店市": "411700", "驻马店": "411700",
    "濮阳市": "410900", "濮阳": "410900",
    "漯河市": "411100", "漯河": "411100",
    "三门峡市": "411200", "三门峡": "411200",
    "鹤壁市": "410600", "鹤壁": "410600",
    "长治市": "140400", "长治": "140400",
    "营口市": "210800", "营口": "210800",
    "潜山市": "340882",
    "庐江县": "340124",
    "柯桥区": "330603",
    "湖州市": "330500", "湖州": "330500",
    "舟山市": "330900", "舟山": "330900",
    "台州市": "331000", "台州": "331000",
    "丽水市": "331100", "丽水": "331100",
    "荆州市": "421000", "荆州": "421000",
    "黄冈市": "421100", "黄冈": "421100",
    "孝感市": "420900", "孝感": "420900",
    "十堰市": "420300", "十堰": "420300",
    "黄石市": "420200", "黄石": "420200",
    "荆门市": "420800", "荆门": "420800",
    "咸宁市": "421200", "咸宁": "421200",
    "随州市": "421300", "随州": "421300",
    "恩施土家族苗族自治州": "422800",
    "遵义市": "520300", "遵义": "520300",
    "安顺市": "520400", "安顺": "520400",
    "毕节市": "520500", "毕节": "520500",
    "铜仁市": "520600", "铜仁": "520600",
}

REGION_CODES: dict[str, str] = {**PROVINCES, **CITIES}

_CITY_PATTERN = re.compile("|".join(re.escape(k) for k in sorted(CITIES, key=len, reverse=True)))
_PROVINCE_PATTERN = re.compile("|".join(re.escape(k) for k in sorted(PROVINCES, key=len, reverse=True)))
_REGION_ANY = "|".join(re.escape(k) for k in sorted(REGION_CODES, key=len, reverse=True))
# Cross-province co-brand / branch institutions (e.g. "北京天坛医院安徽医院", "上海市第六人民医院安徽医院"):
# extract the local host region before the trailing campus/branch institution noun instead of the parent brand city.
_COBRAND_HOST_PATTERN = re.compile(
    r"(?:大学|学院|医院|医学院|研究院|总院|医学中心|中心)[^\n，,。；;]{0,16}?"
    rf"({_REGION_ANY})"
    r"(?:(?:总|分|第一|第二|第三|第四|附属|妇女儿童|儿童|肿瘤|中医|口腔|康复|精神|传染|眼科|骨科|人民医院|中心)?医院|分院|院区|医疗中心|医学中心|中心|校区)"
)

LOCATION_LABELS = [
    "项目地点", "建设地点", "实施地点", "工程地点",
    "行政区划", "所在地区", "项目所在地区", "项目所在地",
]


_ROAD_LANDMARK_SUFFIX = re.compile(
    r"^(?:[东南西北中])?(?:路|街|大道|大街|巷|胡同|弄|道|门|桥|广场|公园|花园|大厦|大楼|小区|新村)"
)
_ADMIN_UNIT_SUFFIXES = ("市", "省", "区", "县", "自治州", "盟", "旗", "自治区")


def _first_non_road_match(pattern: re.Pattern[str], text: str) -> re.Match[str] | None:
    for m in pattern.finditer(text):
        key = m.group(0)
        if not key.endswith(_ADMIN_UNIT_SUFFIXES) and _ROAD_LANDMARK_SUFFIX.match(text[m.end():]):
            continue
        return m
    return None


def _match_region_span(text: str) -> tuple[str, int, int] | None:
    pos = 0
    last_host: tuple[str, int, int] | None = None
    while m := _COBRAND_HOST_PATTERN.search(text, pos):
        key = m.group(1)
        last_host = (REGION_CODES[key], m.start(1), m.end(1))
        # Advance by 1 so overlapping chains like "...北京儿童医院新疆医院" still evaluate "医院新疆医院".
        pos = m.start() + 1
    if last_host is not None:
        return last_host
    if m := _first_non_road_match(_CITY_PATTERN, text):
        return CITIES[m.group(0)], m.start(), m.end()
    if m := _first_non_road_match(_PROVINCE_PATTERN, text):
        return PROVINCES[m.group(0)], m.start(), m.end()
    return None


def resolve_region(name: str) -> str | None:
    """Resolve a Chinese region name or address string to a 6-digit GB/T 2260 code, or None."""
    if not isinstance(name, str):
        return None
    cleaned = name.strip()
    if not cleaned:
        return None
    if cleaned in REGION_CODES:
        return REGION_CODES[cleaned]
    matched = _match_region_span(cleaned)
    return matched[0] if matched is not None else None


def _sub_span_match(doc: Document, span: Span) -> Span | None:
    if span.block_end is not None or not span.text:
        return None
    if span.text in REGION_CODES:
        return span if doc.quote(span.locator()) == span.text else None
    matched = _match_region_span(span.text)
    if matched is None:
        return None
    _, start_off, end_off = matched
    sub = Span(
        text=span.text[start_off:end_off],
        block=span.block,
        char_start=span.char_start + start_off,
        char_end=span.char_start + end_off,
        row=span.row,
        col=span.col,
    )
    return sub if doc.quote(sub.locator()) == sub.text else None


def find_title_region_span(doc: Document, title_span: Span | None) -> Span | None:
    """Resolve a verbatim region sub-span strictly inside an already-verified notice title Span."""
    if title_span is None:
        return None
    return _sub_span_match(doc, title_span)


def find_region_span(
    doc: Document,
    *,
    buyer_span: Span | None = None,
    allow_title_or_buyer: bool = False,
) -> Span | None:
    """Find a verbatim region Span in doc from explicit labeled location fields.

    Per notice.schema.json (location = project implementation site; do not conflate with
    buyer registration or portal banner), title/buyer fallback is opt-in via allow_title_or_buyer=True.
    """
    if (labeled := doc.find_labeled(LOCATION_LABELS)) is not None:
        if (found := _sub_span_match(doc, labeled)) is not None:
            return found
    if not allow_title_or_buyer:
        return None
    if doc.blocks and doc.blocks[0].get("kind") != "table" and doc.blocks[0].get("text"):
        title_span = doc.block_span(0)
        if (found := _sub_span_match(doc, title_span)) is not None:
            return found
    if buyer_span is not None:
        if (found := _sub_span_match(doc, buyer_span)) is not None:
            return found
    return None
