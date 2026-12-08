"""Pure projection from a validated INF-PROC tendering.notice fact into structured columns.

Strictly preserves MiaoQia's semantic invariants:
- Missing fields stay None (never fabricated).
- CNY numeric columns only populate when currency == 'CNY' (never converted or inferred from rates).
- Only award-stage or explicitly winning bid_results populate winner_names/winner_usccs.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re

from miaoqia.sdk.zh import parse_multi_lot_money_cny

_CHINA_TZ = timezone(timedelta(hours=8))

MAX_PROJECT_CODE_CHARS = 128
MAX_PROJECT_CODE_BYTES = 512
MAX_BUYER_NAME_BYTES = 1024
MAX_SEARCH_LIST_ITEMS = 32
MAX_SEARCH_LIST_BYTES = 2048
MAX_NOTICE_RICH_LIST_BYTES = 8192
MAX_SEARCH_TEXT_ITEM_BYTES = 1024
MAX_SEARCH_SCOPE_ITEM_BYTES = 2048
MAX_CNY_AMOUNT = Decimal("50000000000")
_SERVICE_BUDGET_OUTLIER_CNY = Decimal("500000000")
_SMALL_FACILITY_OUTLIER_CNY = Decimal("2000000000")
_MIN_VALID_PUBLISHED_AT = datetime(2010, 1, 1, tzinfo=timezone.utc)
_WANYUAN_TYPO_RE = re.compile(r"\d{7,}(?:\.\d+)?\s*万元")
_UNIT_RATE_PREFIX_RE = re.compile(r"(?:(?:单价|费率|下浮率|折扣率)\s*[：:]|单价\s*[0-9])")
_UNIT_RATE_INLINE_RE = re.compile(
    r"(?:亿元|万元|元|[0-9])\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)(?:$|[^A-Za-z0-9\u4e00-\u9fff])",
    re.IGNORECASE,
)
_TOTAL_INVEST_RAW_RE = re.compile(r"总投资|概算总投资")
_PURE_GUARD_ESCORT_TITLE_RE = re.compile(
    r"(?:保安(?:人员|力量)?|门卫|门岗|巡逻|护卫|特勤|秩序维护)(?:服务|外包|驻点|看护|执勤|项目|采购)?"
    r"|保安看护|专案保安|保安执勤|校园保安|医院保安|安保外包|安保项目|安保人员|安保力量|校园安保|安全保卫|人防服务|治安巡防|值守服务|安检服务|安检人员"
    r"|物业[（(]?(?:安保|保安|保洁)[）)]?服务|安保服务|武装押运|押运寄库|守押|押运|警服|制服|被装|劳务外包|劳保用品"
    r"|后勤(?:保障|管理)?服务?|后勤外包|校园消防|消防外包|消控室(?:值守|运维|服务)?"
    r"|消防设施(?:年度)?(?:检测|维保)|消防维保|消防器材|灭火器|微型消防站|防雷检测|物业服务|物业管理|保洁服务|保洁外包"
)
_IT_WEAK_CURRENT_CUE_RE = re.compile(
    r"视频监控|安防监控|监控系统|摄像|门禁系统|门禁|道闸|安检仪|安检设备|安保设施|安防设施|弱电工程|弱电系统|弱电|信息系统|软件系统|软件采购|软件开发"
    r"|智能化系统|智能化工程|信息化|服务器|交换机|网络设备|网络安全|等保|信创|大数据|云平台|安防设备|指挥中心|机房"
)
_UNCONDITIONAL_NON_MEDICAL_TITLE_RE = re.compile(r"机房屏蔽|屏蔽工程|射线防护(?:工程|改造|施工)?")
_NON_MEDICAL_EQUIPMENT_TITLE_RE = re.compile(
    r"(?:工业|显微|纳米)\s*CT|无损检测|(?:工业|超导)\s*X\s*射线|X\s*射线(?:探伤|衍射|光电子|能谱|荧光|晶体)"
    r"|同步辐射|激光平台|激光加工|激光切割|激光焊接|激光清洗"
    r"|(?:金属|水质|烟气|尾气|气体).{0,4}分析仪|动物防疫|动物疫病|兽用|兽医|畜牧(?:防疫|局|站|场|中心)?|动物医院|宠物医院|动物诊疗"
    r"|超声波?(?:水表|液位计|物位计|测厚|测距|热量表|燃气表|风速|雷达|清洗|流量|探伤|焊接|破碎|萃取)"
    r"|机房屏蔽|屏蔽工程|射线防护(?:工程|改造|施工)?"
)
_CLINICAL_MEDICAL_CUE_RE = re.compile(r"医疗|医用|临床|病理|放疗|放射科|影像科|体检")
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
_RESULT_AMEND_TITLE_RE = re.compile(r"(?:中标|成交|采购)结果(?:变更|更正)公告|中标变更公告")
_LOT1_OR_UNIT_RAW_RE = re.compile(r"^\s*(?:标包|包|标段|分包|第)\s*[1一]|单价")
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
_SMALL_FACILITY_TITLE_RE = re.compile(r"学校|中学|小学|幼儿园|运动场|操场|村|社区|厕所|公厕|路灯|食堂|宿舍")
_MAJOR_INFRA_EXEMPT_RE = re.compile(
    r"城中村|片区|高速|铁路|地铁|轨道交通|机场|港口|跨海|特大桥|核电|电站|水库|产业园|城市更新|EPC总承包|工程总承包"
)
_TINY_UNIT_RATE_TITLE_RE = re.compile(r"推土机|挖掘机|装载机|机械|地块平整|土地平整|高标准农田|土方|工程|施工|租[赁用]|清运|养护|维修")
_OEM_AUTH_REQ_POS_RE = re.compile(
    r"(?:原厂|制造商|生产厂家|生产厂商|生产企业|品牌|产品|代理商|经销|总代理|厂商)\s*(?:项目)?(?:专项)?(?:授权|售后服务承诺)|授权书|授权函|售后服务承诺函"
)
_OEM_AUTH_REQ_NEG_RE = re.compile(r"无需提供|不要求提供|不得要求提供|不须提供|无需原厂授权")
_JUNK_PROJECT_CODES = frozenset({
    "/", "-", "—", "--", "无", "暂无", "空", "不详",
    "见附件", "详见附件", "无编号", "暂无编号", "未编号",
    "null", "none", "n/a", "na",
})
_PROJECT_CODE_CORE_RE = re.compile(r"[^A-Za-z0-9\u4e00-\u9fff]")
_NEGATED_SME_MARKERS = (
    "非专门面向",
    "不属于专门面向",
    "不专门面向",
    "不是专门面向",
    "未专门面向",
    "非面向中小企业",
    "不面向中小企业",
    "是否专门面向中小企业：否",
    "是否专门面向中小企业:否",
    "专门面向中小企业：否",
    "专门面向中小企业:否",
    "是否专门面向中小企业采购：否",
    "是否专门面向中小企业采购:否",
    "专门面向中小企业采购：否",
    "专门面向中小企业采购:否",
    "是否专门面向中小企业采购项目：否",
    "是否专门面向中小企业采购项目:否",
)


_NON_RESERVED_SME_MARKERS = (
    "预留采购份额或价格折扣",
    "或价格折扣",
    "价格评审优惠",
    "评审价格扣除",
    "享受价格扣除",
)
_SME_HAS_CHECKED_RE = re.compile(r"[■☑✓√þ]|(?:^|[\s：:，,])R(?=(?:专门)?(?:中小|小微|中型|小型|微型|监狱|福利))")
_SME_HAS_UNCHECKED_RE = re.compile(r"[□¨£￡]")
_SME_UNCHECKED_CLAUSE_RE = re.compile(r"[□¨£￡]\s*[^■☑✓√þ□¨£￡。；;，,\n]+")
_SME_STANDALONE_R_RE = re.compile(r"(^|[\s：:，,])R(?=(?:专门)?(?:中小|小微|中型|小型|微型|监狱|福利))")
_SME_GLYPH_TRANS = str.maketrans({ch: " " for ch in "￡£■□☑√✓●◆▪·þ¨▇"})
_SME_TITLE_SUFFIX_RE = re.compile(r"(?:项目|公告|公示)[。；，,！!]*$")
_SME_POLICY_CUE_RE = re.compile(r"专门面向|预留|价格扣除|价格评审|评审优惠|监狱企业|残疾人福利|政策|扶持|中小企业声明函")
_SME_RESERVED_POS_RE = re.compile(r"专门面向|预留|仅限.{0,6}(?:中小|小微|小型|微型)|仅面向.{0,6}(?:中小|小微|小型|微型)")
_JUNK_BRAND_VALUES = frozenset({
    "详见清单", "详见附件", "见附件", "见清单",
    "国产品牌", "国产", "国产化", "国产设备", "进口品牌", "进口",
    "同等档次", "同档次", "参考品牌", "指定品牌", "精密",
    "品牌不限", "无品牌", "一线品牌", "知名品牌", "国标", "优质", "定制", "自产",
    "无要求", "待定", "FibroScan", "Center",
    "无", "暂无", "不限", "-", "/", "—",
    "按附件要求", "详见招标文件", "详见采购文件",
    "图书", "教材", "报刊", "期刊", "文献", "电子书",
    "蔬菜", "水果", "粮食", "大米", "面粉", "食用油", "猪肉", "牛肉", "羊肉", "鸡肉", "鸡蛋", "牛奶", "鲜奶",
    "苗木", "种子", "树苗", "化肥", "农药", "饲料", "宝萝1号",
    "办公用品", "劳保用品", "耗材", "配件", "辅材", "设备", "仪器", "家具", "服装", "工作服", "校服", "制服",
    "其他", "其它", "通用", "标准", "常规", "常规品牌", "详见参数", "详见技术参数", "详见规格",
    "山西黑", "中国黑", "芝麻黑", "芝麻灰", "芝麻白", "黄锈石", "黄金麻",
    "五莲红", "五莲花", "福鼎黑", "蒙古黑", "鲁灰", "青石", "花岗岩", "大理石",
    # Major Chinese provinces/municipalities/cities occasionally misextracted as brand strings.
    "北京", "北京市", "上海", "上海市", "天津", "天津市", "重庆", "重庆市",
    "深圳", "深圳市", "广州", "广州市", "成都", "成都市", "杭州", "杭州市",
    "南京", "南京市", "苏州", "苏州市", "合肥", "合肥市", "长沙", "长沙市",
    "武汉", "武汉市", "西安", "西安市", "青岛", "青岛市", "宁波", "宁波市",
    "郑州", "郑州市", "济南", "济南市", "福州", "福州市", "厦门", "厦门市",
    "沈阳", "沈阳市", "大连", "大连市", "哈尔滨", "哈尔滨市", "长春", "长春市",
    "昆明", "昆明市", "贵阳", "贵阳市", "南宁", "南宁市", "海口", "海口市",
    "兰州", "兰州市", "银川", "银川市", "西宁", "西宁市", "乌鲁木齐", "乌鲁木齐市",
    "拉萨", "拉萨市", "呼和浩特", "呼和浩特市", "太原", "太原市", "石家庄", "石家庄市",
    "南昌", "南昌市", "珠海", "东莞", "佛山", "无锡", "常州", "温州", "泉州",
    "广东", "广东省", "江苏", "江苏省", "浙江", "浙江省", "安徽", "安徽省",
    "湖南", "湖南省", "湖北", "湖北省", "四川", "四川省", "河南", "河南省",
    "河北", "河北省", "山东", "山东省", "福建", "福建省", "江西", "江西省",
    "陕西", "陕西省", "山西", "山西省", "辽宁", "辽宁省", "吉林", "吉林省",
    "黑龙江", "黑龙江省", "云南", "云南省", "贵州", "贵州省", "广西", "海南",
    "甘肃", "青海", "内蒙古", "宁夏", "新疆", "西藏",
})
_JUNK_BRAND_NOISE = ("按附件", "提供授权", "注明品牌", "品牌要求", "详见招标", "详见采购")
_COMPANY_BRAND_SUFFIX_RE = re.compile(
    r"(?:有限责任公司|股份有限公司|有限公司|集团公司|总厂|制衣厂|服装厂|器材厂|制造厂|科技公司|贸易公司|商贸公司|工程公司)$"
)

def _compile_brand_patterns(
    specs: tuple[tuple[str, tuple[str, ...]], ...],
) -> tuple[tuple[str, re.Pattern[str]], ...]:
    return tuple(
        (
            canonical,
            re.compile(
                "|".join(
                    (rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])" if alias.isascii() else re.escape(alias))
                    for alias in sorted(aliases, key=len, reverse=True)
                ),
                re.IGNORECASE,
            ),
        )
        for canonical, aliases in specs
    )


_CANONICAL_BRAND_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("华为", ("华为", "华为云", "华为海思", "Huawei", "华为 HUAWEI", "华为/HUAWEI", "HUAWEI 华为", "Huawei/华为")),
    ("迈瑞", ("迈瑞", "迈瑞医疗", "Mindray")),
    ("联影", ("联影", "联影医疗", "上海联影", "UIH")),
    ("西门子", ("西门子", "西门子医疗", "Siemens")),
    ("飞利浦", ("飞利浦", "飞利浦医疗", "Philips")),
    ("GE", ("GE", "GE医疗", "通用电气")),
    ("奥林巴斯", ("奥林巴斯", "Olympus")),
    ("富士", ("富士", "富士胶片", "Fujifilm")),
    ("富士施乐", ("富士施乐", "Fuji Xerox", "富士胶片商业创新")),
    ("爱普生", ("爱普生", "Epson")),
    ("理光", ("理光", "Ricoh")),
    ("柯尼卡美能达", ("柯尼卡美能达", "Konica Minolta")),
    ("东软医疗", ("东软医疗", "东软医疗系统", "Neusoft Medical")),
    ("海康威视", ("海康威视", "海康", "Hikvision")),
    ("大华", ("大华", "大华股份", "Dahua")),
    ("新华三", ("新华三", "H3C", "紫光华智")),
    ("锐捷", ("锐捷", "锐捷网络", "Ruijie")),
    ("浪潮", ("浪潮", "Inspur")),
    ("曙光", ("曙光", "中科曙光", "Sugon")),
    ("超聚变", ("超聚变", "xFusion")),
    ("深信服", ("深信服", "Sangfor")),
    ("奇安信", ("奇安信",)),
    ("启明星辰", ("启明星辰",)),
    ("绿盟", ("绿盟", "绿盟科技")),
    ("天融信", ("天融信",)),
    ("山石网科", ("山石网科",)),
    ("迪普", ("迪普", "迪普科技")),
    ("安恒", ("安恒", "安恒信息")),
    ("联想", ("联想", "Lenovo", "联想智慧", "联想智慧科技", "联想开天", "联想至像")),
    ("奔图", ("奔图", "Pantum")),
    ("立思辰", ("立思辰", "LANXUM")),
    ("得实", ("得实", "DASCOM")),
    ("光电通", ("光电通", "TOEC")),
    ("戴尔", ("戴尔", "Dell")),
    ("惠普", ("惠普", "HP", "HPE")),
    ("思科", ("思科", "Cisco")),
    ("宇视", ("宇视", "宇视科技", "Uniview")),
    ("佳能", ("佳能", "Canon")),
    ("岛津", ("岛津", "Shimadzu")),
    ("罗氏", ("罗氏", "Roche")),
    ("雅培", ("雅培", "Abbott")),
    ("贝克曼", ("贝克曼", "贝克曼库尔特", "Beckman")),
    ("希森美康", ("希森美康", "Sysmex")),
    ("鱼跃", ("鱼跃", "Yuwell")),
    ("开立", ("开立", "开立医疗", "Sonoscape", "深圳开立", "开立生物")),
    ("理邦", ("理邦", "Edan")),
    ("威高", ("威高", "Weigao")),
    ("万东", ("万东", "万东医疗", "Wandong")),
    ("新华医疗", ("新华医疗", "Shinva")),
    ("美敦力", ("美敦力", "Medtronic")),
    ("史赛克", ("史赛克", "Stryker")),
    ("卡尔史托斯", ("卡尔史托斯", "Karl Storz", "KARLSTORZ", "Storz")),
    ("徕卡", ("徕卡", "Leica")),
    ("蔡司", ("蔡司", "Zeiss")),
    ("施耐德", ("施耐德", "Schneider")),
    ("伊顿", ("伊顿", "Eaton")),
    ("维谛", ("维谛", "Vertiv")),
    ("麒麟", ("银河麒麟", "麒麟软件", "麒麟系统", "麒麟操作系统", "KylinOS")),
    ("统信", ("统信", "统信软件", "UOS")),
    ("达梦", ("达梦", "达梦数据库")),
    ("人大金仓", ("人大金仓",)),
    ("格力", ("格力", "GREE格力", "格力电器", "Gree")),
    ("美的", ("美的",)),
    ("海尔", ("海尔",)),
)

_STRONG_TEXT_BRAND_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("华为", ("华为", "华为云", "华为海思", "Huawei")),
    ("迈瑞", ("迈瑞", "迈瑞医疗", "Mindray")),
    ("联影", ("联影", "联影医疗", "上海联影")),
    ("西门子", ("西门子", "西门子医疗", "Siemens")),
    ("飞利浦", ("飞利浦", "飞利浦医疗", "Philips")),
    ("GE", ("GE医疗",)),
    ("奥林巴斯", ("奥林巴斯", "Olympus")),
    ("富士", ("富士胶片", "Fujifilm")),
    ("富士施乐", ("富士施乐", "Fuji Xerox", "富士胶片商业创新")),
    ("爱普生", ("爱普生", "Epson")),
    ("理光", ("理光", "Ricoh")),
    ("柯尼卡美能达", ("柯尼卡美能达", "Konica Minolta")),
    ("东软医疗", ("东软医疗", "东软医疗系统", "Neusoft Medical")),
    ("海康威视", ("海康威视", "Hikvision")),
    ("大华", ("大华股份", "Dahua")),
    ("新华三", ("新华三", "H3C", "紫光华智")),
    ("锐捷", ("锐捷网络", "Ruijie")),
    ("曙光", ("中科曙光", "Sugon")),
    ("超聚变", ("超聚变", "xFusion")),
    ("深信服", ("深信服", "Sangfor")),
    ("奇安信", ("奇安信",)),
    ("启明星辰", ("启明星辰",)),
    ("绿盟", ("绿盟科技",)),
    ("天融信", ("天融信",)),
    ("山石网科", ("山石网科",)),
    ("迪普", ("迪普科技",)),
    ("安恒", ("安恒信息",)),
    ("希森美康", ("希森美康", "Sysmex")),
    ("贝克曼", ("贝克曼库尔特",)),
    ("开立", ("开立医疗", "Sonoscape")),
    ("万东", ("万东医疗", "Wandong")),
    ("新华医疗", ("新华医疗", "Shinva")),
    ("美敦力", ("美敦力", "Medtronic")),
    ("史赛克", ("史赛克", "Stryker")),
    ("卡尔史托斯", ("卡尔史托斯", "Karl Storz", "KARLSTORZ")),
    ("施耐德", ("施耐德", "Schneider")),
    ("维谛", ("维谛", "Vertiv")),
    ("麒麟", ("银河麒麟", "麒麟软件", "麒麟系统", "麒麟操作系统", "KylinOS")),
    ("统信", ("统信软件", "UOS")),
    ("达梦", ("达梦数据库",)),
    ("人大金仓", ("人大金仓",)),
    ("格力", ("GREE格力", "格力电器")),
)

_BRAND_ALIAS_PATTERNS = _compile_brand_patterns(_CANONICAL_BRAND_SPECS)
_STRONG_TEXT_BRAND_PATTERNS = _compile_brand_patterns(_STRONG_TEXT_BRAND_SPECS)
_BRAND_EXACT_ALIAS_MAP: dict[str, str] = {
    alias.lower(): canonical
    for canonical, aliases in _CANONICAL_BRAND_SPECS
    for alias in aliases
}
_MEDICAL_NEUSOFT_RE = re.compile(r"东软|(?<![A-Za-z0-9])Neusoft(?![A-Za-z0-9])", re.IGNORECASE)
_FUJI_XEROX_EXCLUDE_RE = re.compile(r"富士(?:施乐|胶片商业创新)")
_HAIKANG_PLACE_EXCLUDE_RE = re.compile(r"海康(?:路|街|道|巷|桥|村|镇|乡|区|县|市|园|苑|广场|大厦|小区)")


def _normalize_brand(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 3 and cleaned.endswith("牌") and not cleaned.endswith("品牌") and cleaned != "壳牌":
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        return ""
    canonical = _BRAND_EXACT_ALIAS_MAP.get(" ".join(cleaned.split()).lower())
    return canonical if canonical is not None else cleaned


def _matching_brands(
    text: str,
    patterns: tuple[tuple[str, re.Pattern[str]], ...] = _BRAND_ALIAS_PATTERNS,
    *,
    is_medical: bool = False,
) -> list[str]:
    if not text:
        return []
    matched: list[str] = []
    fuji_masked_text: str | None = None
    haikang_masked_text: str | None = None
    for canonical, pattern in patterns:
        hay = text
        if canonical == "富士" and _FUJI_XEROX_EXCLUDE_RE.search(text):
            if fuji_masked_text is None:
                fuji_masked_text = _FUJI_XEROX_EXCLUDE_RE.sub(" ", text)
            hay = fuji_masked_text
        elif canonical == "海康威视" and _HAIKANG_PLACE_EXCLUDE_RE.search(text):
            if haikang_masked_text is None:
                haikang_masked_text = _HAIKANG_PLACE_EXCLUDE_RE.sub(" ", text)
            hay = haikang_masked_text
        if pattern.search(hay):
            matched.append(canonical)
    if is_medical and _MEDICAL_NEUSOFT_RE.search(text):
        matched.append("东软医疗")
    return matched


def _clean_sme_policy(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if _SME_HAS_CHECKED_RE.search(cleaned) and _SME_HAS_UNCHECKED_RE.search(cleaned):
        cleaned = _SME_UNCHECKED_CLAUSE_RE.sub(" ", cleaned)
    cleaned = cleaned.translate(_SME_GLYPH_TRANS)
    cleaned = _SME_STANDALONE_R_RE.sub(r"\1 ", cleaned).lstrip("R ")
    cleaned = " ".join(cleaned.split()).replace(" ：", "：").replace("： ", "：").replace(" 。", "。")
    return cleaned.strip() or None


def _is_negated_sme_policy(value: str | None) -> bool:
    if not value:
        return False
    compact = "".join(value.split())
    if _SME_TITLE_SUFFIX_RE.search(compact) and not _SME_POLICY_CUE_RE.search(compact):
        return True
    if any(marker in compact for marker in _NEGATED_SME_MARKERS):
        return True
    if "专门面向" not in compact and any(marker in compact for marker in _NON_RESERVED_SME_MARKERS):
        return True
    return False


def _classify_sme_reserved(raw: str | None) -> bool | None:
    """Deterministically classify whether an SME policy clause reserves procurement strictly for SMEs."""
    cleaned = _clean_sme_policy(raw)
    if not cleaned:
        return None
    compact = "".join(cleaned.split())
    if _SME_TITLE_SUFFIX_RE.search(compact) and not _SME_POLICY_CUE_RE.search(compact):
        return None
    if _is_negated_sme_policy(cleaned):
        return False
    if _SME_RESERVED_POS_RE.search(compact):
        return True
    return None


def _is_junk_brand(value: str | None) -> bool:
    if not isinstance(value, str):
        return True
    cleaned = value.strip()
    if not cleaned or cleaned in _JUNK_BRAND_VALUES or len(cleaned) > 40:
        return True
    if any(ch in cleaned for ch in ("。", "；")):
        return True
    if "需与" in cleaned and "相同" in cleaned:
        return True
    if any(noise in cleaned for noise in _JUNK_BRAND_NOISE):
        return True
    if _COMPANY_BRAND_SUFFIX_RE.search(cleaned):
        return True
    return False


def _is_pure_guard_notice(title: str) -> bool:
    t = title or ""
    return bool(_PURE_GUARD_ESCORT_TITLE_RE.search(t) and not _IT_WEAK_CURRENT_CUE_RE.search(t))


def _is_non_medical_equipment_notice(title: str) -> bool:
    t = title or ""
    if _UNCONDITIONAL_NON_MEDICAL_TITLE_RE.search(t):
        return True
    return bool(_NON_MEDICAL_EQUIPMENT_TITLE_RE.search(t) and not _CLINICAL_MEDICAL_CUE_RE.search(t))


def _filter_blocked_categories(categories: list[str], title: str) -> list[str]:
    out = categories
    if _is_pure_guard_notice(title):
        out = [c for c in out if c not in ("security_weak_current", "it_software")]
    if _is_non_medical_equipment_notice(title):
        out = [c for c in out if c != "medical_equipment"]
    return out


def _is_suppressed_noise_max_price(mp: float | Decimal | None, budget: float | Decimal | None) -> bool:
    """Reject tiny unit-price/doc-fee numbers mistakenly placed in max_price while keeping valid control prices."""
    if mp is None:
        return False
    mp_dec = Decimal(str(mp))
    if mp_dec < Decimal("1000"):
        return True
    if budget is not None and mp_dec < Decimal("10000") and Decimal(str(budget)) >= Decimal("1000000"):
        return True
    return False


def _split_brands_safe(raw: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in raw:
        if ch in ("(", "（"):
            depth += 1
            cur.append(ch)
        elif ch in (")", "）"):
            if depth > 0:
                depth -= 1
            cur.append(ch)
        elif ch in ("、", "，", ",", "；", ";") or (ch in ("/", "／") and depth == 0):
            parts.append("".join(cur))
            cur.clear()
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return parts


def _text_value(obj: object) -> str | None:
    if isinstance(obj, dict):
        v = obj.get("value")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def is_junk_project_code(code: str | None) -> bool:
    """Reject meaningless placeholders or <4-char project codes that cause false collapses."""
    if not isinstance(code, str):
        return True
    cleaned = code.strip()
    if not cleaned or cleaned.lower() in _JUNK_PROJECT_CODES:
        return True
    core = _PROJECT_CODE_CORE_RE.sub("", cleaned)
    if len(core) < 4 or len(set(core)) == 1:
        return True
    return False


TERMINAL_PROJECT_STAGES = frozenset({
    "awarded",
    "contracted",
    "accepted",
    "acceptance_failed",
    "partially_accepted",
    "terminated",
    "failed",
})
TERMINAL_DEADLINE_NOTICE_TYPES = frozenset({
    "award",
    "candidate",
    "contract",
    "acceptance",
    "termination",
    "failure",
})


def derive_project_effective_deadlines(stage: str | None, members: list[dict] | tuple[dict, ...]) -> dict[str, str]:
    """Compute canonical project-level effective deadlines (RFC3339 UTC) for active non-terminal projects."""
    if not stage or stage in TERMINAL_PROJECT_STAGES or not members:
        return {}
    candidates: list[tuple[datetime, str, datetime | None, datetime | None]] = []
    min_dt = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for m in members:
        if not isinstance(m, dict) or m.get("notice_type") in TERMINAL_DEADLINE_NOTICE_TYPES:
            continue
        obs_dt = _instant_dt(m.get("observed_at"))
        pub_dt = sanitize_published_at(_instant_dt(m.get("published_at")), obs_dt)
        sort_dt = pub_dt or obs_dt or min_dt
        bid_sub: datetime | None = None
        doc_end: datetime | None = None
        for lot in m.get("lots") or []:
            if not isinstance(lot, dict):
                continue
            for ddl in lot.get("deadlines") or []:
                if not isinstance(ddl, dict):
                    continue
                dtype = ddl.get("type")
                at = _instant_dt(ddl.get("at"))
                if at is None or _is_inverted_deadline(at, pub_dt):
                    continue
                if dtype == "bid_submission" and (bid_sub is None or at < bid_sub):
                    bid_sub = at
                elif dtype == "doc_obtain_end" and (doc_end is None or at < doc_end):
                    doc_end = at
        if bid_sub is not None or doc_end is not None:
            candidates.append((sort_dt, str(m.get("id") or ""), bid_sub, doc_end))
    if not candidates:
        return {}
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    eff_bid = next((c[2] for c in candidates if c[2] is not None), None)
    eff_doc = next((c[3] for c in candidates if c[3] is not None), None)
    out: dict[str, str] = {}
    if eff_bid is not None:
        out["bid_submission_at"] = eff_bid.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if eff_doc is not None:
        out["doc_obtain_end_at"] = eff_doc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return out


SOURCE_FALLBACK_REGION: dict[str, str] = {
    "anhui-ggzy-construction": "340000",
    "anhui-government-procurement-spa": "340000",
    "beijing-ccgp": "110000",
    "beijing-ggzy": "110000",
    "changzhou-ggzy": "320400",
    "chongqing-ggzy-trade-014": "500000",
    "fudan-cggg": "310000",
    "guangxi-government-procurement": "450000",
    "guizhou-government-procurement": "520000",
    "hefei-ggzy-engineer": "340100",
    "henan-ggzy-homepage-direct": "410000",
    "henan-government-procurement-home": "410000",
    "hubei-ggzy-construction": "420000",
    "hubei-government-procurement-homepage": "420000",
    "hunan-ggzy-construction": "430000",
    "hunan-government-procurement": "430000",
    "jiangsu-ggzy-construction": "320000",
    "jiangxi-ggzy-announcements": "360000",
    "js-218-206-153-6-trade": "320000",
    "jsjyztb-web-list": "320623",
    "luzhou-ggzy-tzgg": "510500",
    "nanjing-ggzy": "320100",
    "scbid-zbxx": "510000",
    "shaanxi-ggzy-construction": "610000",
    "shaanxi-government-procurement": "610000",
    "shanghai-government-procurement": "310000",
    "shanxi-government-procurement": "140000",
    "shanxi-prec": "140000",
    "shenzhen-ggzy": "440300",
    "shijiazhuang-ggzy-construction": "130100",
    "sichuan-ggzy-construction": "510000",
    "suzhou-ggzy-trade": "320500",
    "tibet-ggzy-construction": "540000",
    "tibet-government-procurement-home": "540000",
    "xinjiang-ggzy-construction": "650000",
    "xinjiang-government-procurement-home": "650000",
    "xuzhou-ggzy": "320300",
    "ygcgfwpt-transaction": "361100",
    "zhejiang-ggzy": "330000",
    "zhejiang-government-procurement": "330000",
}


def effective_region_code(fact: dict, *, source_id: str | None = None) -> str | None:
    """Resolve authoritative GB/T 2260 region code with single-province/city portal cross-check and fallback."""
    fallback: str | None = None
    if isinstance(source_id, str) and source_id.strip():
        fallback = SOURCE_FALLBACK_REGION.get(source_id.strip())
    else:
        rights_tags = fact.get("rights_tags")
        if isinstance(rights_tags, (list, tuple)):
            pub_sources = [
                tag[len("public:") :]
                for tag in rights_tags
                if isinstance(tag, str) and tag.startswith("public:") and len(tag) > len("public:")
            ]
            if len(pub_sources) == 1:
                fallback = SOURCE_FALLBACK_REGION.get(pub_sources[0])

    location = fact.get("location")
    code = ""
    if isinstance(location, dict):
        raw_code = location.get("code")
        if isinstance(raw_code, str):
            code = raw_code.strip()

    if code:
        if (
            fallback
            and len(code) == 6
            and code.isascii()
            and code.isdigit()
            and len(fallback) == 6
            and fallback.isascii()
            and fallback.isdigit()
            and code[:2] != fallback[:2]
        ):
            return fallback
        return code
    return fallback


def derive_fallback_project_stage(fact: dict) -> str:
    """Derive canonical project_stage from an unlinked notice's own notice_type without fabricating project_id."""
    nt = fact.get("notice_type")
    if nt == "acceptance":
        res = ((fact.get("acceptance") or {}).get("result") or "")
        if res == "failed":
            return "acceptance_failed"
        if res == "partial":
            return "partially_accepted"
        return "accepted"
    if nt == "contract":
        return "contracted"
    if nt == "award":
        return "awarded"
    if nt == "termination":
        return "terminated"
    if nt == "failure":
        return "failed"
    if nt == "candidate":
        return "candidate_published"
    if nt in ("amendment", "clarification"):
        title = _text_value(fact.get("title")) or ""
        if _RESULT_AMEND_TITLE_RE.search(title):
            return "awarded"
        return "amended"
    if nt in (
        "tender", "prequalification", "inquiry", "consultation",
        "negotiation", "single_source", "framework", "price_limit",
    ):
        return "announced"
    if nt in ("intent", "plan", "supplier_enrollment"):
        return "intent"
    return ""


def sanitize_published_at(published_at: datetime | None, observed_at: datetime | None) -> datetime | None:
    """Reject pre-2010 or >observed_at+24h OCR/source year hallucinations so effective_published_at falls back cleanly."""
    if published_at is None or published_at.tzinfo is None:
        return None
    if published_at < _MIN_VALID_PUBLISHED_AT:
        return None
    if observed_at is not None and observed_at.tzinfo is not None and published_at > observed_at + timedelta(hours=24):
        return None
    return published_at


def _coerce_date(value: object) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.astimezone(_CHINA_TZ).date() if value.tzinfo else value.date()
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def resolve_effective_published_at(
    published_at_dt: datetime | None,
    portal_published_on: object,
    first_observed_at: datetime | None,
    observed_at: datetime | None,
) -> tuple[datetime | None, str, bool]:
    """3-tier business-first published_at resolution:
    1. notice_body -> verified instant inside the notice body (estimated=False)
    2. portal_list -> list-page publication date at CST midnight (estimated=False)
    3. observed_fallback -> earliest acquisition observed timestamp (estimated=True)
    """
    body_dt = sanitize_published_at(published_at_dt, observed_at)
    if body_dt is not None:
        return body_dt, "notice_body", False

    portal_date = _coerce_date(portal_published_on)
    if portal_date is not None:
        portal_dt = datetime(portal_date.year, portal_date.month, portal_date.day, tzinfo=_CHINA_TZ).astimezone(timezone.utc)
        if sanitize_published_at(portal_dt, observed_at) is not None:
            return portal_dt, "portal_list", False

    if first_observed_at is not None and first_observed_at.tzinfo is not None:
        if observed_at is None or observed_at.tzinfo is None or first_observed_at <= observed_at:
            return first_observed_at, "observed_fallback", True
    if observed_at is not None and observed_at.tzinfo is not None:
        return observed_at, "observed_fallback", True
    return None, "observed_fallback", True


def _safe_project_code(obj: object) -> str | None:
    cleaned = _text_value(obj)
    if cleaned is None:
        return None
    if "\n" in cleaned or "\r" in cleaned:
        return None
    if len(cleaned) > MAX_PROJECT_CODE_CHARS or len(cleaned.encode("utf-8")) > MAX_PROJECT_CODE_BYTES:
        return None
    return cleaned


_JUNK_ORG_HEADERS = frozenset({
    "名称", "单位名称", "机构名称", "企业名称", "公司名称",
    "采购人", "采购人名称", "采购单位", "采购单位名称",
    "招标人", "招标人名称", "招标单位", "招标单位名称",
    "发包人", "发包人名称", "建设单位", "建设单位名称", "甲方", "甲方名称",
    "代理机构", "代理机构名称", "采购代理机构", "采购代理机构名称", "招标代理机构",
    "供应商", "供应商名称", "中标人", "中标人名称", "中标单位", "中标单位名称",
    "中标供应商", "中标供应商名称", "成交供应商", "成交供应商名称", "成交人", "成交单位", "拟中标人",
    "投标人", "投标人名称", "报价人", "报价人名称", "候选人", "候选人名称",
    "中标价格", "中标金额", "成交金额", "投标报价", "中标价", "成交价", "大写中标价格", "中标总价",
    "响应报价", "评审价", "投标总价",
    "项目经理", "项目负责人", "工期", "工期（天）", "工期/交货期", "交货期", "质量标准",
    "统一社会信用代码", "信用代码",
    "包号", "包件号", "标段", "标段号", "标段名称", "分包号",
    "项目名称", "物资名称", "货物名称", "设备名称", "产品名称", "标的名称", "服务名称",
    "联系地址", "联系方式", "联系人", "地址", "供应商地址", "中标供应商地址", "成交供应商地址", "候选人地址", "投标人地址",
    "电话", "邮编", "备注", "序号", "排名", "合计", "小计",
    "预计需求金额", "预计需求金额（万元）", "预计需求金额(万元)", "预算金额",
    "投标报价（元）", "投标报价(元)", "质量目标", "环保目标（如有）", "安全目标（如有）", "工期（日历天）", "详细评",
    "工程总承包项目经理", "设计项目负责人", "施工项目负责人", "技术负责人", "施工员", "质量员", "材料员", "资料员", "安全员",
    "职务", "岗位", "姓名", "职称", "专业", "执业资格", "证书编号", "注册编号", "资格证书", "拟派项目经理", "总监理工程师",
    "包号", "包名称", "包件名称", "标包名称", "分包名称", "标段（包）名称",
})
_GLUED_ORG_CLAUSE_RE = re.compile(
    r"\s+(?:[一二三四五六七八九十\d]+[、.．]\s*)?(?:招标|采购)?(?:项目名称|项目编号|项目概况|项目基本情况|联系方式|联系地址|联系方法)[：:].*$"
)
_ESEAL_PLACEHOLDER_RE = re.compile(r"&&&[^&\n]{1,40}&&&")
_GLUED_PHONE_RE = re.compile(r"(?:1[3-9]\d{9}|0\d{2,3}-\d{7,8})")
_ORG_ENTITY_ANCHOR_RE = re.compile(
    r"(?:公司|集团|医院|局|委员会|中心|大学|学院|研究院|厂|学校|政府)(?:[（(][^（()）]{1,24}[）)])?[、，,]"
)
_JUNK_ORG_INVALID_RE = re.compile(
    r"详见(?:PDF|pdf)?附件|见(?:PDF|pdf)?附件|^[-—/\\无暂无空【】\[\]()（）<>＜＞]+$"
    r"|^第[一二三四五六七八九十\d]+(?:中标|成交)?候选人$|^(?:中标|成交)候选人$"
    r"|^联合体(?:牵头人|牵头单位|牵头方|成员|成员单位|成员方|单位)?$"
    r"|^(?:(?:评标|评审)?专家\s*\d+|招标人代表\s*\d+)$"
    r"|综合评估得分|综合评标得分|经评审的投标价|否决投标|评分项|评审情况|除中标候选人之外"
    r"|^(?:投标报价|响应报价|质量目标|环保目标|安全目标|工期|投标人资质|投标人安全生产|工程总承包项目经理|设计项目负责人|施工项目负责人|技术负责人|施工员|质量员|材料员|资料员|安全员|职务|岗位|姓名|职称|专业|执业资格|证书编号|注册编号|资格证书|拟派项目经理|总监理工程师|中标供应商地址|成交供应商地址|候选人地址|投标人地址|详细评)(?:[（(].*[）)])?$"
)
_JUNK_ORG_CLAUSE_RE = re.compile(
    r"^\s*(?:[一二三四五六七八九十]+、|（[一二三四五六七八九十]+）)"
    r"|^(?:名\s*称|单\s*位|地\s*址|联\s*系|法定代表|项目编号|中标金额|成交金额|预计需求金额)\s*[：:]"
)
_JUNK_ORG_PROSE_RE = re.compile(
    r"[。；！？]|本项目|本次招标|本次采购|预计需求金额|须满足|不接受联合体|进行公开招标"
    r"|具备.{0,6}(?:招标|采购)条件|请潜在投标人|潜在投标人|详见(?:招标|采购)文件"
)
_WINNER_SPLIT_RE = re.compile(
    r"[；;]+|(?:\s*[，,、]\s*|[（(])?(?:[（(]?(?:联合体)?(?:牵头人|牵头单位|牵头方|成员(?:单位|方|名称)?\s*[0-9一二三四五六七八九十]*|单位)[）)]?)\s*[：:]\s*"
)
_WINNER_PREFIX_RE = re.compile(
    r"^\s*(?:【联合体】|\[联合体\]|联合体[：:]?\s*|[（(]?(?:联合体)?(?:牵头人|牵头单位|牵头方|成员(?:单位|方|名称)?\s*[0-9一二三四五六七八九十]*|单位)[）)]?|第[一二三四五六七八九十\d]+(?:中标|成交)?候选人|(?:中标|成交)?候选人|中标人|成交人)\s*[：:]?\s*"
)
_WINNER_CREDIT_SUFFIX_RE = re.compile(
    r"\s*[（(]\s*(?:统一社会信用代码|统一信用代码|社会信用代码|组织机构代码)\s*[：:]?\s*[0-9A-Za-z-]+\s*[）)]\s*$"
)
_ORG_SUFFIX_SPLIT_RE = re.compile(r"(?:[、/／，,]+|\s*(?:和|与|及)\s*)")
_ORG_DASH_SPLIT_RE = re.compile(r"[-—]+")
_BID_FOR_PROJECT_SUFFIX_RE = re.compile(r"\s*对项目[A-Za-z0-9_-]+投标\s*$")
_ORG_ROLE_SUFFIX_RE = re.compile(
    r"\s*[（(]\s*(?:联合体)?(?:牵头人|牵头单位|牵头方|成员(?:单位|方|名称)?\s*[0-9一二三四五六七八九十]*)\s*[）)]\s*$"
)
_ORG_ENTITY_END_RE = re.compile(
    r"(?:公司|集团|研究院|设计院|研究所|事务所|中心|医院|学院|大学|银行|局|厂|院|所|总院|分院|部|队|站|馆|社|处|学校|中学|小学|委员会|普通合伙|有限合伙|特殊普通合伙)"
    r"(?:[（(][^（()）]{1,24}[）)])?$"
)
_EMPTY_PAREN_SUFFIX_RE = re.compile(r"\s*[（(]\s*[/／、，,\-—]*\s*[）)]\s*$")
_NO_CONSORTIUM_SUFFIX_RE = re.compile(r"\s*[（(]\s*无联合体\s*[）)]\s*$")
_CJK_INNER_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])[ \t\u3000]+(?=[\u4e00-\u9fff])")
_NON_ORG_LEGAL_FORM_SUFFIXES = frozenset({"有限合伙", "普通合伙", "特殊普通合伙", "独资企业"})


def _normalize_org_text(text: str) -> str:
    cleaned = _trim_unbalanced_brackets(_strip_glued_org_tail(text))
    cleaned = _NO_CONSORTIUM_SUFFIX_RE.sub("", cleaned).strip()
    cleaned = _CJK_INNER_SPACE_RE.sub("", cleaned).strip()
    return _trim_unbalanced_brackets(cleaned)


def _strip_glued_org_tail(text: str) -> str:
    cleaned = _ESEAL_PLACEHOLDER_RE.sub("", text)
    cleaned = _GLUED_ORG_CLAUSE_RE.sub("", cleaned).strip()
    if _GLUED_PHONE_RE.search(cleaned):
        if m := _ORG_ENTITY_ANCHOR_RE.search(cleaned):
            cleaned = cleaned[: m.end() - 1].rstrip()
    return cleaned


def _trim_unbalanced_brackets(text: str) -> str:
    s = text.strip()
    for open_ch, close_ch in (("<", ">"), ("＜", "＞")):
        while s.startswith(open_ch) and s.endswith(close_ch) and len(s) >= 2:
            s = s[1:-1].strip()
    for open_ch, close_ch in (("【", "】"), ("（", "）"), ("(", ")")):
        while s.endswith(close_ch) and s.count(close_ch) > s.count(open_ch):
            s = s[: -len(close_ch)].strip()
        while s.startswith(open_ch) and s.count(open_ch) > s.count(close_ch):
            s = s[len(open_ch) :].strip()
    return s.strip()


def _is_junk_org_name(name: str | None) -> bool:
    if not isinstance(name, str):
        return True
    cleaned = _normalize_org_text(name)
    if len(cleaned) < 2 or len(cleaned.encode("utf-8")) > MAX_BUYER_NAME_BYTES:
        return True
    if _JUNK_ORG_INVALID_RE.search(cleaned) or _JUNK_ORG_CLAUSE_RE.search(cleaned) or _JUNK_ORG_PROSE_RE.search(cleaned):
        return True
    compact = re.sub(r"[\s：:]+", "", cleaned)
    if compact in _JUNK_ORG_HEADERS:
        return True
    if "\n" in cleaned or "\r" in cleaned:
        return True
    if len(cleaned) > 80 and not _ORG_ENTITY_END_RE.search(cleaned):
        return True
    return False


def _safe_org_name(org: object) -> str | None:
    if not isinstance(org, dict):
        return None
    raw = org.get("name_raw")
    if not isinstance(raw, str):
        return None
    cleaned = _normalize_org_text(raw)
    if _is_junk_org_name(cleaned):
        return None
    return cleaned


def _safe_buyer_name(buyer: dict) -> str | None:
    return _safe_org_name(buyer)


def _safe_code(obj: object) -> str | None:
    if isinstance(obj, dict):
        return _safe_project_code(obj)
    if isinstance(obj, str):
        cleaned = obj.strip()
        if (
            cleaned
            and "\n" not in cleaned
            and "\r" not in cleaned
            and len(cleaned) <= MAX_PROJECT_CODE_CHARS
            and len(cleaned.encode("utf-8")) <= MAX_PROJECT_CODE_BYTES
        ):
            return cleaned
    return None


def _add_bounded_unique(
    target: list[str],
    seen: set[str],
    budget: list[int],
    value: object,
    *,
    max_items: int = MAX_SEARCH_LIST_ITEMS,
    max_item_bytes: int = MAX_SEARCH_TEXT_ITEM_BYTES,
    max_total_bytes: int = MAX_SEARCH_LIST_BYTES,
) -> None:
    if not isinstance(value, str) or len(target) >= max_items:
        return
    cleaned = value.strip()
    if not cleaned or cleaned in seen:
        return
    size = len(cleaned.encode("utf-8"))
    if size > max_item_bytes or budget[0] + size > max_total_bytes:
        return
    seen.add(cleaned)
    target.append(cleaned)
    budget[0] += size


def _normalize_procurement_category(
    raw_cat: str | None,
    title: str,
    subject_categories: list[str] | tuple[str, ...] = (),
) -> str | None:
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


def _is_pure_ancillary_title(title: str) -> bool:
    t = title or ""
    epc_tail_svc = bool(_EPC_TAIL_SERVICE_RE.search(t) and not _JOINT_WORKS_SUP_RE.search(t))
    return bool(_PURE_ENG_SERVICE_TITLE_RE.search(t) and (not _WORKS_CONSTRUCTION_EXEMPT_RE.search(t) or epc_tail_svc))


def _is_implausible_service_budget(val: Decimal | None, title: str, max_price: Decimal | None = None) -> bool:
    if val is None or val < _SERVICE_BUDGET_OUTLIER_CNY:
        return False
    if not _is_pure_ancillary_title(title):
        return False
    if max_price is not None and max_price > Decimal(0) and val <= max_price * Decimal(5):
        return False
    return True


def _is_implausible_small_facility_amount(val: Decimal | None, title: str) -> bool:
    if val is None or val < _SMALL_FACILITY_OUTLIER_CNY:
        return False
    t = title or ""
    return bool(_SMALL_FACILITY_TITLE_RE.search(t) and not _MAJOR_INFRA_EXEMPT_RE.search(t))


def _is_implausible_tiny_unit_rate(val: Decimal | None, title: str) -> bool:
    """Suppress sub-1000 CNY per-hour/unit-rate machinery or earthwork prices misclassified as total award/max_price."""
    return bool(val is not None and val < Decimal(1000) and _TINY_UNIT_RATE_TITLE_RE.search(title or ""))


def _derive_budget_cny(fact: dict) -> Decimal | None:
    val = _derive_lot_sum_cny(fact, "budget")
    if val is None or val < Decimal(1000):
        return None
    title = _text_value(fact.get("title")) or ""
    lots = fact.get("lots")
    if (
        fact.get("budget") is not None
        and isinstance(lots, list)
        and len(lots) == 1
        and isinstance(lots[0], dict)
        and lots[0].get("budget") is not None
    ):
        lb = _cny_decimal(lots[0].get("budget"), allow_multi_lot=True)
        if lb is not None and lb >= Decimal("10000") and (
            (_is_pure_ancillary_title(title) and val >= lb * Decimal("2"))
            or val >= lb * Decimal("10")
        ):
            val = lb
    max_price = _derive_lot_sum_cny(fact, "max_price")
    if _is_implausible_service_budget(val, title, max_price) or _is_implausible_small_facility_amount(val, title):
        return None
    if max_price is not None and max_price >= Decimal("10000"):
        raw_mp = fact.get("max_price")
        if raw_mp is None and isinstance(fact.get("lots"), list) and len(fact["lots"]) == 1 and isinstance(fact["lots"][0], dict):
            raw_mp = fact["lots"][0].get("max_price")
        if not _LOT1_OR_UNIT_RAW_RE.search(_raw_money_text(raw_mp)):
            if _is_pure_ancillary_title(title) and val >= max_price * Decimal("2"):
                return None
            lots = fact.get("lots")
            if (not isinstance(lots, list) or len(lots) <= 1) and val >= max_price * Decimal("10"):
                return None
    return val


def _derive_max_price_cny(fact: dict) -> Decimal | None:
    mp = _derive_lot_sum_cny(fact, "max_price")
    if mp is None:
        return None
    title = _text_value(fact.get("title")) or ""
    if _is_implausible_small_facility_amount(mp, title) or _is_implausible_tiny_unit_rate(mp, title):
        return None
    return mp


def _derive_lot_sum_cny(fact: dict, field: str) -> Decimal | None:
    """Return top-level CNY amount or, if top-level is absent, sum across all lots when every lot has a CNY amount."""
    allow_multi = field in ("budget", "max_price")
    if fact.get(field) is not None:
        return _cny_decimal(fact.get(field), allow_multi_lot=allow_multi)
    lots = fact.get("lots")
    if not isinstance(lots, list) or not lots:
        return None
    total = Decimal(0)
    count = 0
    for lot in lots:
        if not isinstance(lot, dict):
            return None
        val = _cny_decimal(lot.get(field), allow_multi_lot=allow_multi)
        if val is None:
            return None
        total += val
        count += 1
    return total if count > 0 else None


def _quantize_cny(dec: Decimal | None) -> float | None:
    if dec is None or dec < Decimal(0) or dec > MAX_CNY_AMOUNT:
        return None
    quantized = dec.quantize(Decimal("0.01"))
    if quantized > MAX_CNY_AMOUNT:
        return None
    return float(quantized)


def extract_search_metadata_fields(fact: dict) -> dict:
    """Extract cleaned structured search metadata from a notice or procurement_project fact.

    Reuses the exact same CNY, winner, category, and deadline derivations as
    ``extract_notice_current`` so OpenSearch and ``dom_proc_notices_current`` stay aligned.
    """
    extra_identifiers: list[str] = []
    seen_ids: set[str] = set()
    for candidate in (
        _safe_code(fact.get("notice_code")),
        _safe_code(fact.get("project_code")),
        _safe_code(fact.get("approval_code")),
    ):
        _add_unique(extra_identifiers, seen_ids, candidate)

    buyer = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}
    agency = fact.get("agency") if isinstance(fact.get("agency"), dict) else {}
    project_owner = fact.get("project_owner") if isinstance(fact.get("project_owner"), dict) else {}
    single_source = fact.get("single_source_supplier") if isinstance(fact.get("single_source_supplier"), dict) else {}
    for org in (buyer, agency, project_owner, single_source):
        _add_unique(extra_identifiers, seen_ids, _safe_code(org.get("uscc")))

    winner_names: list[str] = []
    seen_winner_names: set[str] = set()
    winner_usccs: list[str] = []
    seen_winner_usccs: set[str] = set()
    ranked_candidates: list[tuple[int, list[str]]] = []
    categories: list[str] = []
    seen_categories: set[str] = set()
    observed_at_dt = _instant_dt(fact.get("observed_at"))
    published_at_dt = sanitize_published_at(_instant_dt(fact.get("published_at")), observed_at_dt)
    eff_pub_for_deadline = published_at_dt or observed_at_dt
    bid_submission_at: datetime | None = None
    doc_obtain_end_at: datetime | None = None

    lot_names: list[str] = []
    seen_lot_names: set[str] = set()
    lot_names_bytes = [0]
    item_names: list[str] = []
    seen_item_names: set[str] = set()
    item_names_bytes = [0]
    item_specs: list[str] = []
    seen_item_specs: set[str] = set()
    item_specs_bytes = [0]
    brands: list[str] = []
    seen_brands: set[str] = set()
    brands_bytes = [0]
    requirements: list[str] = []
    seen_requirements: set[str] = set()
    requirements_bytes = [0]
    scopes: list[str] = []
    seen_scopes: set[str] = set()
    scopes_bytes = [0]
    sme_policies: list[str] = []
    seen_sme_policies: set[str] = set()
    sme_policies_bytes = [0]
    evaluation_methods: list[str] = []
    seen_eval_methods: set[str] = set()
    lot_proc_categories: set[str] = set()
    consortium_vals: set[bool] = set()
    auth_vals: set[bool] = set()
    sme_reserved_vals: set[bool] = set()

    for sc in fact.get("subject_categories") or []:
        if isinstance(sc, dict):
            cat = sc.get("category")
            if isinstance(cat, dict):
                _add_unique(categories, seen_categories, cat.get("code"))

    raw_brand_parts: list[str] = []

    def _collect_item_fields(item: dict, *, is_awarded: bool) -> None:
        _add_bounded_unique(item_names, seen_item_names, item_names_bytes, _text_value(item.get("name")))
        _add_bounded_unique(item_specs, seen_item_specs, item_specs_bytes, _text_value(item.get("spec")))
        if is_awarded:
            brand_val = _text_value(item.get("brand"))
            _add_bounded_unique(item_specs, seen_item_specs, item_specs_bytes, _text_value(item.get("model")))
        else:
            brand_val = _text_value(item.get("brand_required"))
            _add_bounded_unique(item_specs, seen_item_specs, item_specs_bytes, _text_value(item.get("model_required")))
        if brand_val:
            is_med_here = "medical_equipment" in seen_categories
            for part in _split_brands_safe(brand_val):
                cleaned_brand = _normalize_brand(part)
                if cleaned_brand and not _is_junk_brand(cleaned_brand):
                    raw_brand_parts.append(cleaned_brand)
                elif cleaned_brand and _COMPANY_BRAND_SUFFIX_RE.search(cleaned_brand):
                    for parent in _matching_brands(part, _BRAND_ALIAS_PATTERNS, is_medical=is_med_here):
                        raw_brand_parts.append(parent)
        for cat in item.get("categories") or []:
            if isinstance(cat, dict):
                _add_unique(categories, seen_categories, cat.get("code"))

    def _collect_conditions(cond: object) -> None:
        if not isinstance(cond, dict):
            return
        _add_bounded_unique(
            scopes, seen_scopes, scopes_bytes, _text_value(cond.get("scope")),
            max_item_bytes=MAX_SEARCH_SCOPE_ITEM_BYTES,
        )
        raw_sme = _text_value(cond.get("sme_policy"))
        sme_res = _classify_sme_reserved(raw_sme)
        if sme_res is not None:
            sme_reserved_vals.add(sme_res)
        sme_val = _clean_sme_policy(raw_sme)
        if sme_val and not _is_negated_sme_policy(sme_val):
            _add_bounded_unique(sme_policies, seen_sme_policies, sme_policies_bytes, sme_val)

    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        _add_bounded_unique(lot_names, seen_lot_names, lot_names_bytes, _text_value(lot.get("name")))
        lcat = lot.get("procurement_category")
        if isinstance(lcat, str) and lcat.strip():
            lot_proc_categories.add(lcat.strip())
        eval_m = lot.get("evaluation_method")
        if isinstance(eval_m, str) and eval_m.strip():
            _add_unique(evaluation_methods, seen_eval_methods, eval_m)
        if isinstance(lot.get("consortium_allowed"), bool):
            consortium_vals.add(lot["consortium_allowed"])
        if isinstance(lot.get("authorization_required"), bool):
            auth_vals.add(lot["authorization_required"])
        for item in lot.get("items") or []:
            if isinstance(item, dict):
                _collect_item_fields(item, is_awarded=False)
        for req in lot.get("requirements") or []:
            if isinstance(req, dict):
                rtext = _text_value(req.get("text"))
                _add_bounded_unique(requirements, seen_requirements, requirements_bytes, rtext)
                if req.get("kind") == "authorization" and rtext:
                    if _OEM_AUTH_REQ_POS_RE.search(rtext) and not _OEM_AUTH_REQ_NEG_RE.search(rtext):
                        auth_vals.add(True)
                grade = _text_value(req.get("grade_required"))
                if grade and (not rtext or grade not in rtext):
                    _add_bounded_unique(requirements, seen_requirements, requirements_bytes, grade)
        _collect_conditions(lot.get("conditions"))
        for ddl in lot.get("deadlines") or []:
            if not isinstance(ddl, dict):
                continue
            dtype = ddl.get("type")
            at = _instant_dt(ddl.get("at"))
            if at is None or _is_inverted_deadline(at, eff_pub_for_deadline):
                continue
            if dtype == "bid_submission" and (bid_submission_at is None or at < bid_submission_at):
                bid_submission_at = at
            elif dtype == "doc_obtain_end" and (doc_obtain_end_at is None or at < doc_obtain_end_at):
                doc_obtain_end_at = at
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            stage = br.get("stage")
            if (
                (stage == "award" and br.get("is_winner") is not False and br.get("result_kind") != "framework_shortlist")
                or br.get("is_winner") is True
            ):
                _collect_bid_result_orgs(br, winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)
            elif stage == "candidate":
                c_names: list[str] = []
                _collect_bid_result_orgs(br, c_names, set(), [], set())
                if c_names:
                    rank = br.get("rank")
                    ranked_candidates.append((rank if isinstance(rank, int) and rank > 0 else (1 << 30), c_names))
            for aitem in br.get("awarded_items") or []:
                if isinstance(aitem, dict):
                    _collect_item_fields(aitem, is_awarded=True)
        for win in lot.get("winners") or []:
            if isinstance(win, dict):
                _collect_bid_result_orgs(win, winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)
                for aitem in win.get("awarded_items") or []:
                    if isinstance(aitem, dict):
                        _collect_item_fields(aitem, is_awarded=True)
        for cand in lot.get("candidates") or []:
            if isinstance(cand, dict):
                c_names: list[str] = []
                _collect_bid_result_orgs(cand, c_names, set(), [], set())
                if c_names:
                    rank = cand.get("rank")
                    ranked_candidates.append((rank if isinstance(rank, int) and rank > 0 else (1 << 30), c_names))

    contract = fact.get("contract")
    if isinstance(contract, dict):
        if fact.get("notice_type") == "contract":
            _collect_org(contract.get("supplier"), winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)
        _collect_conditions(contract.get("conditions"))
        for citem in contract.get("items") or []:
            if isinstance(citem, dict):
                _collect_item_fields(citem, is_awarded=True)

    acceptance = fact.get("acceptance")
    if isinstance(acceptance, dict):
        _add_bounded_unique(
            scopes, seen_scopes, scopes_bytes, _text_value(acceptance.get("scope")),
            max_item_bytes=MAX_SEARCH_SCOPE_ITEM_BYTES,
        )

    for uscc in winner_usccs:
        _add_unique(extra_identifiers, seen_ids, _safe_code(uscc))

    out: dict = {}
    if extra_identifiers:
        out["extra_identifiers"] = extra_identifiers[:64]

    raw_proc_cat = fact.get("procurement_category")
    if not (isinstance(raw_proc_cat, str) and raw_proc_cat.strip()) and len(lot_proc_categories) == 1:
        raw_proc_cat = next(iter(lot_proc_categories))
    if (norm_proc_cat := _normalize_procurement_category(raw_proc_cat, _text_value(fact.get("title")) or "", categories)) is not None:
        out["procurement_category"] = norm_proc_cat

    for key in ("method", "trading_system"):
        val = fact.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()

    title_str = _text_value(fact.get("title")) or ""
    categories = _filter_blocked_categories(categories, title_str)
    if categories:
        out["categories"] = categories[:64]

    for key, org in (
        ("buyer", buyer),
        ("agency", agency),
        ("project_owner", project_owner),
        ("single_source_supplier", single_source),
    ):
        name = _safe_org_name(org)
        if name:
            out[key] = name

    # Enforce a shared per-notice rich-list UTF-8 byte ceiling (8192 B) across winners and all
    # business-text lists so a 32-notice export page stays safely within the 1 MiB transport budget
    # under ensure_ascii=True CJK escaping. Prioritize highest-signal fields first.
    notice_rich_bytes = 0

    def _fit_list(values: list[str], *, max_items: int, max_field_bytes: int, max_item_bytes: int) -> list[str]:
        nonlocal notice_rich_bytes
        fitted: list[str] = []
        field_bytes = 0
        for item in values:
            if len(fitted) >= max_items:
                break
            size = len(item.encode("utf-8"))
            if size > max_item_bytes:
                continue
            if field_bytes + size > max_field_bytes or notice_rich_bytes + size > MAX_NOTICE_RICH_LIST_BYTES:
                continue
            fitted.append(item)
            field_bytes += size
            notice_rich_bytes += size
        return fitted

    search_kw_values = [
        sk["keyword"].strip() for sk in (fact.get("search_keywords") or [])
        if isinstance(sk, dict) and isinstance(sk.get("keyword"), str) and sk["keyword"].strip()
    ]
    is_medical = "medical_equipment" in seen_categories
    if title_str:
        for parent in _matching_brands(title_str, _STRONG_TEXT_BRAND_PATTERNS, is_medical=is_medical):
            _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)
    for cleaned_brand in raw_brand_parts:
        _add_bounded_unique(brands, seen_brands, brands_bytes, cleaned_brand, max_item_bytes=512)
        for parent in _matching_brands(cleaned_brand, _BRAND_ALIAS_PATTERNS, is_medical=is_medical):
            _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)
    for iname in item_names:
        for parent in _matching_brands(iname, _STRONG_TEXT_BRAND_PATTERNS, is_medical=is_medical):
            _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)
    for kw_text in search_kw_values:
        for parent in _matching_brands(kw_text, _BRAND_ALIAS_PATTERNS, is_medical=is_medical):
            _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)
    brief_text = ""
    brief_obj = fact.get("decision_brief")
    if isinstance(brief_obj, dict) and isinstance(brief_obj.get("summary"), str):
        brief_text = brief_obj["summary"].strip()
    if brief_text:
        for parent in _matching_brands(brief_text, _STRONG_TEXT_BRAND_PATTERNS, is_medical=is_medical):
            _add_bounded_unique(brands, seen_brands, brands_bytes, parent, max_item_bytes=512)

    candidate_names: list[str] = []
    seen_candidate_names: set[str] = set()
    for _, names_list in sorted(ranked_candidates, key=lambda pair: pair[0]):
        for cname in names_list:
            if cname not in seen_candidate_names:
                seen_candidate_names.add(cname)
                candidate_names.append(cname)

    safe_winners = _fit_list(winner_names, max_items=64, max_field_bytes=2048, max_item_bytes=MAX_BUYER_NAME_BYTES)
    if safe_winners:
        out["winners"] = safe_winners

    safe_candidates = _fit_list(candidate_names, max_items=64, max_field_bytes=2048, max_item_bytes=MAX_BUYER_NAME_BYTES)
    if safe_candidates:
        out["candidates"] = safe_candidates

    funding = _text_value(fact.get("funding_source"))
    if funding and len(funding.encode("utf-8")) <= MAX_PROJECT_CODE_BYTES:
        out["funding_source"] = funding

    for key, values, f_cap, i_cap in (
        ("brands", brands, 1024, 512),
        ("search_keywords", search_kw_values, 1536, 128),
        ("semantic_tags", [
            st["tag"].strip() for st in (fact.get("semantic_tags") or [])
            if isinstance(st, dict) and isinstance(st.get("tag"), str) and st["tag"].strip()
        ], 512, 128),
        ("flexible_attributes", [
            f"{fa['key'].strip()}: {fa['value'].strip()}"
            for fa in (fact.get("flexible_attributes") or [])
            if isinstance(fa, dict) and isinstance(fa.get("key"), str) and isinstance(fa.get("value"), str)
            and fa["key"].strip() and fa["value"].strip()
        ], 1024, 256),
        ("item_names", item_names, 2048, MAX_SEARCH_TEXT_ITEM_BYTES),
        ("lot_names", lot_names, 1024, MAX_SEARCH_TEXT_ITEM_BYTES),
        ("requirements", requirements, 2048, MAX_SEARCH_TEXT_ITEM_BYTES),
        ("scopes", scopes, 2048, MAX_SEARCH_SCOPE_ITEM_BYTES),
        ("sme_policies", sme_policies, 1024, MAX_SEARCH_TEXT_ITEM_BYTES),
        ("item_specs", item_specs, 1024, MAX_SEARCH_TEXT_ITEM_BYTES),
    ):
        fitted = _fit_list(values, max_items=MAX_SEARCH_LIST_ITEMS, max_field_bytes=f_cap, max_item_bytes=i_cap)
        if fitted:
            out[key] = fitted

    brief = fact.get("decision_brief")
    if isinstance(brief, dict) and isinstance(brief.get("summary"), str) and brief["summary"].strip():
        btext = " ".join(brief["summary"].split()).strip()
        encoded_b = btext.encode("utf-8")
        if len(encoded_b) > 1536:
            btext = encoded_b[:1536].decode("utf-8", errors="ignore").strip()
        if btext:
            out["decision_brief"] = btext

    if evaluation_methods:
        out["evaluation_methods"] = evaluation_methods[:16]

    if consortium_vals:
        out["consortium_allowed"] = True if True in consortium_vals else False
    if auth_vals:
        out["authorization_required"] = True if True in auth_vals else False
    if sme_reserved_vals:
        out["sme_reserved"] = True if True in sme_reserved_vals else False

    budget_val = _quantize_cny(_derive_budget_cny(fact))
    max_price_val = _quantize_cny(_derive_max_price_cny(fact))
    if _is_suppressed_noise_max_price(max_price_val, budget_val):
        max_price_val = None
    award_val = _quantize_cny(_derive_award_amount_cny(fact))
    if budget_val is not None:
        out["budget_cny"] = budget_val
    if max_price_val is not None:
        out["max_price_cny"] = max_price_val
    if award_val is not None:
        out["award_amount_cny"] = award_val
    lots_list = fact.get("lots") if isinstance(fact.get("lots"), list) else []
    budget_raw = _raw_money_text(fact.get("budget")) or (
        _raw_money_text(lots_list[0].get("budget")) if len(lots_list) == 1 and isinstance(lots_list[0], dict) else ""
    )
    mp_raw = _raw_money_text(fact.get("max_price")) or (
        _raw_money_text(lots_list[0].get("max_price")) if len(lots_list) == 1 and isinstance(lots_list[0], dict) else ""
    )
    prefer_max_price = (
        len(lots_list) <= 1
        and budget_val is not None
        and max_price_val is not None
        and max_price_val >= 10000.0
        and not _LOT1_OR_UNIT_RAW_RE.search(mp_raw)
        and (
            budget_val > max_price_val * 1.5
            or (bool(_TOTAL_INVEST_RAW_RE.search(budget_raw)) and budget_val > max_price_val * 1.05)
            or (norm_proc_cat == "works" and budget_val > max_price_val * 1.15)
        )
    )
    effective_val = (
        max_price_val if prefer_max_price else (budget_val if budget_val is not None else (max_price_val if max_price_val is not None else award_val))
    )
    if effective_val is not None:
        out["effective_amount_cny"] = effective_val

    cand_rank1_val = _quantize_cny(derive_candidate_rank1_amount_cny(fact))
    if cand_rank1_val is not None:
        out["candidate_rank1_amount_cny"] = cand_rank1_val
    rank1_cands = derive_rank1_candidates(fact)
    if rank1_cands:
        safe_rank1 = _fit_list(rank1_cands, max_items=16, max_field_bytes=1024, max_item_bytes=MAX_BUYER_NAME_BYTES)
        if safe_rank1:
            out["rank1_candidates"] = safe_rank1
    raw_bid_entries = extract_bid_entries(fact)
    if raw_bid_entries:
        bid_entries: list[dict] = []
        bid_bytes = 0
        for entry in raw_bid_entries:
            if len(bid_entries) >= 16:
                break
            bsize = len(entry["bidder"].encode("utf-8")) + 48
            if bid_bytes + bsize > 1536 or notice_rich_bytes + bsize > MAX_NOTICE_RICH_LIST_BYTES:
                continue
            bid_entries.append(entry)
            bid_bytes += bsize
            notice_rich_bytes += bsize
        if bid_entries:
            out["bid_entries"] = bid_entries

    if bid_submission_at is not None and bid_submission_at.tzinfo is not None:
        out["bid_submission_at"] = bid_submission_at
    if doc_obtain_end_at is not None and doc_obtain_end_at.tzinfo is not None:
        out["doc_obtain_end_at"] = doc_obtain_end_at

    return out


def _raw_money_text(obj: object) -> str:
    return str(obj.get("raw") or "") if isinstance(obj, dict) else ""


_SPACED_DECIMAL_RE = re.compile(r"(?<=\d)\s*\.\s*(?=\d)")


def _cny_decimal(obj: object, *, allow_multi_lot: bool = False) -> Decimal | None:
    if not isinstance(obj, dict):
        return None
    if obj.get("currency") != "CNY":
        return None
    raw = obj.get("value")
    if not isinstance(raw, str) or not raw.strip():
        return None
    raw_text = obj.get("raw")
    val: Decimal | None = None
    if allow_multi_lot and isinstance(raw_text, str):
        val = parse_multi_lot_money_cny(raw_text)
    if val is None:
        try:
            val = Decimal(raw.strip())
        except InvalidOperation:
            return None
    if val == Decimal(0) and isinstance(raw_text, str) and _SPACED_DECIMAL_RE.search(raw_text):
        from miaoqia.sdk.zh import parse_money
        repaired = parse_money(raw_text)
        if repaired is not None and repaired[1] == "CNY":
            try:
                val = Decimal(repaired[0])
            except InvalidOperation:
                pass
    if not val.is_finite() or val < Decimal(0) or val > MAX_CNY_AMOUNT:
        return None
    if Decimal(0) < val <= Decimal(1):
        return None
    if Decimal(0) < val < Decimal(1000) and (val * Decimal(1000)) % Decimal(1) != Decimal(0):
        return None
    if (
        isinstance(raw_text, str)
        and Decimal(0) < val < Decimal(1000)
        and ("￥" in raw_text or "¥" in raw_text)
        and "元" not in raw_text
        and (val * Decimal(100)) % Decimal(1) != Decimal(0)
    ):
        return None
    if isinstance(raw_text, str):
        if _UNIT_RATE_PREFIX_RE.search(raw_text) or _UNIT_RATE_INLINE_RE.search(raw_text):
            return None
        if val >= Decimal("10000000000") and "万元" in raw_text and _WANYUAN_TYPO_RE.search(raw_text):
            return None
    return val


def _derive_award_amount_cny(fact: dict) -> Decimal | None:
    title = _text_value(fact.get("title")) or ""
    if fact.get("award_amount") is not None:
        val = _cny_decimal(fact.get("award_amount"))
        if val is None or val <= Decimal(0):
            return None
        return None if (_is_implausible_small_facility_amount(val, title) or _is_implausible_tiny_unit_rate(val, title)) else val
    if fact.get("notice_type") == "contract":
        contract = fact.get("contract")
        if isinstance(contract, dict) and contract.get("amount_kind") not in ("ceiling", "estimated"):
            val = _cny_decimal(contract.get("amount"))
            if val is None or val <= Decimal(0):
                return None
            return None if (_is_implausible_small_facility_amount(val, title) or _is_implausible_tiny_unit_rate(val, title)) else val
        return None
    if fact.get("notice_type") is None:
        lots = fact.get("lots")
        if not isinstance(lots, list) or not lots:
            return None
        total = Decimal(0)
        count = 0
        for lot in lots:
            if not isinstance(lot, dict) or lot.get("award_amount") is None:
                continue
            val = _cny_decimal(lot.get("award_amount"))
            if val is None or val <= Decimal(0):
                continue
            total += val
            count += 1
        if count == 0 or total <= Decimal(0) or total > MAX_CNY_AMOUNT:
            return None
        return None if (_is_implausible_small_facility_amount(total, title) or _is_implausible_tiny_unit_rate(total, title)) else total
    if fact.get("notice_type") != "award":
        return None
    if fact.get("result_details_pending") is True:
        return None
    winners: list[dict] = []
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            if (
                br.get("stage") == "award"
                and br.get("result_kind") != "framework_shortlist"
                and br.get("is_winner") is not False
            ):
                if br.get("price") is None and _is_junk_org_name((br.get("bidder") or {}).get("name_raw")):
                    continue
                winners.append(br)
    if not winners:
        return None
    total = Decimal(0)
    for br in winners:
        if br.get("price_kind") != "total":
            return None
        price = _cny_decimal(br.get("price"))
        if price is None:
            return None
        total += price
    if total <= Decimal(0) or total > MAX_CNY_AMOUNT or _is_implausible_small_facility_amount(total, title) or _is_implausible_tiny_unit_rate(total, title):
        return None
    return total


def _instant_dt(obj: object) -> datetime | None:
    if isinstance(obj, dict):
        v = obj.get("value")
        if isinstance(v, str) and v.strip():
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
    elif isinstance(obj, str) and obj.strip():
        return datetime.fromisoformat(obj.replace("Z", "+00:00"))
    return None


def _is_inverted_deadline(at: datetime, published_at: datetime | None) -> bool:
    return (
        published_at is not None
        and at.tzinfo is not None
        and published_at.tzinfo is not None
        and at < published_at - timedelta(days=180)
    )


def _add_unique(target: list[str], seen: set[str], value: object) -> None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            target.append(cleaned)


def _clean_winner_name(name: str) -> str:
    cleaned = _WINNER_PREFIX_RE.sub("", name.strip())
    cleaned = _trim_unbalanced_brackets(_strip_glued_org_tail(cleaned))
    cleaned = _WINNER_PREFIX_RE.sub("", cleaned)
    cleaned = _BID_FOR_PROJECT_SUFFIX_RE.sub("", cleaned)
    cleaned = _WINNER_CREDIT_SUFFIX_RE.sub("", cleaned)
    cleaned = _ORG_ROLE_SUFFIX_RE.sub("", cleaned)
    cleaned = _EMPTY_PAREN_SUFFIX_RE.sub("", cleaned)
    cleaned = _NO_CONSORTIUM_SUFFIX_RE.sub("", cleaned)
    cleaned = _trim_unbalanced_brackets(_strip_glued_org_tail(cleaned))
    if cleaned.endswith("联合体"):
        cleaned = cleaned[: -len("联合体")].strip()
    cleaned = _ORG_ROLE_SUFFIX_RE.sub("", cleaned)
    cleaned = _EMPTY_PAREN_SUFFIX_RE.sub("", cleaned)
    return _normalize_org_text(cleaned)


def _split_parenthetical_consortium(cleaned: str) -> list[str] | None:
    if len(cleaned) < 10 or not cleaned.endswith(("）", ")")):
        return None
    close_ch = cleaned[-1]
    open_ch = "（" if close_ch == "）" else "("
    depth = 0
    open_idx = -1
    for i in range(len(cleaned) - 1, -1, -1):
        ch = cleaned[i]
        if ch == close_ch:
            depth += 1
        elif ch == open_ch:
            depth -= 1
            if depth == 0:
                open_idx = i
                break
    if open_idx <= 3:
        return None
    outer = _clean_winner_name(cleaned[:open_idx])
    inner_raw = cleaned[open_idx + 1 : -1].strip()
    if not outer or not inner_raw:
        return None
    if len(outer) < 4 or not _ORG_ENTITY_END_RE.search(outer) or _is_junk_org_name(outer):
        return None
    raw_inners = _ORG_SUFFIX_SPLIT_RE.split(inner_raw) if _ORG_SUFFIX_SPLIT_RE.search(inner_raw) else [inner_raw]
    clean_inners = [_clean_winner_name(p) for p in raw_inners if p.strip()]
    if not clean_inners:
        return None
    if any(
        len(p) < 4
        or p in _NON_ORG_LEGAL_FORM_SUFFIXES
        or not _ORG_ENTITY_END_RE.search(p)
        or _is_junk_org_name(p)
        for p in clean_inners
    ):
        return None
    if len(clean_inners) == 1 and clean_inners[0].endswith(("分公司", "办事处", "项目部")):
        return None
    return [outer, *clean_inners]


def _split_org_list(raw_name: object) -> list[str]:
    if not isinstance(raw_name, str):
        return []
    out: list[str] = []
    for part in _WINNER_SPLIT_RE.split(raw_name):
        cleaned = _clean_winner_name(part)
        if not cleaned:
            continue
        if paren_split := _split_parenthetical_consortium(cleaned):
            out.extend(paren_split)
            continue
        if _ORG_SUFFIX_SPLIT_RE.search(cleaned):
            sub_parts = _ORG_SUFFIX_SPLIT_RE.split(cleaned)
            clean_subs = [_clean_winner_name(sp) for sp in sub_parts]
            if len(clean_subs) > 1 and all(
                len(sc) >= 4 and _ORG_ENTITY_END_RE.search(sc) and not _is_junk_org_name(sc)
                for sc in clean_subs
            ):
                out.extend(clean_subs)
                continue
        if _ORG_DASH_SPLIT_RE.search(cleaned):
            dash_parts = _ORG_DASH_SPLIT_RE.split(cleaned)
            clean_dash = [_clean_winner_name(dp) for dp in dash_parts]
            if len(clean_dash) > 1 and all(
                len(sc) >= 4 and _ORG_ENTITY_END_RE.search(sc) and not _is_junk_org_name(sc)
                for sc in clean_dash
            ):
                out.extend(clean_dash)
                continue
        if not _is_junk_org_name(cleaned):
            out.append(cleaned)
    return out


def _collect_org(org: object, names: list[str], seen_names: set[str], usccs: list[str], seen_usccs: set[str]) -> None:
    if not isinstance(org, dict):
        return
    for cleaned in _split_org_list(org.get("name_raw")):
        _add_unique(names, seen_names, cleaned)
    _add_unique(usccs, seen_usccs, org.get("uscc"))


def _collect_bid_result_orgs(br: dict, names: list[str], seen_names: set[str], usccs: list[str], seen_usccs: set[str]) -> None:
    bidder = br.get("bidder") if isinstance(br.get("bidder"), dict) else None
    members = [m for m in (br.get("consortium_members") or []) if isinstance(m, dict)]
    member_names: list[str] = []
    seen_local: set[str] = set()
    member_usccs: list[str] = []
    for m in members:
        for cleaned in _split_org_list(m.get("name_raw")):
            if cleaned not in seen_local:
                seen_local.add(cleaned)
                member_names.append(cleaned)
        if isinstance(m.get("uscc"), str) and m["uscc"].strip():
            member_usccs.append(m["uscc"].strip())

    skip_bidder_wrapper = False
    if bidder is not None and member_names:
        raw_bidder = bidder.get("name_raw")
        if isinstance(raw_bidder, str):
            raw_stripped = raw_bidder.strip()
            if (
                "联合体" in raw_stripped
                or len(_split_org_list(raw_stripped)) > 1
                or any(raw_stripped != mn and mn in raw_stripped for mn in member_names)
            ):
                skip_bidder_wrapper = True

    if bidder is not None:
        if not skip_bidder_wrapper:
            for cleaned in _split_org_list(bidder.get("name_raw")):
                _add_unique(names, seen_names, cleaned)
        _add_unique(usccs, seen_usccs, bidder.get("uscc"))
    for mn in member_names:
        _add_unique(names, seen_names, mn)
    for mu in member_usccs:
        _add_unique(usccs, seen_usccs, mu)


def _bid_entry_total_cny(entry: dict, title: str) -> Decimal | None:
    if entry.get("price_kind") != "total":
        return None
    dec = _cny_decimal(entry.get("price"))
    if dec is None or dec <= Decimal(0):
        return None
    if _is_implausible_small_facility_amount(dec, title) or _is_implausible_tiny_unit_rate(dec, title):
        return None
    return dec


def extract_bid_entries(fact: dict) -> list[dict]:
    """Extract normalized per-bidder structured candidate bid_entries bounded for OpenSearch nested agg."""
    if fact.get("notice_type") != "candidate":
        return []
    title = _text_value(fact.get("title")) or ""
    out: list[dict] = []
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        lot_cand_idx = 0
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            stage_raw = br.get("stage")
            stage = stage_raw.strip() if isinstance(stage_raw, str) and stage_raw.strip() else ""
            if stage != "candidate":
                continue
            rank_raw = br.get("rank")
            if isinstance(rank_raw, int) and rank_raw > 0:
                rank = rank_raw
                lot_cand_idx = max(lot_cand_idx, rank_raw)
            else:
                lot_cand_idx += 1
                rank = lot_cand_idx
            names: list[str] = []
            _collect_bid_result_orgs(br, names, set(), [], set())
            if not names:
                continue
            price_kind = br.get("price_kind") if isinstance(br.get("price_kind"), str) and br.get("price_kind") else None
            price_dec = _bid_entry_total_cny(br, title)
            price_cny = _quantize_cny(price_dec) if len(names) == 1 else None
            for bname in names:
                if len(out) >= 16:
                    return out
                item: dict = {
                    "bidder": bname,
                    "rank": rank,
                    "stage": stage,
                    "is_winner": False,
                }
                if price_cny is not None:
                    item["price_cny"] = price_cny
                if price_kind is not None:
                    item["price_kind"] = price_kind
                out.append(item)
    return out


def derive_rank1_candidates(fact: dict) -> list[str]:
    """Return unique cleaned bidder names ranked #1 at candidate stage across lots."""
    out: list[str] = []
    seen: set[str] = set()
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        lot_cand_idx = 0
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict) or br.get("stage") != "candidate":
                continue
            lot_cand_idx += 1
            rank = br.get("rank")
            eff_rank = rank if isinstance(rank, int) and rank > 0 else lot_cand_idx
            if eff_rank != 1:
                continue
            _collect_bid_result_orgs(br, out, seen, [], set())
    return out


def derive_candidate_rank1_amount_cny(fact: dict) -> Decimal | None:
    """Derive Rank-1 candidate total bid amount (CNY) across candidate lots without mixing competing losers."""
    if fact.get("notice_type") != "candidate" or fact.get("result_details_pending") is True:
        return None
    title = _text_value(fact.get("title")) or ""
    lot_totals: list[Decimal] = []
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        cands: list[tuple[int, dict]] = []
        for idx, br in enumerate(lot.get("bid_results") or [], start=1):
            if not isinstance(br, dict) or br.get("stage") != "candidate":
                continue
            rank = br.get("rank")
            eff_rank = rank if isinstance(rank, int) and rank > 0 else idx
            cands.append((eff_rank, br))
        if not cands:
            continue
        min_rank = min(r for r, _ in cands)
        if min_rank != 1:
            continue
        rank1_prices = [_bid_entry_total_cny(br, title) for r, br in cands if r == 1]
        valid = [p for p in rank1_prices if p is not None]
        if not valid:
            return None
        # Take the first Rank-1 bid for this lot so tied rank-1 placeholders never double-count.
        lot_totals.append(valid[0])
    if not lot_totals:
        return None
    total = sum(lot_totals, Decimal(0))
    if total <= Decimal(0) or total > MAX_CNY_AMOUNT:
        return None
    return total


def extract_notice_current(
    fact: dict,
    *,
    source_id: str,
    portal_published_on: object = None,
    first_observed_at: datetime | None = None,
) -> dict:
    """Extract typed columns for dom_proc_notices_current from a full tendering.notice fact."""
    buyer = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}

    winner_names: list[str] = []
    seen_winner_names: set[str] = set()
    winner_usccs: list[str] = []
    seen_winner_usccs: set[str] = set()
    categories: list[str] = []
    seen_categories: set[str] = set()
    observed_at = _instant_dt(fact.get("observed_at"))
    recorded_at = _instant_dt(fact.get("recorded_at"))
    if observed_at is None or recorded_at is None:
        raise ValueError("notice fact requires observed_at and recorded_at")
    eff_first_obs = (
        first_observed_at
        if (first_observed_at is not None and first_observed_at.tzinfo is not None and first_observed_at <= observed_at)
        else observed_at
    )
    eff_published_at, published_at_source, published_at_estimated = resolve_effective_published_at(
        _instant_dt(fact.get("published_at")),
        portal_published_on,
        eff_first_obs,
        observed_at,
    )
    bid_submission_at: datetime | None = None

    for sc in fact.get("subject_categories") or []:
        if isinstance(sc, dict):
            cat = sc.get("category")
            if isinstance(cat, dict):
                _add_unique(categories, seen_categories, cat.get("code"))

    lot_proc_categories: set[str] = set()
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        lcat = lot.get("procurement_category")
        if isinstance(lcat, str) and lcat.strip():
            lot_proc_categories.add(lcat.strip())
        for item in lot.get("items") or []:
            if isinstance(item, dict):
                for cat in item.get("categories") or []:
                    if isinstance(cat, dict):
                        _add_unique(categories, seen_categories, cat.get("code"))
        for ddl in lot.get("deadlines") or []:
            if isinstance(ddl, dict) and ddl.get("type") == "bid_submission":
                at = _instant_dt(ddl.get("at"))
                if at is not None and not _is_inverted_deadline(at, eff_published_at) and (bid_submission_at is None or at < bid_submission_at):
                    bid_submission_at = at
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            if (
                (br.get("stage") == "award" and br.get("is_winner") is not False and br.get("result_kind") != "framework_shortlist")
                or br.get("is_winner") is True
            ):
                _collect_bid_result_orgs(br, winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)

    # Contract notices also carry an explicit awarded supplier.
    contract = fact.get("contract")
    if isinstance(contract, dict) and fact.get("notice_type") == "contract":
        _collect_org(contract.get("supplier"), winner_names, seen_winner_names, winner_usccs, seen_winner_usccs)

    title = _text_value(fact.get("title")) or ""
    categories = _filter_blocked_categories(categories, title)
    raw_proc_cat = fact.get("procurement_category")
    if not (isinstance(raw_proc_cat, str) and raw_proc_cat.strip()) and len(lot_proc_categories) == 1:
        raw_proc_cat = next(iter(lot_proc_categories))
    norm_proc_cat = _normalize_procurement_category(raw_proc_cat, title, categories)

    return {
        "fact_id": fact["id"],
        "current_version": int(fact["version"]),
        "source_id": source_id,
        "notice_type": fact["notice_type"],
        "trading_system": fact.get("trading_system"),
        "method": fact.get("method"),
        "procurement_category": norm_proc_cat,
        "title": title,
        "project_code": _safe_project_code(fact.get("project_code")),
        "project_id": fact.get("project_id"),
        "project_stage": derive_fallback_project_stage(fact) or None,
        "buyer_name": _safe_buyer_name(buyer),
        "buyer_uscc": buyer.get("uscc") if isinstance(buyer.get("uscc"), str) else None,
        "winner_names": winner_names,
        "winner_usccs": winner_usccs,
        "categories": categories,
        "region_code": effective_region_code(fact, source_id=source_id),
        "budget_cny": _derive_budget_cny(fact),
        "award_amount_cny": _derive_award_amount_cny(fact),
        "candidate_rank1_amount_cny": derive_candidate_rank1_amount_cny(fact),
        "published_at": eff_published_at,
        "published_at_source": published_at_source,
        "published_at_estimated": published_at_estimated,
        "first_observed_at": eff_first_obs,
        "bid_submission_at": bid_submission_at,
        "observed_at": observed_at,
        "recorded_at": recorded_at,
    }
