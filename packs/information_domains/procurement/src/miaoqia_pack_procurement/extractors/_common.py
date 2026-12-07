"""采购各阶段公告解析器的公共辅助函数（纯规范化文档只读，不依赖站点与基础设施）。"""
from __future__ import annotations

import re

from miaoqia.sdk import Document, ExtractionContext, find_buyer_region_span, find_region_span, find_title_region_span
from miaoqia.sdk.document import Span, TextUnit
from miaoqia.sdk.zh import UNITS as ZH_UNITS, parse_money, parse_multi_lot_money

from .notice_title import FULL_TENDER_TITLE, NOT_TENDER, TENDER_MARK, TitleKind, classify_title_text, primary_title

SUBJECT_CATEGORY_SCHEME = "miaoqia:procurement-subject"
SUBJECT_CATEGORY_SCHEME_VERSION = "1.0.0"

BARE_GENERIC_ORG_SUFFIXES = frozenset({
    "人民医院",
    "中医院",
    "中心医院",
    "中心卫生院",
    "卫生院",
    "公安局",
    "教育局",
    "人民政府",
})

EMPLOYEE_CHECKUP_TITLE_RE = re.compile(r"(?:员工|职工|干部|人员|全员|劳模|离退休).{0,8}体检|健康体检")
MEDICAL_DEVICE_TITLE_RE = re.compile(
    r"医疗设备|医疗器械|医用设备|彩超|(?<![\u4e00-\u9fff])彩超|超声(?!波(?:清洗|流量|探伤|焊接|破碎|萃取|水表|液位计|物位计|测厚|测距|热量表|燃气表|风速|雷达))"
    r"|磁共振|核磁|(?<![A-Za-z0-9])(?:MRI|DSA)(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])DR(?![A-Za-z0-9])(?!.{0,4}(?:容灾|演练|灾备|备份))"
    r"|(?<![A-Za-z0-9])CT(?![A-Za-z0-9])(?!(?:柜|互感器|/[Pp][Tt]))(?!.{0,4}(?:电流互感|互感器))"
    r"|X射线|监护仪|呼吸机|麻醉机|内镜|内窥镜"
    r"|PCR仪|荧光定量PCR|病房基础设备|耳鼻喉科设备|口腔设备|检验设备|监护设备|消毒供应|内镜系统|骨科设备|康复类?设备|正电子发射|PET-?CT"
    r"|(?:血液|生化|免疫|临床|医用|血气|尿液|凝血|细菌|基因|微生物|流式|核酸).{0,4}分析仪"
    r"|(?:医疗|医学|临床|检验科|医院).{0,4}检验设备"
    r"|医用|病床|除颤|透析|灭菌器|手术室(?!.{0,8}(?:装修|改造|净化工程|施工|扩建))|影像设备|口腔综合"
)
MEDICAL_PHARMA_VET_TITLE_RE = re.compile(
    r"(?:药品|西药|中成药|中药饮片|疫苗|动物防疫|动物疫病|兽药|兽医|畜牧防疫|血清|中药材)(?:采购|配送|集中采购)?"
)
_UNCONDITIONAL_NON_MEDICAL_TITLE_RE = re.compile(r"机房屏蔽|屏蔽工程|射线防护(?:工程|改造|施工)?")
NON_MEDICAL_EQUIPMENT_TITLE_RE = re.compile(
    r"(?:工业|显微|纳米)\s*CT|无损检测|(?:工业|超导)\s*X\s*射线|X\s*射线(?:探伤|衍射|光电子|能谱|荧光|晶体)"
    r"|同步辐射|激光平台|激光加工|激光切割|激光焊接|激光清洗"
    r"|(?:金属|水质|烟气|尾气|气体).{0,4}分析仪|动物防疫|动物疫病|兽用|兽医|畜牧(?:防疫|局|站|场|中心)?|动物医院|宠物医院|动物诊疗"
    r"|超声波?(?:水表|液位计|物位计|测厚|测距|热量表|燃气表|风速|雷达|清洗|流量|探伤|焊接|破碎|萃取)"
    r"|机房屏蔽|屏蔽工程|射线防护(?:工程|改造|施工)?"
)
_CLINICAL_MEDICAL_CUE_RE = re.compile(r"医疗|医用|临床|病理|放疗|放射科|影像科|体检")
HOSPITAL_NON_DEVICE_TITLE_RE = re.compile(
    r"(?:医院|卫生院|门诊部?|住院部?|病房|发热门诊|院区).{0,20}(?:"
    r"建设工程|新建工程|改扩建|改造工程|修缮|装修|防水|消防|空调|保洁|物业|保安|安保|食堂|膳食|被服洗涤|医疗废物"
    r"|信息化|信息系统|软件|运维|等保|网络安全|数据中心|机房|服务器|云平台|医保接口|弱电|视频监控|办公电脑|小程序|公众号"
    r"|HIS|PACS|LIS|EMR|电子病历|智慧医院|互联网医院"
    r")"
)
PURE_GUARD_ESCORT_TITLE_RE = re.compile(
    r"(?:保安(?:人员|力量)?|门卫|门岗|巡逻|护卫|特勤|秩序维护)(?:服务|外包|驻点|看护|执勤|项目|采购)?"
    r"|保安看护|专案保安|保安执勤|校园保安|医院保安|安保外包|安保项目|安保人员|安保力量|校园安保|安全保卫|人防服务|治安巡防|值守服务|安检服务|安检人员"
    r"|物业[（(]?(?:安保|保安|保洁)[）)]?服务|安保服务|武装押运|押运寄库|守押|押运|警服|制服|被装|劳务外包|劳保用品"
    r"|后勤(?:保障|管理)?服务?|后勤外包|校园消防|消防外包|消控室(?:值守|运维|服务)?"
    r"|消防设施(?:年度)?(?:检测|维保)|消防维保|消防器材|灭火器|微型消防站|防雷检测|物业服务|物业管理|保洁服务|保洁外包"
)
IT_WEAK_CURRENT_CUE_RE = re.compile(
    r"视频监控|安防监控|监控系统|摄像|门禁系统|门禁|道闸|安检仪|安检设备|安保设施|安防设施|弱电工程|弱电系统|弱电|信息系统|软件系统|软件采购|软件开发"
    r"|智能化系统|智能化工程|信息化|服务器|交换机|网络设备|网络安全|等保|信创|大数据|云平台|安防设备|指挥中心|机房"
)

_TITLE_SUBJECT_CATEGORY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("medical_equipment", MEDICAL_DEVICE_TITLE_RE),
    ("it_software", re.compile(
        r"信息化|软件开发|软件采购|软件系统|应用系统|管理平台|数据平台|大数据|云计算|云平台|云服务|信创|等保"
        r"|网络安全|信息安全|数据库|服务器|存储设备|机房建设|智慧校园|智慧医院|智慧政务|数字化转型"
        r"|(?<![A-Za-z0-9])(?:ERP|OA系统|HIS|PACS|LIS)(?![A-Za-z0-9])"
    )),
    ("security_weak_current", re.compile(
        r"视频监控|安防监控|智能化工程|弱电工程|弱电系统|门禁系统|一卡通|巡更|道闸|周界报警|安防设备|指挥中心|监控摄像|LED显示屏|拼接屏|电子警察|交通信号"
    )),
    ("electrical_power", re.compile(
        r"变电站|输变电|配电|供电|电网|光伏|风电|储能|新能源发电|电力线路|高低压柜|变压器|充电桩|电力工程"
    )),
    ("municipal_infrastructure", re.compile(
        r"市政工程|道路工程|公路工程|桥梁工程|隧道工程|供水管网|排水管网|燃气管网|供热|热力管网|路灯|照明工程|园林绿化|绿化养护|地铁|轨道交通|机场|港口|码头"
    )),
    ("water_conservancy_agriculture", re.compile(
        r"水利工程|水库|堤防|灌区|河道治理|防洪|高标准农田|农田水利|林业|森林|草原|生态修复|水土保持|畜牧|渔业|种业"
    )),
    ("environmental_protection", re.compile(
        r"污水处理|垃圾处理|垃圾焚烧|固废|危废|土壤修复|环境监测|大气监测|水质监测|环保设备|生态环保|除臭|渗滤液"
    )),
    ("construction_engineering", re.compile(
        r"建筑工程|施工总承包|房建工程|土建工程|装修装饰|装饰装修|幕墙工程|钢结构工程|新建工程|改扩建工程|维修改造工程|修缮工程|加固工程|施工工程"
    )),
    ("consulting_design", re.compile(
        r"工程勘察|工程设计|方案设计|施工图设计|工程监理|工程造价|造价咨询|招标代理|工程咨询|测绘服务|工程检测|消防设施(?:年度)?检测|可行性研究|初步设计"
    )),
    ("property_service", re.compile(
        r"物业管理|物业服务|保安服务|安保服务|保安看护|保洁服务|环卫保洁|垃圾清运|后勤服务|后勤保障|宿管|绿化保洁|园区物业"
    )),
    ("transport_logistics", re.compile(
        r"物流服务|货物运输|货运|客运|公交|班车|仓储|冷链|快递|邮政|配送服务|港口物流|航运"
    )),
    ("financial_legal_admin", re.compile(
        r"金融机构|银行开户|专户存放|保险服务|财产保险|责任保险|员工体检|职工体检|健康体检|法律顾问|律师事务所|法律服务|财务审计|会计师事务所|人力资源外包|劳务派遣|劳务外包"
    )),
    ("industrial_equipment", re.compile(
        r"工业设备|生产设备|制造设备|机床|数控|锅炉|空压机|电梯采购|电梯安装|电梯维保|叉车|起重机|行车|泵站设备|水泵|风机|压缩机|化工设备|矿山机械|工程机械|挖掘机|装载机"
    )),
    ("education_research", re.compile(
        r"教学设备|实训室|实验室设备|教学仪器|科研仪器|电教设备|图书采购|教材|课桌椅|录播教室|电子阅览室|实验台"
    )),
    ("building_materials", re.compile(
        r"水泥|钢材|钢筋|商品混凝土|混凝土|沥青|砂石|管材|电缆电线|电线电缆|防水材料|保温材料|型材|门窗|石材|瓷砖"
    )),
    ("office_supplies", re.compile(
        r"办公用品|办公耗材|打印纸|复印纸|硒鼓|墨盒|办公家具|文件柜|办公电脑|打印机|复印机|多功能一体机|扫描仪"
    )),
    ("food_catering", re.compile(
        r"食材配送|食堂食材|大米|食用油|粮油|肉类|生鲜|校园配餐|营养餐|膳食配送|净菜"
    )),
    ("vehicles_fuel", re.compile(
        r"车辆采购|公务用车|新能源汽车|特种车辆|消防车|救护车|洒水车|垃圾车|环卫车|客车|货车|校车|成品油|汽油|柴油|加油卡|汽车租赁|车辆维修"
    )),
)

INVALID_ORG = re.compile(
    r"详见(?:PDF|pdf)?附件|见(?:PDF|pdf)?附件|^[-—/\\无暂无空]+$"
    r"|^(?:(?:评标|评审)?专家\s*\d+|招标人代表\s*\d+)$"
    r"|综合评估得分|综合评标得分|经评审的投标价|否决投标|评分项|评审情况|除中标候选人之外"
)
JUNK_ORG_HEADERS = frozenset({
    "名称", "单位名称", "机构名称", "企业名称", "公司名称",
    "采购人", "采购人名称", "采购单位", "采购单位名称",
    "招标人", "招标人名称", "招标单位", "招标单位名称",
    "发包人", "发包人名称", "建设单位", "建设单位名称", "甲方", "甲方名称",
    "代理机构", "代理机构名称", "采购代理机构", "采购代理机构名称", "招标代理机构",
    "供应商", "供应商名称", "中标人", "中标人名称", "中标单位", "中标单位名称",
    "中标供应商", "中标供应商名称", "成交供应商", "成交供应商名称", "成交人",
    "投标人", "投标人名称", "报价人", "报价人名称", "候选人", "候选人名称",
    "包号", "包件号", "标段", "标段号", "标段名称", "分包号",
    "项目名称", "物资名称", "货物名称", "设备名称", "产品名称", "标的名称", "服务名称",
    "联系地址", "联系方式", "联系人", "地址", "供应商地址", "中标供应商地址", "成交供应商地址", "候选人地址", "投标人地址",
    "电话", "邮编", "备注", "序号", "排名", "合计", "小计",
    "预计需求金额", "预计需求金额（万元）", "预计需求金额(万元)", "预算金额",
    "投标报价（元）", "投标报价(元)", "质量目标", "环保目标（如有）", "安全目标（如有）", "工期（日历天）", "详细评",
    "工程总承包项目经理", "设计项目负责人", "施工项目负责人", "技术负责人", "施工员", "质量员", "材料员", "资料员", "安全员",
    "职务", "岗位", "姓名", "职称", "专业", "执业资格", "证书编号", "注册编号", "资格证书", "拟派项目经理", "总监理工程师",
    "包件名称", "标包名称", "分包名称",
})
_ESEAL_PLACEHOLDER_RE = re.compile(r"&&&[^&\n]{1,40}&&&")
_GLUED_ORG_CLAUSE_RE = re.compile(
    r"\s+(?:[一二三四五六七八九十\d]+[、.．]\s*)?(?:招标|采购)?(?:项目名称|项目编号|项目概况|项目基本情况|联系方式|联系地址|联系方法)[：:].*$"
)
_GLUED_PHONE_RE = re.compile(r"(?:1[3-9]\d{9}|0\d{2,3}-\d{7,8})")
_ORG_ENTITY_ANCHOR_RE = re.compile(
    r"(?:公司|集团|医院|局|委员会|中心|大学|学院|研究院|厂|学校|政府)(?:[（(][^（()）]{1,24}[）)])?[、，,]"
)
JUNK_ORG_CLAUSE_RE = re.compile(
    r"^\s*(?:[一二三四五六七八九十]+、|（[一二三四五六七八九十]+）)"
    r"|^(?:名\s*称|单\s*位|地\s*址|联\s*系|法定代表|项目编号|中标金额|成交金额|预计需求金额)\s*[：:]"
)
JUNK_ORG_PROSE_RE = re.compile(
    r"[。；！？]|本项目|本次招标|本次采购|预计需求金额|须满足|不接受联合体|进行公开招标"
    r"|具备.{0,6}(?:招标|采购)条件|请潜在投标人|潜在投标人|详见(?:招标|采购)文件"
)
ORG_VALID_ENTITY_END_RE = re.compile(
    r"(?:公司|集团|研究院|设计院|研究所|事务所|中心|医院|学院|大学|银行|局|厂|院|所|总院|分院|部|队|站|馆|社|处|学校|中学|小学|委员会|普通合伙|有限合伙|特殊普通合伙)"
    r"(?:[（(][^（()）]{1,24}[）)])?$"
)
UNIT_RATE_SUFFIX_RE = re.compile(
    r"^\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)(?![A-Za-z0-9\u4e00-\u9fff])",
    re.IGNORECASE,
)
UNIT_RATE_INLINE_RE = re.compile(
    r"(?:亿元|万元|元|[0-9])\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)(?![A-Za-z0-9\u4e00-\u9fff])",
    re.IGNORECASE,
)
BODY_TERMINATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("terminated", re.compile(r"(?:更正|变更)事项\s*[：:]\s*[^\n]{0,40}?(?:终止|废标|流标|作废)")),
    ("failed_bid", re.compile(r"(?<!如)(?<!若)有效投标人不足\s*(?:三|3|法定)[^。\n]{0,20}(?:流标|废标|终止)")),
    ("voided", re.compile(r"(?:做|作)废标处理")),
    ("terminated", re.compile(r"(?<![如若将拟可能])本项目(?:现|已)?(?:研究)?(?:决定)?(?:终止|流标|作废|做?废标处理)")),
)
MAX_ORG_NAME_BYTES = 1024
PLACEHOLDER_TEXT = re.compile(r"^[-—/\\无暂无空]+$")
DATE_ONLY = re.compile(r"^(?:\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{4}-\d{1,2}-\d{1,2})$")
CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
TITLE_LOT_RE = re.compile(r"第\s*([一二三四五六七八九十\d]+)\s*(?:标段|包件|分包|包)")

PROJECT_CODE_LABELS = [
    "原公告的采购项目编号",
    "原采购项目编号",
    "原项目编号",
    "采购项目编号",
    "项目编号",
    "招标编号",
    "采购编号",
]
BRACKETED_CODE = re.compile(
    r"[（(]\s*(?:采购项目编号|项目编号|招标编号|采购编号)\s*[：:]\s*([A-Za-z0-9][A-Za-z0-9_./-]*)\s*[）)]"
)
PUBLISHED_LABELS = [
    "公告时间",
    "发布时间",
    "发布日期",
    "公示时间",
    "公告日期",
    "公告发布时间",
    "信息时间",
]
BUYER_LABELS = [
    "采购人（甲方）",
    "采购人(甲方)",
    "采购人名称",
    "采购人",
    "采购单位",
    "招标人名称",
    "招标人",
    "招标单位",
    "发包人名称",
    "发包人",
    "建设单位名称",
    "建设单位",
    "甲方名称",
    "甲方",
    "预算单位",
    "公示单位",
]
AGENCY_LABELS = [
    "采购代理机构名称",
    "采购代理机构",
    "招标代理机构名称",
    "招标代理机构",
    "招标组织单位",
    "代理机构名称",
    "代理机构",
]


def valid_code(span: Span | None) -> bool:
    if span is None:
        return False
    cleaned = span.text.strip()
    if not cleaned or PLACEHOLDER_TEXT.fullmatch(cleaned):
        return False
    if "\n" in cleaned or "\r" in cleaned:
        return False
    return len(cleaned) <= 128 and len(cleaned.encode("utf-8")) <= 512


def is_bare_generic_org_suffix(name: str) -> bool:
    """Reject standalone generic institution/bureau suffixes with no distinguishing prefix."""
    cleaned = name.strip().lstrip("【").rstrip("】").strip()
    compact = re.sub(r"[\s：:]+", "", cleaned)
    return compact in BARE_GENERIC_ORG_SUFFIXES


UNIT_RATE_PREFIX_RE = re.compile(r"(?:单价|费率|下浮率|折扣率)\s*(?:[：:]|(?:人民币|￥|¥)?\s*[0-9])")
_PURE_ENG_SERVICE_TITLE_RE = re.compile(
    r"监理|造价咨询|全过程(?:工程)?咨询|工程咨询|工程勘察|勘察设计|方案设计|初步设计|施工图设计|施工图审查|图审"
    r"|工程检测|工程测绘|测绘服务|可行性研究|可研|招标代理|项目管理服务|跟踪审计|环境影响评价|环评|环境保护技术服务"
    r"|水土保持(?:监测|方案)|安全评价|评估咨询|项目评估|防洪评价|交通影响评价|规划编制|专项规划"
    r"|运行维护|运维服务|系统运维|信息化运维|继续教育|业务培训|培训服务|培训项目|宣传服务|宣传片|媒体宣传|广告宣传"
    r"|物业管理|物业服务|保安服务|安保服务|保洁服务|法律顾问|法律服务|财务审计|会计师事务所|体检服务|健康体检"
)
_WORKS_CONSTRUCTION_EXEMPT_RE = re.compile(
    r"施工总承包|工程总承包|EPC|EPCO|施工招标|施工标段|施工采购|建筑安装|施工及监理|施工、监理|设计施工|勘察设计施工|采购施工"
)
_EPC_TAIL_SERVICE_RE = re.compile(
    r"(?:EPC|EPCO|工程总承包|施工总承包)[^。]{0,20}(?:监理|全过程(?:工程)?咨询|造价咨询|招标代理|工程检测|跟踪审计)"
)
_JOINT_WORKS_SUP_RE = re.compile(r"施工[及、与]监理")
_WORKS_INFER_TITLE_RE = re.compile(
    r"施工总承包|工程总承包|EPC|EPCO|施工招标|施工标段|施工采购|建筑安装|土建工程|房建工程|市政工程|道路工程"
    r"|桥梁工程|水利工程|改扩建工程|新建工程|建设工程|改造工程|修缮工程|加固工程|装修工程|装饰装修|管网工程|高标准农田建设|工程施工"
    r"|(?:运动场|操场|体育馆|教学楼|办公楼|宿舍楼|厂房|仓库|基础设施)建设"
)
_SERVICES_INFER_TITLE_RE = re.compile(
    r"物业管理|物业服务|保安服务|安保服务|保洁服务|环卫保洁|运维服务|运行维护|维保服务|维护服务|软件开发|信息化运维"
    r"|技术服务|咨询服务|审计服务|法律服务|检测服务|检验服务|评估服务|培训服务|租赁服务|运输服务|物流服务|配送服务|代理服务|服务采购|服务项目"
    r"|运维项目|系统运维|信息系统|管理系统|质控平台|管理平台|服务平台|云服务平台|视频会议系统|升级改造|适配改造|对接开发|系统开发|系统建设|功能扩展|软件采购|数据中心"
)
_GOODS_INFER_TITLE_RE = re.compile(
    r"医疗设备|医疗器械|医用设备|设备采购|仪器采购|物资采购|货物采购|材料采购|家具采购|图书采购|教材采购|车辆采购|公务用车"
    r"|食材采购|粮油采购|耗材采购|药品采购|办公用品|办公设备|计算机采购|服务器采购|空调采购|电梯采购|彩超|磁共振|核磁|呼吸机|监护仪|分析仪|内窥镜"
    r"|PCR仪|荧光定量PCR|病房基础设备|耳鼻喉科设备|口腔设备|检验设备|监护设备|消毒供应|内镜系统|骨科设备|康复类?设备|正电子发射|PET-?CT"
    r"|测试仪|测定仪|衍射仪|显微镜|切片机|测序仪|质谱仪|色谱仪|光谱仪|试验机|实验设备|科研设备|教学设备|仪器设备|成像设备"
    r"|服务器|超融合|交换机|防火墙|空调机组|制冷机组|灭火器|冰箱|冷柜|电梯|钢丝绳|阀门|导轨|EDA工具|训练系统|测量系统|测试系统|地胶|健身器材|换笼柜|生物安全柜|器具|信号源|肥料"
)
_GOODS_EXCLUDE_RE = re.compile(r"施工|工程|维保|维修|保养|运维|运营|服务|监理|设计|咨询|检测|代理|租赁")
_GOODS_SUBJECT_CATS = frozenset({
    "medical_equipment", "industrial_equipment", "building_materials", "office_supplies", "food_catering", "vehicles_fuel",
})


def normalize_procurement_category(
    raw_cat: str | None,
    title: str,
    subject_categories: list[str] | tuple[str, ...] = (),
) -> str | None:
    """Normalize explicit procurement_category and infer unambiguous missing categories symmetrically."""
    cat = raw_cat.strip() if isinstance(raw_cat, str) else ""
    t = title or ""
    epc_tail_svc = bool(_EPC_TAIL_SERVICE_RE.search(t) and not _JOINT_WORKS_SUP_RE.search(t))
    is_pure_eng_svc = bool(_PURE_ENG_SERVICE_TITLE_RE.search(t) and (not _WORKS_CONSTRUCTION_EXEMPT_RE.search(t) or epc_tail_svc))
    if cat == "works" and is_pure_eng_svc:
        return "services"
    if cat in ("goods", "works", "services"):
        return cat
    if is_pure_eng_svc:
        return "services"
    if _WORKS_INFER_TITLE_RE.search(t):
        return "works"
    t_goods = t.replace("无服务器", "")
    t_exc = t.replace("服务器", "")
    goods_excluded = bool(_GOODS_EXCLUDE_RE.search(t_exc))
    if _GOODS_INFER_TITLE_RE.search(t_goods) and not goods_excluded:
        return "goods"
    if _SERVICES_INFER_TITLE_RE.search(t):
        return "services"
    if any(sc in _GOODS_SUBJECT_CATS for sc in subject_categories) and not goods_excluded:
        return "goods"
    return None


def is_implausible_service_budget(money_obj: dict | None, title: str, max_price_obj: dict | None = None) -> bool:
    """Reject >= 500M CNY parent project total investments attached to pure supervision/consulting/design budgets."""
    if not isinstance(money_obj, dict) or money_obj.get("currency") != "CNY":
        return False
    t = title or ""
    epc_tail_svc = bool(_EPC_TAIL_SERVICE_RE.search(t) and not _JOINT_WORKS_SUP_RE.search(t))
    if not (_PURE_ENG_SERVICE_TITLE_RE.search(t) and (not _WORKS_CONSTRUCTION_EXEMPT_RE.search(t) or epc_tail_svc)):
        return False
    try:
        from decimal import Decimal
        bval = Decimal(str(money_obj["value"]))
        if bval < Decimal("500000000"):
            return False
        if isinstance(max_price_obj, dict) and max_price_obj.get("currency") == "CNY":
            mp = Decimal(str(max_price_obj["value"]))
            if mp > 0 and bval <= mp * Decimal("5"):
                return False
        return True
    except Exception:
        return False


def is_unit_rate_price(text: str, end_pos: int | None = None, *, header: str = "") -> bool:
    """Return True if a money span or its header denotes a unit rate (e.g. 6元/KWh, 单价：192.00元)."""
    if header and ("单价" in header or "元/" in header):
        return True
    if UNIT_RATE_PREFIX_RE.search(text):
        return True
    if end_pos is not None and 0 <= end_pos <= len(text):
        if UNIT_RATE_SUFFIX_RE.match(text[end_pos:]):
            return True
    return bool(UNIT_RATE_INLINE_RE.search(text))


def has_strong_body_termination(doc: Document) -> tuple[str, Span] | None:
    """Detect unambiguous termination/void/failed-bid declarations in amendment-titled notices."""
    for b in doc.blocks:
        if b["kind"] == "table":
            continue
        text = b.get("text", "")
        if text.lstrip().startswith(("历史附件", "附件")):
            break
        unit = TextUnit(text, b["index"])
        for offset_base, line in _iter_lines_with_offsets(text):
            stripped = line.strip()
            if not stripped:
                continue
            for ending_kind, pat in BODY_TERMINATION_PATTERNS:
                if m := pat.search(line):
                    start = offset_base + m.start()
                    end = offset_base + m.end()
                    return ending_kind, unit.span(start, end)
    return None


def _iter_lines_with_offsets(text: str):
    offset = 0
    for raw in text.splitlines(keepends=True):
        yield offset, raw.rstrip("\r\n")
        offset += len(raw)


def is_junk_org_name(name: str) -> bool:
    """Return True if an extracted organization string is a placeholder, header label, or glued notice clause."""
    cleaned = name.strip()
    if not cleaned or INVALID_ORG.search(cleaned):
        return True
    if len(cleaned.encode("utf-8")) > MAX_ORG_NAME_BYTES:
        return True
    compact = re.sub(r"[\s：:]+", "", cleaned)
    if compact in JUNK_ORG_HEADERS or is_bare_generic_org_suffix(cleaned):
        return True
    if JUNK_ORG_CLAUSE_RE.search(cleaned) or JUNK_ORG_PROSE_RE.search(cleaned):
        return True
    if "\n" in cleaned or "\r" in cleaned:
        return True
    if len(cleaned) > 80 and not ORG_VALID_ENTITY_END_RE.search(cleaned):
        return True
    return False


def strip_glued_org_tail(text: str) -> str:
    cleaned = _ESEAL_PLACEHOLDER_RE.sub("", text)
    cleaned = _GLUED_ORG_CLAUSE_RE.sub("", cleaned).strip()
    if (cleaned.startswith("<") and cleaned.endswith(">")) or (cleaned.startswith("＜") and cleaned.endswith("＞")):
        cleaned = cleaned[1:-1].strip()
    if _GLUED_PHONE_RE.search(cleaned):
        if m := _ORG_ENTITY_ANCHOR_RE.search(cleaned):
            cleaned = cleaned[: m.end() - 1].rstrip()
    return cleaned


def clean_org_span(span: Span | None) -> Span | None:
    if span is None:
        return None
    raw = span.text
    lead_ws = len(raw) - len(raw.lstrip())
    work = raw.lstrip()
    for _ in range(4):
        changed = False
        if (m := _ESEAL_PLACEHOLDER_RE.match(work)):
            lead_ws += m.end()
            work = work[m.end() :]
            extra_ws = len(work) - len(work.lstrip())
            lead_ws += extra_ws
            work = work.lstrip()
            changed = True
        if (work.startswith("<") and work.rstrip().endswith(">")) or (
            work.startswith("＜") and work.rstrip().endswith("＞")
        ):
            lead_ws += 1
            work = work[1:].rstrip()[:-1]
            extra_ws = len(work) - len(work.lstrip())
            lead_ws += extra_ws
            work = work.lstrip()
            changed = True
        if not changed:
            break
    trimmed = strip_glued_org_tail(work)
    if not trimmed or is_junk_org_name(trimmed):
        return None
    if trimmed != raw and span.block_end is None and raw[lead_ws:].startswith(trimmed):
        return Span(
            text=trimmed,
            block=span.block,
            char_start=span.char_start + lead_ws,
            char_end=span.char_start + lead_ws + len(trimmed),
            row=span.row,
            col=span.col,
        )
    return span


def first_non_table_line(doc: Document) -> Span | None:
    """首个非空非表格块的首行 Span（用于无 H1-H3 标题的段落型公告）。"""
    for b in doc.blocks[:3]:
        if b["kind"] == "table":
            continue
        text = b.get("text", "")
        if not text.strip():
            continue
        line = text.split("\n", 1)[0]
        start = len(line) - len(line.lstrip())
        end = len(line.rstrip())
        if end > start:
            return TextUnit(text, b["index"]).span(start, end)
    return None


def extract_title_span(doc: Document, expected_kind: TitleKind) -> Span | None:
    """提取匹配指定阶段的主标题 Span，保证与招标/结果等所有解析器严格互斥。"""
    primary = primary_title(doc)
    if primary is not None:
        return primary.span if primary.kind == expected_kind else None
    # 非标题块文档：若前 5 块存在招标/采购公告标记，或首个块为招标标题，则让位给招标解析器
    if any(TENDER_MARK.match(b.get("text", "")) for b in doc.blocks[:5]):
        return None
    if any(
        FULL_TENDER_TITLE.match(b.get("text", "")) and not NOT_TENDER.search(b.get("text", ""))
        for b in doc.blocks[:5]
    ):
        return None
    head_span = first_non_table_line(doc)
    if head_span is None:
        return None
    if classify_title_text(head_span.text) == expected_kind:
        return head_span
    return None


def extract_lot_key_from_title(title_text: str) -> str | None:
    m = TITLE_LOT_RE.search(title_text)
    if not m:
        return None
    raw = m.group(1)
    if raw in CN_NUM:
        return str(CN_NUM[raw])
    if raw.isdigit():
        return str(int(raw))
    return raw


def extract_project_code(doc: Document) -> Span | None:
    code = doc.find_labeled(PROJECT_CODE_LABELS)
    if valid_code(code):
        return code
    for unit in doc.units():
        if match := BRACKETED_CODE.search(unit.text):
            span = unit.span(*match.span(1))
            if valid_code(span):
                return span
    return None


def section_org(doc: Document, start_pat: str, stop_pat: str) -> Span | None:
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
            if m := name_re.match(text):
                cand = clean_org_span(TextUnit(text, b["index"]).span(m.start(1), m.end(1)))
                if cand is not None:
                    return cand
            if stop_re.search(text):
                break
    cell_re = re.compile(rf"(?:{start_pat})\s+(?:单位)?名\s*称[：:]\s*([^\n]+)")
    for u in doc.units():
        if m := cell_re.search(u.text):
            cand = clean_org_span(u.span(m.start(1), m.end(1)))
            if cand is not None:
                return cand
    return None


def extract_buyer(doc: Document) -> Span | None:
    found = clean_org_span(doc.find_labeled(BUYER_LABELS))
    if found is not None:
        return found
    sec = section_org(doc, r"采购人信息|招标人信息", r"代理机构信息|项目联系方式|联系方法")
    if sec is not None:
        return sec
    return extract_narrative_buyer(doc)


_NARRATIVE_BUYER_RE = re.compile(
    r"(?:本(?:次|招标|采购)?项目(?:的)?)?(?:招标人|采购人|发包人)(?:名称)?为\s*[：:]?\s*([^\n，,。；;]{3,80}?)(?=[，,。；;\n]|$)"
)


def extract_narrative_buyer(doc: Document) -> Span | None:
    """从叙述性正文（如“招标人为XXX公司”）兜底提取采购/招标主体，经过严格机构清洗。"""
    for unit in doc.units():
        for m in _NARRATIVE_BUYER_RE.finditer(unit.text):
            raw_start, raw_end = m.start(1), m.end(1)
            while raw_start < raw_end and unit.text[raw_start] in " \t\u3000：:":
                raw_start += 1
            while raw_end > raw_start and unit.text[raw_end - 1] in " \t\u3000。；;，,":
                raw_end -= 1
            if raw_end <= raw_start:
                continue
            cand = clean_org_span(unit.span(raw_start, raw_end))
            if (
                cand is not None
                and not INVALID_ORG.search(cand.text.strip())
                and len(cand.text.strip().encode("utf-8")) <= MAX_ORG_NAME_BYTES
            ):
                return cand
    return None


_MULTI_LOT_MARKER_RE = re.compile(
    r"(?:"
    r"第\s*[一二三四五六七八九十百0-9A-Za-z]+\s*(?:标段|分包|标包|包件|标项|包)"
    r"|[一二三四五六七八九十0-9]+\s*(?:标段|分包|标包|包件|标项|包)"
    r"|(?:标段|分包|标包|包件|标项|包)\s*[一二三四五六七八九十0-9A-Za-z]+"
    r")"
)
_MULTI_LOT_LEAD_STRIP_RE = re.compile(r"^(?:(?:预算金额|最高限价|招标控制价|控制价|采购预算)\s*[：:]\s*)?(?:人民币|RMB|约)?\s*")
_NEXT_LABELED_FIELD_RE = re.compile(
    r"[\s\u3000，,；;。]\s*(?:阅读次数|浏览次数|[一-龥（）()A-Za-z]{2,12})\s*[：:]"
)
_EXPLICIT_MONEY_MATCH_RE = re.compile(
    r"(?:人民币|￥|¥|RMB)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*"
    r"(?:\(\s*(?:人民币)?\s*(亿元|万元|元)\s*\)|(亿元|万元|元))"
)
_PLAIN_NUMBER_MATCH_RE = re.compile(
    r"^(?:共|约|人民币|￥|¥|RMB|包\s*[0-9一二三四五六七八九十A-Za-z]+\s*[-—:：]\s*|第\s*[0-9一二三四五六七八九十]+\s*[包标段]\s*[-—:：]\s*)*"
    r"([0-9][0-9,]*(?:\.[0-9]+)?)(?=$|[\s(（，,。；;/]|亿元|万元|元|人民币|%)"
)
_EXPLICIT_UNIT_RE = re.compile(r"(?:亿元|万元|元)")
_AFTER_NUM_EXPLICIT_UNIT_RE = re.compile(r"^\s*(?:\(\s*(?:人民币)?\s*(?:亿元|万元|元)\s*\)|亿元|万元|元)")


def parse_multi_lot_money_cny_with_unit(text: str, default_unit: str | None = None) -> tuple[str, str] | None:
    """支持各分包省略单位时沿用表头/标签单位（如“最高限价（元）：包1-1454500.00，包2-500000.00”）的多包金额求和。"""
    if (res := parse_multi_lot_money(text)) is not None:
        return res
    if default_unit is None or default_unit not in ZH_UNITS or not isinstance(text, str):
        return None
    from decimal import Decimal, InvalidOperation

    stripped = _MULTI_LOT_LEAD_STRIP_RE.sub("", text.strip(), count=1).strip()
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
        seg_norm = seg.replace("，", ",").replace("（", "(").replace("）", ")")
        if is_unit_rate_price(seg):
            return None
        parsed = parse_money(seg_norm.lstrip("-—:： "), default_unit=None)
        if parsed is not None:
            val = Decimal(parsed[0])
        else:
            m_plain = re.match(r"^\s*[-—:：]?\s*(?:人民币|￥|¥|RMB)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?=$|[,;；。\s(])", seg_norm)
            if not m_plain:
                return None
            after = seg_norm[m_plain.end():].lstrip()
            if after.startswith(("%", "％", "/")):
                return None
            try:
                val = Decimal(m_plain.group(1).replace(",", "")) * ZH_UNITS[default_unit]
            except (InvalidOperation, KeyError):
                return None
        if val <= 0:
            return None
        total += val
    if total <= 0:
        return None
    s = format(total.normalize(), "f")
    return (s.rstrip("0").rstrip(".") if "." in s else s), "CNY"


def _narrow_money_span(
    unit: TextUnit,
    tail_start: int,
    tail_end: int,
    header_unit: str | None,
    *,
    allow_multi_lot: bool,
) -> tuple[Span | None, str | None]:
    raw_tail = unit.text[tail_start:tail_end]
    if not raw_tail:
        return None, None
    stripped_for_multi = _MULTI_LOT_LEAD_STRIP_RE.sub("", raw_tail.strip(), count=1).strip()
    lot_markers = list(_MULTI_LOT_MARKER_RE.finditer(stripped_for_multi))
    if len(lot_markers) >= 2 and lot_markers[0].start() == 0:
        if not allow_multi_lot or is_unit_rate_price(raw_tail):
            return None, None
        if parse_multi_lot_money_cny_with_unit(raw_tail, header_unit) is not None:
            return unit.span(tail_start, tail_end), header_unit
        return None, None

    norm_tail = raw_tail.replace("，", ",").replace("（", "(").replace("）", ")")
    # Priority 1: when header carries a unit (e.g. 预算金额（万元）：200（国库资金：150万元）),
    # capture the leading plain number BEFORE falling into any nested bracket breakdown!
    if header_unit is not None:
        m_num = _PLAIN_NUMBER_MATCH_RE.match(norm_tail)
        if m_num and not _AFTER_NUM_EXPLICIT_UNIT_RE.match(norm_tail[m_num.end(1):]):
            num_rel_start = m_num.start(1)
            num_rel_end = m_num.end(1)
            after = raw_tail[num_rel_end:num_rel_end + 8].lstrip()
            if after.startswith(("%", "％", "/")) or is_unit_rate_price(raw_tail, num_rel_end):
                return None, None
            sub = unit.span(tail_start + num_rel_start, tail_start + num_rel_end)
            if parse_money(sub.text, default_unit=header_unit) is not None:
                return sub, header_unit

    for m in _EXPLICIT_MONEY_MATCH_RE.finditer(norm_tail):
        s_rel, e_rel = m.start(), m.end()
        if is_unit_rate_price(raw_tail, e_rel):
            continue
        sub = unit.span(tail_start + s_rel, tail_start + e_rel)
        if parse_money(sub.text) is not None:
            return sub, None

    if header_unit is not None:
        m_num = _PLAIN_NUMBER_MATCH_RE.match(norm_tail)
        if m_num:
            num_rel_start = m_num.start(1)
            num_rel_end = m_num.end(1)
            after = raw_tail[num_rel_end:num_rel_end + 8].lstrip()
            if not after.startswith(("%", "％", "/")) and not is_unit_rate_price(raw_tail, num_rel_end):
                sub = unit.span(tail_start + num_rel_start, tail_start + num_rel_end)
                if parse_money(sub.text, default_unit=header_unit) is not None:
                    eff_unit = None if _EXPLICIT_UNIT_RE.search(sub.text) else header_unit
                    return sub, eff_unit

    full_span = unit.span(tail_start, tail_end)
    if not is_unit_rate_price(raw_tail) and parse_money(full_span.text) is not None:
        return full_span, None
    return None, None


def find_labeled_money(
    doc: Document,
    labels: list[str],
    *,
    allow_multi_lot: bool = False,
    allow_next_block: bool = False,
) -> tuple[Span | None, str | None]:
    """查找带可选括号单位（如“预算金额（元）：”）的金额字段；仅当取值无显式单位时返回 default_unit。"""
    alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
    inline = re.compile(
        rf"(?:^|[\s\u3000，,；;。）)】\].、0-9\u2460-\u2473(（【\[])"
        rf"(?:{alt})\s*(?:[（(]\s*(?:最高限额|暂估价|人民币\s*[/／]?\s*|单位\s*[：:]\s*)?(亿元|万元|元|人民币)?\s*(?:[/／]\s*人民币)?\s*[)）])?"
        rf"(?:\s*[：:]|\s*(?:为|共)\s*(?=(?:人民币|￥|¥|RMB)?\s*[0-9]))"
    )
    for unit in doc.units():
        for m in inline.finditer(unit.text):
            raw_unit = m.group(1)
            header_unit = raw_unit if raw_unit in ZH_UNITS else None
            start = m.end()
            end = len(unit.text)
            if (nxt := _NEXT_LABELED_FIELD_RE.search(unit.text[start:])):
                end = start + nxt.start()
            if 0 <= (nl := unit.text.find("\n", start)) < end:
                end = nl
            while start < end and unit.text[start] in " \t\u3000":
                start += 1
            while end > start and unit.text[end - 1] in " \t\u3000。；;，,":
                end -= 1
            if end > start:
                found, eff_unit = _narrow_money_span(
                    unit, start, end, header_unit, allow_multi_lot=allow_multi_lot,
                )
                if found is not None:
                    return found, eff_unit
            elif allow_next_block and unit.row is None and unit.block + 1 < len(doc.blocks):
                nxt_blk = doc.blocks[unit.block + 1]
                if nxt_blk.get("kind") != "table":
                    ntext = nxt_blk.get("text", "")
                    ns, ne = 0, len(ntext)
                    while ns < ne and ntext[ns] in " \t\u3000":
                        ns += 1
                    while ne > ns and ntext[ne - 1] in " \t\u3000。；;，,":
                        ne -= 1
                    if ne > ns:
                        nunit = TextUnit(ntext, nxt_blk["index"])
                        found, eff_unit = _narrow_money_span(
                            nunit, ns, ne, header_unit, allow_multi_lot=False,
                        )
                        if found is not None:
                            return found, eff_unit

    exact_table = re.compile(
        rf"^\s*(?:\d+\s*[.．、]?\s*)?(?:{alt})\s*(?:[（(]\s*(?:最高限额|暂估价|人民币\s*[/／]?\s*|单位\s*[：:]\s*)?(亿元|万元|元|人民币)?\s*[)）])?\s*[：:]?\s*$"
    )
    for b in doc.blocks:
        if b["kind"] != "table":
            continue
        grid = doc.table_grid(b["index"])
        for r, row in enumerate(grid):
            for c, cell in enumerate(row):
                if cell is None or cell.row != r or cell.col != c:
                    continue
                compact = re.sub(r"\s+", "", cell.text).rstrip("：:")
                tm = exact_table.fullmatch(compact)
                if not tm:
                    continue
                raw_unit = tm.group(1)
                header_unit = raw_unit if raw_unit in ZH_UNITS else (
                    "亿元" if "亿元" in compact else ("万元" if "万元" in compact else ("元" if "元" in compact else None))
                )
                c2 = c + 1
                while c2 < len(row) and row[c2] is not None and (row[c2].row, row[c2].col) == (cell.row, cell.col):
                    c2 += 1
                if c2 < len(row) and row[c2] is not None:
                    val = row[c2]
                    eff_unit = None if _EXPLICIT_UNIT_RE.search(val.text) else header_unit
                    if not is_unit_rate_price(val.text, header=cell.text) and parse_money(val.text, default_unit=eff_unit) is not None:
                        return val, eff_unit
    return None, None


def extract_agency(doc: Document) -> Span | None:
    found = clean_org_span(doc.find_labeled(AGENCY_LABELS))
    if found is not None:
        return found
    return section_org(doc, r"(?:采购|招标)?代理机构信息", r"项目联系方式|联系方法|采购人信息|招标人信息")


def signature_date(doc: Document) -> Span | None:
    """落款日期：附件之前最后一个只有日期的段落。"""
    last = None
    for b in doc.blocks:
        text = b.get("text", "")
        if text.startswith("附件"):
            break
        if b["kind"] == "paragraph" and DATE_ONLY.match(text.strip()):
            last = doc.block_span(b["index"])
    return last


def extract_published_at(
    doc: Document,
    ctx: ExtractionContext,
    *,
    extra_labels: list[str] | None = None,
) -> dict | None:
    labels = list(extra_labels or []) + PUBLISHED_LABELS
    publication = doc.find_labeled(labels)
    if publication is None:
        alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
        pat = re.compile(
            rf"(?:^|[\s\u3000，,；;。）)】\].、0-9(（【\[])(?:{alt})\s*[：:]\s*([^\n\]】]{{4,60}})"
        )
        for u in doc.units():
            if m := pat.search(u.text):
                s, e = m.start(1), m.end(1)
                sub = u.text[s:e]
                for cutter in ("阅读次数", "浏览次数", "来源", "【", "】"):
                    pos = sub.find(cutter)
                    if pos >= 0:
                        e = s + pos
                        sub = u.text[s:e]
                while s < e and u.text[s] in " \t\u3000":
                    s += 1
                while e > s and u.text[e - 1] in " \t\u3000。；;，,":
                    e -= 1
                if e > s:
                    cand = u.span(s, e)
                    if (inst := ctx.instant(cand)) is not None:
                        return inst
    published = ctx.instant(publication) if publication is not None else None
    if published is None and (sig := signature_date(doc)) is not None:
        published = ctx.instant(sig)
    return published


def is_blocked_medical_title(title: str, quote: str = "") -> bool:
    """Block employee checkups, pure pharma/vet, non-medical industrial/physics equipment, or hospital civil works/support."""
    if not title:
        return False
    if _UNCONDITIONAL_NON_MEDICAL_TITLE_RE.search(title):
        return True
    if NON_MEDICAL_EQUIPMENT_TITLE_RE.search(title) and not _CLINICAL_MEDICAL_CUE_RE.search(title):
        return True
    if MEDICAL_DEVICE_TITLE_RE.search(title) or (quote and MEDICAL_DEVICE_TITLE_RE.search(quote)):
        return False
    return bool(
        EMPLOYEE_CHECKUP_TITLE_RE.search(title)
        or MEDICAL_PHARMA_VET_TITLE_RE.search(title)
        or HOSPITAL_NON_DEVICE_TITLE_RE.search(title)
    )


def is_blocked_security_or_it_title(title: str, quote: str = "") -> bool:
    """Block pure guard/escort/uniform/fire-inspection/property notices unless IT/weak-current cues appear."""
    if not title or not PURE_GUARD_ESCORT_TITLE_RE.search(title):
        return False
    return not (IT_WEAK_CURRENT_CUE_RE.search(title) or (quote and IT_WEAK_CURRENT_CUE_RE.search(quote)))


def classify_title_subject_categories(title: str) -> list[str]:
    """Deterministically classify unambiguous procurement titles into up to 3 canonical subject codes."""
    text = (title or "").strip()
    if not text:
        return []
    codes: list[str] = []
    for code, pat in _TITLE_SUBJECT_CATEGORY_RULES:
        if not pat.search(text):
            continue
        if code == "medical_equipment" and is_blocked_medical_title(text):
            continue
        if code in ("security_weak_current", "it_software") and is_blocked_security_or_it_title(text):
            continue
        codes.append(code)
        if len(codes) >= 3:
            break
    return codes


def attach_title_subject_categories(
    ctx: ExtractionContext,
    fact: dict,
    title_span: Span | None,
    *,
    confidence: float = 0.85,
) -> None:
    """Attach T+0 rule-based subject_categories anchored to the verified notice title span."""
    if fact.get("subject_categories") or title_span is None:
        return
    codes = classify_title_subject_categories(title_span.text)
    if not codes:
        return
    conf = round(confidence, 3)
    items: list[dict] = []
    for code in codes:
        items.append({
            "category": {
                "scheme": SUBJECT_CATEGORY_SCHEME,
                "scheme_version": SUBJECT_CATEGORY_SCHEME_VERSION,
                "code": code,
                "confidence": conf,
            },
            "prov": ctx.prov(title_span, confidence=conf, method="rule"),
            "scope": "notice_subject",
            "source_field": "/title/value",
        })
    fact["subject_categories"] = items


def attach_common_metadata(
    doc: Document,
    ctx: ExtractionContext,
    fact: dict,
    *,
    extra_published_labels: list[str] | None = None,
    title_span: Span | None = None,
) -> None:
    attach_title_subject_categories(ctx, fact, title_span)
    if (code := extract_project_code(doc)) is not None:
        fact["project_code"] = ctx.text(code)
    buyer_span = extract_buyer(doc)
    if buyer_span is not None:
        fact["buyer"] = ctx.org(buyer_span)
    if (agency_span := extract_agency(doc)) is not None:
        fact["agency"] = ctx.org(agency_span)
    loc_span = find_region_span(doc, buyer_span=buyer_span)
    if loc_span is None and title_span is not None:
        loc_span = find_title_region_span(doc, title_span)
    if loc_span is None and buyer_span is not None:
        loc_span = find_buyer_region_span(doc, buyer_span)
    if loc_span is not None:
        if (loc := ctx.region(loc_span)) is not None:
            fact["location"] = loc
    if (published := extract_published_at(doc, ctx, extra_labels=extra_published_labels)) is not None:
        fact["published_at"] = published
