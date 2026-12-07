package main

import (
	"fmt"
	"math"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

const (
	normMaxPublicAmountCNY   = 50_000_000_000.0
	normMaxPublicFilterItems = 32
	normMaxPublicCursor      = 16384
)

var macroRegionProvinces = map[string][]string{
	"华东":     {"310000", "320000", "330000", "340000", "350000", "360000", "370000"},
	"华东地区":   {"310000", "320000", "330000", "340000", "350000", "360000", "370000"},
	"华中":     {"410000", "420000", "430000"},
	"华中地区":   {"410000", "420000", "430000"},
	"华南":     {"440000", "450000", "460000"},
	"华南地区":   {"440000", "450000", "460000"},
	"华北":     {"110000", "120000", "130000", "140000", "150000"},
	"华北地区":   {"110000", "120000", "130000", "140000", "150000"},
	"西南":     {"500000", "510000", "520000", "530000", "540000"},
	"西南地区":   {"500000", "510000", "520000", "530000", "540000"},
	"西北":     {"610000", "620000", "630000", "640000", "650000"},
	"西北地区":   {"610000", "620000", "630000", "640000", "650000"},
	"东北":     {"210000", "220000", "230000"},
	"东北地区":   {"210000", "220000", "230000"},
	"长三角":    {"310000", "320000", "330000", "340000"},
	"长三角地区":  {"310000", "320000", "330000", "340000"},
	"珠三角":    {"440000"},
	"大湾区":    {"440000"},
	"粤港澳大湾区": {"440000"},
	"京津冀":    {"110000", "120000", "130000"},
	"成渝":     {"500000", "510000"},
	"成渝地区":   {"500000", "510000"},
}

var regionNameToCode = map[string]string{
	// 31 provincial-level divisions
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
	// Anhui cities
	"合肥市": "340100", "合肥": "340100", "芜湖市": "340200", "芜湖": "340200",
	"蚌埠市": "340300", "蚌埠": "340300", "淮南市": "340400", "淮南": "340400",
	"马鞍山市": "340500", "马鞍山": "340500", "淮北市": "340600", "淮北": "340600",
	"铜陵市": "340700", "铜陵": "340700", "安庆市": "340800", "安庆": "340800",
	"黄山市": "341000", "黄山": "341000", "滁州市": "341100", "滁州": "341100",
	"阜阳市": "341200", "阜阳": "341200", "宿州市": "341300", "宿州": "341300",
	"六安市": "341500", "六安": "341500", "亳州市": "341600", "亳州": "341600",
	"池州市": "341700", "池州": "341700", "宣城市": "341800", "宣城": "341800",
	// Jiangsu cities
	"南京市": "320100", "南京": "320100", "无锡市": "320200", "无锡": "320200",
	"徐州市": "320300", "徐州": "320300", "常州市": "320400", "常州": "320400",
	"苏州市": "320500", "苏州": "320500", "南通市": "320600", "南通": "320600",
	"连云港市": "320700", "连云港": "320700", "淮安市": "320800", "淮安": "320800",
	"盐城市": "320900", "盐城": "320900", "扬州市": "321000", "扬州": "321000",
	"镇江市": "321100", "镇江": "321100", "泰州市": "321200", "泰州": "321200",
	"宿迁市": "321300", "宿迁": "321300",
	// Sichuan, Hubei, Hunan, Henan, Shaanxi, Shanxi
	"成都市": "510100", "成都": "510100", "泸州市": "510500", "泸州": "510500",
	"德阳市": "510600", "德阳": "510600", "绵阳市": "510700", "绵阳": "510700",
	"南充市": "511300", "南充": "511300", "宜宾市": "511500", "宜宾": "511500",
	"武汉市": "420100", "武汉": "420100", "宜昌市": "420500", "宜昌": "420500",
	"襄阳市": "420600", "襄阳": "420600", "长沙市": "430100", "长沙": "430100",
	"株洲市": "430200", "株洲": "430200", "湘潭市": "430300", "湘潭": "430300",
	"衡阳市": "430400", "衡阳": "430400", "岳阳市": "430600", "岳阳": "430600",
	"郑州市": "410100", "郑州": "410100", "洛阳市": "410300", "洛阳": "410300",
	"西安市": "610100", "西安": "610100", "宝鸡市": "610300", "宝鸡": "610300",
	"咸阳市": "610400", "咸阳": "610400", "太原市": "140100", "太原": "140100",
	"大同市": "140200", "大同": "140200",
	// Jiangxi
	"南昌市": "360100", "南昌": "360100", "景德镇市": "360200", "景德镇": "360200",
	"萍乡市": "360300", "萍乡": "360300", "九江市": "360400", "九江": "360400",
	"新余市": "360500", "新余": "360500", "鹰潭市": "360600", "鹰潭": "360600",
	"赣州市": "360700", "赣州": "360700", "吉安市": "360800", "吉安": "360800",
	"宜春市": "360900", "宜春": "360900", "抚州市": "361000", "抚州": "361000",
	"上饶市": "361100", "上饶": "361100",
	// Guangdong, Zhejiang, Shandong, Fujian & capitals
	"广州市": "440100", "广州": "440100", "深圳市": "440300", "深圳": "440300",
	"珠海市": "440400", "珠海": "440400", "佛山市": "440600", "佛山": "440600",
	"湛江市": "440800", "湛江": "440800", "惠州市": "441300", "惠州": "441300",
	"东莞市": "441900", "东莞": "441900", "杭州市": "330100", "杭州": "330100",
	"宁波市": "330200", "宁波": "330200", "温州市": "330300", "温州": "330300",
	"嘉兴市": "330400", "嘉兴": "330400", "绍兴市": "330600", "绍兴": "330600",
	"金华市": "330700", "金华": "330700", "衢州市": "330800", "衢州": "330800",
	"济南市": "370100", "济南": "370100", "青岛市": "370200", "青岛": "370200",
	"烟台市": "370600", "烟台": "370600", "潍坊市": "370700", "潍坊": "370700",
	"福州市": "350100", "福州": "350100", "厦门市": "350200", "厦门": "350200",
	"泉州市": "350500", "泉州": "350500", "昆明市": "530100", "昆明": "530100",
	"贵阳市": "520100", "贵阳": "520100", "南宁市": "450100", "南宁": "450100",
	"海口市": "460100", "海口": "460100", "沈阳市": "210100", "沈阳": "210100",
	"大连市": "210200", "大连": "210200", "长春市": "220100", "长春": "220100",
	"哈尔滨市": "230100", "哈尔滨": "230100", "石家庄市": "130100", "石家庄": "130100",
	"唐山市": "130200", "唐山": "130200", "保定市": "130600", "保定": "130600",
	"呼和浩特市": "150100", "呼和浩特": "150100", "兰州市": "620100", "兰州": "620100",
	"银川市": "640100", "银川": "640100", "西宁市": "630100", "西宁": "630100",
	"乌鲁木齐市": "650100", "乌鲁木齐": "650100", "拉萨市": "540100", "拉萨": "540100",
	"万州区": "500101", "万州": "500101",
	// Additional prefecture-level cities, autonomous prefectures & counties matched in business intel
	"内江市": "511000", "内江": "511000", "乐山市": "511100", "乐山": "511100",
	"眉山市": "511400", "眉山": "511400", "广安市": "511600", "广安": "511600",
	"达州市": "511700", "达州": "511700", "自贡市": "510300", "自贡": "510300",
	"攀枝花市": "510400", "攀枝花": "510400", "遂宁市": "510900", "遂宁": "510900",
	"广元市": "510800", "广元": "510800", "资阳市": "512000", "资阳": "512000",
	"凉山彝族自治州": "513400", "金堂县": "510121",
	"江门市": "440700", "江门": "440700", "韶关市": "440200", "韶关": "440200",
	"中山市": "442000", "中山": "442000", "汕头市": "440500", "汕头": "440500",
	"茂名市": "440900", "茂名": "440900", "化州市": "440982",
	"肇庆市": "441200", "肇庆": "441200", "梅州市": "441400", "梅州": "441400",
	"清远市": "441800", "清远": "441800", "揭阳市": "445200", "揭阳": "445200",
	"湘西土家族苗族自治州": "433100", "永顺县": "433127",
	"邵阳市": "430500", "邵阳": "430500", "城步苗族自治县": "430529",
	"常德市": "430700", "常德": "430700", "益阳市": "430900", "益阳": "430900",
	"郴州市": "431000", "郴州": "431000", "永州市": "431100", "永州": "431100",
	"怀化市": "431200", "怀化": "431200", "娄底市": "431300", "娄底": "431300",
	"开封市": "410200", "开封": "410200", "焦作市": "410800", "焦作": "410800",
	"新乡市": "410700", "新乡": "410700", "安阳市": "410500", "安阳": "410500",
	"平顶山市": "410400", "平顶山": "410400", "许昌市": "411000", "许昌": "411000",
	"南阳市": "411300", "南阳": "411300", "商丘市": "411400", "商丘": "411400",
	"信阳市": "411500", "信阳": "411500", "周口市": "411600", "周口": "411600",
	"驻马店市": "411700", "驻马店": "411700", "濮阳市": "410900", "濮阳": "410900",
	"漯河市": "411100", "漯河": "411100", "三门峡市": "411200", "三门峡": "411200",
	"鹤壁市": "410600", "鹤壁": "410600",
	"长治市": "140400", "长治": "140400", "营口市": "210800", "营口": "210800",
	"潜山市": "340882", "庐江县": "340124", "柯桥区": "330603",
	"湖州市": "330500", "湖州": "330500", "舟山市": "330900", "舟山": "330900",
	"台州市": "331000", "台州": "331000", "丽水市": "331100", "丽水": "331100",
	"荆州市": "421000", "荆州": "421000", "黄冈市": "421100", "黄冈": "421100",
	"孝感市": "420900", "孝感": "420900", "十堰市": "420300", "十堰": "420300",
	"黄石市": "420200", "黄石": "420200", "荆门市": "420800", "荆门": "420800",
	"咸宁市": "421200", "咸宁": "421200", "随州市": "421300", "随州": "421300",
	"恩施土家族苗族自治州": "422800",
	"遵义市":        "520300", "遵义": "520300", "安顺市": "520400", "安顺": "520400",
	"毕节市": "520500", "毕节": "520500", "铜仁市": "520600", "铜仁": "520600",
	// Remaining nationwide prefectures, leagues, autonomous prefectures & XPCC cities
	"呼伦贝尔市": "150700", "呼伦贝尔": "150700", "赤峰市": "150400", "赤峰": "150400",
	"包头市": "150200", "包头": "150200", "乌海市": "150300", "乌海": "150300",
	"通辽市": "150500", "通辽": "150500", "鄂尔多斯市": "150600", "鄂尔多斯": "150600",
	"巴彦淖尔市": "150800", "巴彦淖尔": "150800", "乌兰察布市": "150900", "乌兰察布": "150900",
	"兴安盟": "152200", "锡林郭勒盟": "152500", "阿拉善盟": "152900",
	"吐鲁番市": "650400", "吐鲁番": "650400", "克拉玛依市": "650200", "克拉玛依": "650200",
	"哈密市": "650500", "哈密": "650500", "昌吉回族自治州": "652300", "昌吉州": "652300",
	"博尔塔拉蒙古自治州": "652700", "博州": "652700", "巴音郭楞蒙古自治州": "652800", "巴州": "652800",
	"阿克苏地区": "652900", "阿克苏": "652900", "克孜勒苏柯尔克孜自治州": "653000",
	"喀什地区": "653100", "喀什": "653100", "和田地区": "653200", "和田": "653200",
	"伊犁哈萨克自治州": "654000", "伊犁州": "654000", "伊犁": "654000",
	"塔城地区": "654200", "阿勒泰地区": "654300", "阿勒泰": "654300",
	"石河子市": "659001", "石河子": "659001", "阿拉尔市": "659002", "阿拉尔": "659002",
	"图木舒克市": "659003", "图木舒克": "659003", "五家渠市": "659004", "五家渠": "659004",
	"北屯市": "659005", "北屯": "659005", "铁门关市": "659006", "铁门关": "659006",
	"双河市": "659007", "双河": "659007", "可克达拉市": "659008", "可克达拉": "659008",
	"昆玉市": "659009", "昆玉": "659009", "胡杨河市": "659010", "胡杨河": "659010",
	"新星市": "659011", "白杨市": "659012",
	"秦皇岛市": "130300", "秦皇岛": "130300", "邯郸市": "130400", "邯郸": "130400",
	"邢台市": "130500", "邢台": "130500", "张家口市": "130700", "张家口": "130700",
	"承德市": "130800", "承德": "130800", "沧州市": "130900", "沧州": "130900",
	"廊坊市": "131000", "廊坊": "131000", "衡水市": "131100", "衡水": "131100",
	"阳泉市": "140300", "阳泉": "140300", "晋城市": "140500", "晋城": "140500",
	"朔州市": "140600", "朔州": "140600", "晋中市": "140700", "晋中": "140700",
	"运城市": "140800", "运城": "140800", "忻州市": "140900", "忻州": "140900",
	"临汾市": "141000", "临汾": "141000", "吕梁市": "141100", "吕梁": "141100",
	"鞍山市": "210300", "鞍山": "210300", "抚顺市": "210400", "抚顺": "210400",
	"本溪市": "210500", "本溪": "210500", "丹东市": "210600", "丹东": "210600",
	"锦州市": "210700", "锦州": "210700", "阜新市": "210900", "阜新": "210900",
	"辽阳市": "211000", "辽阳": "211000", "盘锦市": "211100", "盘锦": "211100",
	"铁岭市": "211200", "铁岭": "211200", "朝阳市": "211300", "朝阳": "211300",
	"葫芦岛市": "211400", "葫芦岛": "211400",
	"吉林市": "220200", "四平市": "220300", "四平": "220300", "辽源市": "220400", "辽源": "220400",
	"通化市": "220500", "通化": "220500", "白山市": "220600", "白山": "220600",
	"松原市": "220700", "松原": "220700", "白城市": "220800", "白城": "220800",
	"延边朝鲜族自治州": "222400", "延边州": "222400",
	"齐齐哈尔市": "230200", "齐齐哈尔": "230200", "鸡西市": "230300", "鸡西": "230300",
	"鹤岗市": "230400", "鹤岗": "230400", "双鸭山市": "230500", "双鸭山": "230500",
	"大庆市": "230600", "大庆": "230600", "伊春市": "230700",
	"佳木斯市": "230800", "佳木斯": "230800", "七台河市": "230900", "七台河": "230900",
	"牡丹江市": "231000", "牡丹江": "231000", "黑河市": "231100", "黑河": "231100",
	"绥化市": "231200", "绥化": "231200", "大兴安岭地区": "232700",
	"莆田市": "350300", "莆田": "350300", "三明市": "350400", "三明": "350400",
	"漳州市": "350600", "漳州": "350600", "南平市": "350700", "南平": "350700",
	"龙岩市": "350800", "龙岩": "350800", "宁德市": "350900", "宁德": "350900",
	"淄博市": "370300", "淄博": "370300", "枣庄市": "370400", "枣庄": "370400",
	"东营市": "370500", "东营": "370500", "济宁市": "370800", "济宁": "370800",
	"泰安市": "370900", "泰安": "370900", "威海市": "371000", "威海": "371000",
	"日照市": "371100", "日照": "371100", "临沂市": "371300", "临沂": "371300",
	"德州市": "371400", "德州": "371400", "聊城市": "371500", "聊城": "371500",
	"滨州市": "371600", "滨州": "371600", "菏泽市": "371700", "菏泽": "371700",
	"济源市": "419001", "济源": "419001",
	"鄂州市": "420700", "鄂州": "420700", "仙桃市": "429004", "仙桃": "429004",
	"潜江市": "429005", "潜江": "429005", "天门市": "429006", "天门": "429006",
	"神农架林区": "429021",
	"张家界市":  "430800", "张家界": "430800",
	"汕尾市": "441500", "汕尾": "441500", "河源市": "441600", "河源": "441600",
	"阳江市": "441700", "阳江": "441700", "潮州市": "445100", "潮州": "445100",
	"云浮市": "445300", "云浮": "445300",
	"柳州市": "450200", "柳州": "450200", "桂林市": "450300", "桂林": "450300",
	"梧州市": "450400", "梧州": "450400", "北海市": "450500", "北海": "450500",
	"防城港市": "450600", "防城港": "450600", "钦州市": "450700", "钦州": "450700",
	"贵港市": "450800", "贵港": "450800", "玉林市": "450900", "玉林": "450900",
	"百色市": "451000", "百色": "451000", "贺州市": "451100", "贺州": "451100",
	"河池市": "451200", "河池": "451200", "来宾市": "451300", "来宾": "451300",
	"崇左市": "451400", "崇左": "451400",
	"三亚市": "460200", "三亚": "460200", "三沙市": "460300", "儋州市": "460400", "儋州": "460400",
	"雅安市": "511800", "雅安": "511800", "巴中市": "511900", "巴中": "511900",
	"阿坝藏族羌族自治州": "513200", "阿坝州": "513200", "甘孜藏族自治州": "513300", "甘孜州": "513300",
	"六盘水市": "520200", "六盘水": "520200", "黔西南布依族苗族自治州": "522300",
	"黔东南苗族侗族自治州": "522600", "黔南布依族苗族自治州": "522700",
	"曲靖市": "530300", "曲靖": "530300", "玉溪市": "530400", "玉溪": "530400",
	"保山市": "530500", "保山": "530500", "昭通市": "530600", "昭通": "530600",
	"丽江市": "530700", "丽江": "530700", "普洱市": "530800", "普洱": "530800",
	"临沧市": "530900", "临沧": "530900", "楚雄彝族自治州": "532300",
	"红河哈尼族彝族自治州": "532500", "文山壮族苗族自治州": "532600", "西双版纳傣族自治州": "532800",
	"大理白族自治州": "532900", "德宏傣族景颇族自治州": "533100", "怒江傈僳族自治州": "533300",
	"迪庆藏族自治州": "533400",
	"日喀则市":    "540200", "日喀则": "540200", "昌都市": "540300", "昌都": "540300",
	"林芝市": "540400", "林芝": "540400", "山南市": "540500", "山南": "540500",
	"那曲市": "540600", "那曲": "540600", "阿里地区": "542500",
	"铜川市": "610200", "铜川": "610200", "渭南市": "610500", "渭南": "610500",
	"延安市": "610600", "延安": "610600", "汉中市": "610700", "汉中": "610700",
	"榆林市": "610800", "榆林": "610800", "安康市": "610900", "安康": "610900",
	"商洛市": "611000", "商洛": "611000",
	"嘉峪关市": "620200", "嘉峪关": "620200", "金昌市": "620300", "金昌": "620300",
	"白银市": "620400", "白银": "620400", "天水市": "620500", "天水": "620500",
	"武威市": "620600", "武威": "620600", "张掖市": "620700", "张掖": "620700",
	"平凉市": "620800", "平凉": "620800", "酒泉市": "620900", "酒泉": "620900",
	"庆阳市": "621000", "庆阳": "621000", "定西市": "621100", "定西": "621100",
	"陇南市": "621200", "陇南": "621200", "临夏回族自治州": "622900", "甘南藏族自治州": "623000",
	"海东市": "630200", "海东": "630200", "海北藏族自治州": "632200", "黄南藏族自治州": "632300",
	"海南藏族自治州": "632500", "果洛藏族自治州": "632600", "玉树藏族自治州": "632700",
	"海西蒙古族藏族自治州": "632800",
	"石嘴山市":       "640200", "石嘴山": "640200", "吴忠市": "640300", "吴忠": "640300",
	"固原市": "640400", "固原": "640400", "中卫市": "640500", "中卫": "640500",
	// High-frequency counties & districts from ES / Round 4
	"昆山市": "320583", "昆山": "320583", "太仓市": "320585", "太仓": "320585",
	"常熟市": "320581", "常熟": "320581", "张家港市": "320582", "张家港": "320582",
	"江阴市": "320281", "江阴": "320281", "宜兴市": "320282", "宜兴": "320282",
	"武进区": "320412",
	"包河区": "340111", "蜀山区": "340104", "庐阳区": "340103", "瑶海区": "340102",
	"肥东县": "340122", "肥东": "340122", "肥西县": "340123", "肥西": "340123",
	"长丰县": "340121", "长丰": "340121", "巢湖市": "340181", "巢湖": "340181",
	"郎溪县": "341821", "郎溪": "341821", "广德市": "341882", "广德": "341882",
	"宁国市": "341881", "宁国": "341881", "无为市": "340281", "无为": "340281",
	"濉溪县": "340621", "濉溪": "340621", "砀山县": "341321", "砀山": "341321",
	"天长市": "341181", "天长": "341181", "桐城市": "340881", "桐城": "340881",
	"义乌市": "330782", "义乌": "330782", "慈溪市": "330282", "慈溪": "330282",
	"余姚市": "330281", "余姚": "330281", "诸暨市": "330681", "诸暨": "330681",
	"江山市": "330881", "江山": "330881",
	"雨湖区": "430302", "衡阳县": "430421", "浏阳市": "430181", "浏阳": "430181",
	"宁乡市": "430182", "宁乡": "430182",
	"五通桥区": "511112", "井研县": "511124", "彭州市": "510182", "彭州": "510182",
	"都江堰市": "510181", "都江堰": "510181", "江油市": "510781", "江油": "510781",
	"北川羌族自治县": "510726", "北川县": "510726", "北川": "510726",
	"托克逊县": "650422", "托克逊": "650422", "鄯善县": "650421", "鄯善": "650421",
	"镇赉县": "220821", "镇赉": "220821",
	"湖口县": "360429", "万安县": "360828", "南城县": "361021", "乐安县": "361025", "玉山县": "361123", "民丰县": "653227",
}

var codeToRegionName = func() map[string]string {
	m := map[string]string{
		"110000": "北京市", "120000": "天津市", "310000": "上海市", "500000": "重庆市",
		"500100": "重庆市", "500101": "重庆市万州区",
		"230700": "伊春市", "360900": "宜春市", "659000": "新疆直辖县级行政区划",
		"320281": "江阴市", "320581": "常熟市",
		"320582": "张家港市", "320583": "昆山市", "320585": "太仓市",
		"360429": "湖口县", "360828": "万安县", "361021": "南城县", "361025": "乐安县", "361123": "玉山县",
		"510726": "北川羌族自治县", "659010": "胡杨河市", "653227": "民丰县",
	}
	for name, code := range regionNameToCode {
		cur, exists := m[code]
		if !exists || (strings.HasSuffix(name, "市") || strings.HasSuffix(name, "省") || strings.HasSuffix(name, "自治区") || strings.HasSuffix(name, "自治州") || strings.HasSuffix(name, "县") || strings.HasSuffix(name, "盟") || strings.HasSuffix(name, "地区")) && len(name) >= len(cur) {
			m[code] = name
		}
	}
	return m
}()

func regionCodeToName(code string) string {
	trimmed := strings.TrimSpace(code)
	if trimmed == "" {
		return ""
	}
	if name, ok := codeToRegionName[trimmed]; ok {
		return name
	}
	if len(trimmed) == 6 {
		if name, ok := codeToRegionName[trimmed[:4]+"00"]; ok {
			return name
		}
		if name, ok := codeToRegionName[trimmed[:2]+"0000"]; ok {
			return name
		}
	}
	return ""
}

var noticeTypeAliases = map[string]string{
	"采购意向": "intent", "采购意向公开": "intent", "意向": "intent", "意向公开": "intent",
	"招标计划": "plan", "采购计划": "plan", "计划": "plan",
	"资格预审": "prequalification", "资审": "prequalification", "资格预审公告": "prequalification",
	"招标": "tender", "招标公告": "tender", "公开招标公告": "tender", "采购公告": "tender",
	"竞争性谈判": "negotiation", "谈判公告": "negotiation", "谈判": "negotiation",
	"竞争性磋商": "consultation", "磋商公告": "consultation", "磋商": "consultation",
	"询价": "inquiry", "询价公告": "inquiry",
	"单一来源": "single_source", "单一来源公示": "single_source", "单一来源采购": "single_source",
	"框架协议": "framework", "框架协议征集": "framework", "框架征集": "framework",
	"更正": "amendment", "更正公告": "amendment", "变更": "amendment", "变更公告": "amendment", "延期": "amendment", "延期公告": "amendment",
	"澄清": "clarification", "澄清公告": "clarification", "答疑": "clarification", "补遗": "clarification",
	"终止": "termination", "终止公告": "termination", "中止": "termination", "取消": "termination",
	"候选人": "candidate", "中标候选人": "candidate", "中标候选人公示": "candidate", "候选人公示": "candidate",
	"中标": "award", "中标公告": "award", "中标结果": "award", "中标结果公告": "award", "成交": "award", "成交公告": "award", "成交结果": "award", "结果公告": "award",
	"流标": "failure", "废标": "failure", "流标公告": "failure", "废标公告": "failure", "采购失败": "failure",
	"合同": "contract", "合同公告": "contract", "合同公示": "contract",
	"验收": "acceptance", "验收公告": "acceptance", "履约验收": "acceptance",
	"最高限价": "price_limit", "控制价": "price_limit", "最高限价公告": "price_limit",
	"供应商征集": "supplier_enrollment", "名录征集": "supplier_enrollment",
}

var procurementCategoryAliases = map[string]string{
	"货物": "goods", "货物类": "goods", "设备": "goods", "物资": "goods",
	"工程": "works", "工程类": "works", "施工": "works",
	"服务": "services", "服务类": "services",
}

var subjectCategoryAliases = map[string]string{
	"房屋建筑": "construction_engineering", "房建": "construction_engineering", "建筑工程": "construction_engineering", "房建工程": "construction_engineering", "装修装饰": "construction_engineering",
	"市政工程": "municipal_infrastructure", "市政基础设施": "municipal_infrastructure", "市政": "municipal_infrastructure", "道路桥梁": "municipal_infrastructure", "管网": "municipal_infrastructure",
	"水利工程": "water_conservancy_agriculture", "水利": "water_conservancy_agriculture", "农林牧渔": "water_conservancy_agriculture", "农业水利": "water_conservancy_agriculture",
	"电力": "electrical_power", "电力工程": "electrical_power", "电气": "electrical_power", "电网": "electrical_power", "光伏": "electrical_power",
	"勘察设计": "consulting_design", "咨询设计": "consulting_design", "工程监理": "consulting_design", "招标代理": "consulting_design", "造价审计": "consulting_design",
	"物业管理": "property_service", "物业服务": "property_service", "保洁绿化": "property_service", "物业": "property_service",
	"环保": "environmental_protection", "环卫": "environmental_protection", "生态治理": "environmental_protection", "污水处理": "environmental_protection", "环保水务": "environmental_protection",
	"交通运输": "transport_logistics", "物流": "transport_logistics", "轨道交通": "transport_logistics", "快递运输": "transport_logistics",
	"金融": "financial_legal_admin", "保险": "financial_legal_admin", "法律": "financial_legal_admin", "审计": "financial_legal_admin", "财务": "financial_legal_admin",
	"信息化": "it_software", "软件": "it_software", "软件开发": "it_software", "信息系统": "it_software", "云计算": "it_software", "大数据": "it_software", "it": "it_software", "网络": "it_software",
	"安防": "security_weak_current", "弱电": "security_weak_current", "智能化": "security_weak_current", "智慧安防": "security_weak_current", "系统集成": "security_weak_current", "安防运维": "security_weak_current", "安防弱电": "security_weak_current",
	"IT运维": "it_software", "信息系统运维": "it_software", "系统运维": "it_software",
	"医疗": "medical_equipment", "医疗设备": "medical_equipment", "医疗器械": "medical_equipment", "医用耗材": "medical_equipment", "药品": "medical_equipment", "医疗卫生": "medical_equipment", "医疗设备器械": "medical_equipment",
	"工业设备": "industrial_equipment", "机械设备": "industrial_equipment", "通用设备": "industrial_equipment", "机电设备": "industrial_equipment", "特种设备": "industrial_equipment",
	"教育": "education_research", "科研": "education_research", "教学设备": "education_research", "实验室": "education_research", "科研仪器": "education_research",
	"建材": "building_materials", "建筑材料": "building_materials", "材料采购": "building_materials",
	"办公设备": "office_supplies", "办公用品": "office_supplies", "家具": "office_supplies",
	"食堂": "food_catering", "食材": "food_catering", "餐饮": "food_catering", "食品": "food_catering",
	"车辆": "vehicles_fuel", "汽车": "vehicles_fuel", "公务用车": "vehicles_fuel", "燃油": "vehicles_fuel", "加油": "vehicles_fuel",
}

var methodAliases = map[string]string{
	"public_tender":            "open_tender",
	"public_bidding":           "open_tender",
	"open_bidding":             "open_tender",
	"公开招标":                     "open_tender",
	"邀请招标":                     "invited_tender",
	"竞争性谈判":                    "negotiation",
	"competitive_negotiation":  "negotiation",
	"竞争性磋商":                    "consultation",
	"competitive_consultation": "consultation",
	"询价":                       "inquiry",
	"单一来源":                     "single_source",
	"框架协议":                     "framework",
	"比选":                       "comparison", "公开比选": "comparison",
	"直接采购": "direct",
	"电商采购": "e_mall", "电子卖场": "e_mall", "网上超市": "e_mall",
	"公开遴选": "selection", "遴选": "selection",
	"其他": "other",
}

var tradingSystemAliases = map[string]string{
	"政府采购": "government_procurement", "政采": "government_procurement",
	"工程招标": "construction_bidding", "工程建设": "construction_bidding", "建设工程": "construction_bidding", "工程建设项目": "construction_bidding",
	"国企采购": "soe_procurement", "国企自主采购": "soe_procurement", "国企招采": "soe_procurement", "企业采购": "soe_procurement",
}

var evaluationMethodAliases = map[string]string{
	"综合评分法": "comprehensive_scoring", "综合评分": "comprehensive_scoring", "综合评估法": "comprehensive_scoring",
	"最低评标价法": "lowest_price", "最低价法": "lowest_price", "最低评标价": "lowest_price",
	"其他评标法": "other", "其他": "other",
}

var projectStageAliases = map[string]string{
	"意向": "intent", "意向公开": "intent", "采购意向": "intent",
	"招标中": "announced", "公告中": "announced", "已发布": "announced", "已公告": "announced", "已公告/招标中": "announced",
	"已更正": "amended", "更正": "amended", "已变更": "amended", "已更正/澄清": "amended",
	"评标中": "evaluating", "评审中": "evaluating",
	"候选人": "candidate_published", "候选人公示": "candidate_published", "中标候选人": "candidate_published", "候选人公示中": "candidate_published",
	"已中标": "awarded", "中标": "awarded", "已成交": "awarded", "成交": "awarded", "已中标/成交": "awarded",
	"流标": "failed", "废标": "failed", "已流标": "failed", "流标/废标": "failed",
	"已终止": "terminated", "终止": "terminated",
	"已签合同": "contracted", "已签约": "contracted", "合同已签": "contracted",
	"已验收": "accepted", "验收通过": "accepted",
	"入围": "shortlisted", "已入围": "shortlisted", "框架入围": "shortlisted",
	"验收未通过": "acceptance_failed", "验收不合格": "acceptance_failed",
	"部分验收": "partially_accepted",
	"待验收":  "acceptance_pending",
}

var projectIDPattern = regexp.MustCompile(`^pp_[0-9A-HJKMNP-TV-Z]{26}$`)

var multiMethodAliases = map[string][]string{
	"询比":   {"inquiry", "comparison"},
	"询比采购": {"inquiry", "comparison"},
	"公开询比": {"inquiry", "comparison"},
	"邀请询比": {"inquiry", "comparison"},
}

func normalizeMethodsSlice(single string, list []string) (string, []string, string) {
	trimmedSingle := strings.TrimSpace(single)
	expandedSingle, isMultiSingle := multiMethodAliases[trimmedSingle]
	normSingle := single
	if !isMultiSingle {
		normSingle = mapScalarAlias(single, methodAliases)
	}
	if len(list) == 0 {
		if isMultiSingle {
			return "", append([]string(nil), expandedSingle...), ""
		}
		return normSingle, nil, ""
	}
	seen := make(map[string]bool, len(list)+2)
	out := make([]string, 0, len(list)+2)
	hasEmptyItem := false
	appendUnique := func(v string) {
		if v == "" {
			hasEmptyItem = true
			out = append(out, "")
			return
		}
		if !seen[v] {
			seen[v] = true
			out = append(out, v)
		}
	}
	for _, raw := range list {
		trimmed := strings.TrimSpace(raw)
		if expanded, ok := multiMethodAliases[trimmed]; ok {
			for _, m := range expanded {
				appendUnique(m)
			}
			continue
		}
		appendUnique(mapScalarAlias(raw, methodAliases))
	}
	if isMultiSingle {
		if hasEmptyItem {
			return "", out, ""
		}
		allowed := make(map[string]bool, len(expandedSingle))
		for _, m := range expandedSingle {
			allowed[m] = true
		}
		intersected := make([]string, 0, len(out))
		for _, m := range out {
			if allowed[m] {
				intersected = append(intersected, m)
			}
		}
		if len(intersected) == 0 {
			return "", nil, fmt.Sprintf("query.method (%q) 与 query.methods 采购方式无交集", trimmedSingle)
		}
		return "", intersected, ""
	}
	return normSingle, out, ""
}

func mapScalarAlias(value string, aliases map[string]string) string {
	trimmed := strings.TrimSpace(value)
	if trimmed == "" {
		return ""
	}
	if canonical, ok := aliases[trimmed]; ok {
		return canonical
	}
	if canonical, ok := aliases[strings.ToLower(trimmed)]; ok {
		return canonical
	}
	return trimmed
}

func mapSliceAliases(values []string, aliases map[string]string) []string {
	if len(values) == 0 {
		return nil
	}
	seen := make(map[string]bool, len(values))
	out := make([]string, 0, len(values))
	for _, v := range values {
		mapped := mapScalarAlias(v, aliases)
		// Keep empty strings so validatePublicSearchRequestDetail rejects [""] / ["  "] with 400.
		if mapped == "" {
			out = append(out, "")
			continue
		}
		if !seen[mapped] {
			seen[mapped] = true
			out = append(out, mapped)
		}
	}
	return out
}

func normalizeRegionsSlice(single string, list []string) (string, []string, string) {
	normSingle := strings.TrimSpace(single)
	macroExpanded, singleIsMacro := macroRegionProvinces[normSingle]
	if !singleIsMacro && normSingle != "" {
		if code, ok := regionNameToCode[normSingle]; ok {
			normSingle = code
		}
	}

	seen := make(map[string]bool, len(list)+7)
	normList := make([]string, 0, len(list))
	hasEmptyItem := false
	appendUnique := func(code string) {
		if code == "" {
			return
		}
		if !seen[code] {
			seen[code] = true
			normList = append(normList, code)
		}
	}
	for _, item := range list {
		trimmed := strings.TrimSpace(item)
		if trimmed == "" {
			hasEmptyItem = true
			normList = append(normList, "")
			continue
		}
		if expanded, ok := macroRegionProvinces[trimmed]; ok {
			for _, c := range expanded {
				appendUnique(c)
			}
			continue
		}
		if code, ok := regionNameToCode[trimmed]; ok {
			appendUnique(code)
			continue
		}
		appendUnique(trimmed)
	}

	if singleIsMacro {
		if hasEmptyItem {
			return "", normList, ""
		}
		if len(list) == 0 {
			return "", append([]string(nil), macroExpanded...), ""
		}
		// Preserve region AND regions semantics by intersecting list items with macro-region provinces.
		intersected := make([]string, 0, len(normList))
		for _, code := range normList {
			if regionMatchesAny(code, macroExpanded) {
				intersected = append(intersected, code)
			}
		}
		if len(intersected) == 0 {
			return "", nil, fmt.Sprintf("query.region (%q) 与 query.regions 行政区划无交集", normSingle)
		}
		return "", intersected, ""
	}
	if len(list) == 0 {
		return normSingle, nil, ""
	}
	if !hasEmptyItem && normSingle != "" {
		overlap := false
		for _, code := range normList {
			if regionMatches(normSingle, code) || regionMatches(code, normSingle) {
				overlap = true
				break
			}
		}
		if !overlap {
			return "", nil, fmt.Sprintf("query.region (%q) 与 query.regions 行政区划无交集", normSingle)
		}
	}
	return normSingle, normList, ""
}

func singlePluralDisjoint(single string, list []string) bool {
	if single == "" || len(list) == 0 || slices.Contains(list, "") {
		return false
	}
	return !slices.Contains(list, single)
}

func toHalfwidthASCII(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		switch {
		case r >= 0xFF01 && r <= 0xFF5E:
			b.WriteRune(r - 0xFEE0)
		case r == 0x3000:
			b.WriteByte(' ')
		default:
			b.WriteRune(r)
		}
	}
	return b.String()
}

func normalizeKeywordSlice(items []string) []string {
	if len(items) == 0 {
		return nil
	}
	seen := make(map[string]bool, len(items))
	out := make([]string, 0, len(items))
	for _, raw := range items {
		norm := strings.TrimSpace(toHalfwidthASCII(raw))
		if norm == "" {
			out = append(out, "")
			continue
		}
		if !seen[norm] {
			seen[norm] = true
			out = append(out, norm)
		}
	}
	return out
}

// normalizePublicQuery translates friendly Chinese region names, macro-regions, and
// procurement domain enums/aliases into canonical query codes.
func normalizePublicQuery(q searchapi.PublicQuery) (searchapi.PublicQuery, string) {
	q.Identifier = strings.TrimSpace(toHalfwidthASCII(q.Identifier))
	q.Domain = strings.TrimSpace(q.Domain)
	q.KeywordsAny = normalizeKeywordSlice(q.KeywordsAny)
	q.KeywordsAll = normalizeKeywordSlice(q.KeywordsAll)
	q.ExcludeKeywords = normalizeKeywordSlice(q.ExcludeKeywords)
	q.TitleKeywords = normalizeKeywordSlice(q.TitleKeywords)
	var conflictDetail string
	q.Region, q.Regions, conflictDetail = normalizeRegionsSlice(q.Region, q.Regions)
	q.NoticeType = mapScalarAlias(q.NoticeType, noticeTypeAliases)
	q.NoticeTypes = mapSliceAliases(q.NoticeTypes, noticeTypeAliases)
	if conflictDetail == "" && singlePluralDisjoint(q.NoticeType, q.NoticeTypes) {
		conflictDetail = fmt.Sprintf("query.notice_type (%q) 与 query.notice_types 公告类型无交集", q.NoticeType)
	}
	q.ProcurementCategory = mapScalarAlias(q.ProcurementCategory, procurementCategoryAliases)
	q.ProcurementCategories = mapSliceAliases(q.ProcurementCategories, procurementCategoryAliases)
	if conflictDetail == "" && singlePluralDisjoint(q.ProcurementCategory, q.ProcurementCategories) {
		conflictDetail = fmt.Sprintf("query.procurement_category (%q) 与 query.procurement_categories 采购大类无交集", q.ProcurementCategory)
	}
	q.Category = mapScalarAlias(q.Category, subjectCategoryAliases)
	q.Categories = mapSliceAliases(q.Categories, subjectCategoryAliases)
	q.ExcludeCategories = mapSliceAliases(q.ExcludeCategories, subjectCategoryAliases)
	if conflictDetail == "" && q.Category != "" && slices.Contains(q.ExcludeCategories, q.Category) {
		conflictDetail = fmt.Sprintf("query.category (%q) 与 query.exclude_categories 冲突", q.Category)
	}
	if conflictDetail == "" && len(q.Categories) > 0 && len(q.ExcludeCategories) > 0 && !slices.Contains(q.Categories, "") {
		allCatExcluded := true
		for _, cat := range q.Categories {
			if !slices.Contains(q.ExcludeCategories, cat) {
				allCatExcluded = false
				break
			}
		}
		if allCatExcluded {
			conflictDetail = "query.categories 与 query.exclude_categories 品类全部冲突"
		}
	}
	var methodConflict string
	q.Method, q.Methods, methodConflict = normalizeMethodsSlice(q.Method, q.Methods)
	if conflictDetail == "" {
		conflictDetail = methodConflict
	}
	if conflictDetail == "" && singlePluralDisjoint(q.Method, q.Methods) {
		conflictDetail = fmt.Sprintf("query.method (%q) 与 query.methods 采购方式无交集", q.Method)
	}
	q.TradingSystem = mapScalarAlias(q.TradingSystem, tradingSystemAliases)
	q.TradingSystems = mapSliceAliases(q.TradingSystems, tradingSystemAliases)
	if conflictDetail == "" && singlePluralDisjoint(q.TradingSystem, q.TradingSystems) {
		conflictDetail = fmt.Sprintf("query.trading_system (%q) 与 query.trading_systems 交易体系无交集", q.TradingSystem)
	}
	q.EvaluationMethod = mapScalarAlias(q.EvaluationMethod, evaluationMethodAliases)
	q.EvaluationMethods = mapSliceAliases(q.EvaluationMethods, evaluationMethodAliases)
	q.ProjectID = strings.TrimSpace(q.ProjectID)
	q.ProjectStage = mapScalarAlias(q.ProjectStage, projectStageAliases)
	q.ProjectStages = mapSliceAliases(q.ProjectStages, projectStageAliases)
	q.ExcludeProjectStages = mapSliceAliases(q.ExcludeProjectStages, projectStageAliases)
	if conflictDetail == "" && singlePluralDisjoint(q.ProjectStage, q.ProjectStages) {
		conflictDetail = fmt.Sprintf("query.project_stage (%q) 与 query.project_stages 项目阶段无交集", q.ProjectStage)
	}
	if conflictDetail == "" && q.ProjectStage != "" && slices.Contains(q.ExcludeProjectStages, q.ProjectStage) {
		conflictDetail = fmt.Sprintf("query.project_stage (%q) 与 query.exclude_project_stages 冲突", q.ProjectStage)
	}
	if conflictDetail == "" && len(q.ProjectStages) > 0 && len(q.ExcludeProjectStages) > 0 && !slices.Contains(q.ProjectStages, "") {
		allExcluded := true
		for _, stage := range q.ProjectStages {
			if !slices.Contains(q.ExcludeProjectStages, stage) {
				allExcluded = false
				break
			}
		}
		if allExcluded {
			conflictDetail = "query.project_stages 与 query.exclude_project_stages 项目阶段全部冲突"
		}
	}
	q.Tag = strings.TrimSpace(q.Tag)
	q.Tags = mapSliceAliases(q.Tags, nil)
	q.Brand = normalizeBrand(q.Brand)
	return q, conflictDetail
}

func normalizePublicSearchRequest(req searchapi.PublicSearchRequest) (searchapi.PublicSearchRequest, string) {
	q, conflictDetail := normalizePublicQuery(req.Query)
	req.GroupBy = searchapi.PublicGroupBy(strings.TrimSpace(string(req.GroupBy)))
	if req.GroupBy == searchapi.PublicGroupByProject && q.Kind == "" {
		q.Kind = searchapi.PublicNotice
	}
	req.Query = q
	return req, conflictDetail
}

func normalizePublicAnalyticsRequest(req searchapi.PublicAnalyticsRequest) (searchapi.PublicAnalyticsRequest, string) {
	q, conflictDetail := normalizePublicQuery(req.Query)
	if q.Kind == "" {
		q.Kind = searchapi.PublicNotice
	}
	req.Query = q
	req.AmountField = searchapi.PublicAmountField(strings.ToLower(strings.TrimSpace(string(req.AmountField))))
	if req.AmountField == "" {
		req.AmountField = searchapi.PublicAmountEffective
	}
	req.Interval = searchapi.PublicAnalyticsInterval(strings.ToLower(strings.TrimSpace(string(req.Interval))))
	if req.Interval == "" {
		req.Interval = searchapi.PublicIntervalMonth
	}
	req.RankBy = searchapi.PublicAnalyticsRankBy(strings.ToLower(strings.TrimSpace(string(req.RankBy))))
	if req.RankBy == "" {
		req.RankBy = searchapi.PublicRankByCount
	}
	return req, conflictDetail
}

func validatePublicAmountField(name string, v *float64) string {
	if v == nil {
		return ""
	}
	if math.IsNaN(*v) || math.IsInf(*v, 0) || *v < 0 || *v > normMaxPublicAmountCNY {
		return fmt.Sprintf("%s 必须为 0 到 %.0f 之间的有限数值", name, normMaxPublicAmountCNY)
	}
	return ""
}

// validatePublicSearchRequestDetail mirrors search subsystem validation with actionable field-level details.
func validatePublicSearchRequestDetail(req searchapi.PublicSearchRequest) string {
	if req.PageSize < 1 || req.PageSize > 50 {
		return fmt.Sprintf("page_size=%d 超出范围，必须在 1 到 50 之间", req.PageSize)
	}
	if len(req.Cursor) > normMaxPublicCursor {
		return fmt.Sprintf("cursor 长度不能超过 %d 字节", normMaxPublicCursor)
	}
	switch req.Sort {
	case "", searchapi.PublicSortRelevance, searchapi.PublicSortOpportunity, searchapi.PublicSortResearch,
		searchapi.PublicSortUrgent, searchapi.PublicSortHighValue,
		searchapi.PublicSortPublishedDesc, searchapi.PublicSortBudgetDesc, searchapi.PublicSortDeadlineAsc:
	default:
		return fmt.Sprintf("sort=%q 无效，支持: relevance, opportunity, research, urgent, high_value, published_desc, budget_desc, deadline_asc", req.Sort)
	}
	if req.GroupBy != "" && req.GroupBy != searchapi.PublicGroupByProject {
		return fmt.Sprintf("group_by=%q 无效，支持: project", req.GroupBy)
	}
	if req.GroupBy == searchapi.PublicGroupByProject && req.Query.Kind != "" && req.Query.Kind != searchapi.PublicNotice {
		return "group_by=\"project\" 仅支持 query.kind=\"notice\""
	}
	return validatePublicQueryDetail(req.Query)
}

func validatePublicAnalyticsRequestDetail(req searchapi.PublicAnalyticsRequest) string {
	if req.TopN < 1 || req.TopN > 30 {
		return fmt.Sprintf("top_n=%d 超出范围，必须在 1 到 30 之间", req.TopN)
	}
	switch req.AmountField {
	case searchapi.PublicAmountEffective, searchapi.PublicAmountBudget, searchapi.PublicAmountMaxPrice, searchapi.PublicAmountAward:
	default:
		return fmt.Sprintf("amount_field=%q 无效，支持: effective, budget, max_price, award", req.AmountField)
	}
	switch req.Interval {
	case searchapi.PublicIntervalDay, searchapi.PublicIntervalWeek, searchapi.PublicIntervalMonth:
	default:
		return fmt.Sprintf("interval=%q 无效，支持: day, week, month", req.Interval)
	}
	switch req.RankBy {
	case searchapi.PublicRankByCount, searchapi.PublicRankByProjects, searchapi.PublicRankByAmount:
	default:
		return fmt.Sprintf("rank_by=%q 无效，支持: count, projects, amount", req.RankBy)
	}
	if req.Query.Kind != "" && req.Query.Kind != searchapi.PublicNotice {
		return "POST /v1/search/analytics 仅支持 query.kind=\"notice\""
	}
	return validatePublicQueryDetail(req.Query)
}

func validatePublicQueryDetail(q searchapi.PublicQuery) string {
	if q.Kind != "" && q.Kind != searchapi.PublicNotice && q.Kind != searchapi.PublicFact && q.Kind != searchapi.PublicEntity && q.Kind != searchapi.PublicChunk {
		return fmt.Sprintf("query.kind=%q 无效，支持: notice, fact, entity, chunk", q.Kind)
	}
	if q.From != nil && q.Before != nil && !q.From.Before(*q.Before) {
		return "query.from 必须严格早于 query.before"
	}
	if q.DeadlineFrom != nil && q.DeadlineBefore != nil && !q.DeadlineFrom.Before(*q.DeadlineBefore) {
		return "query.deadline_from 必须严格早于 query.deadline_before"
	}
	if q.DocObtainFrom != nil && q.DocObtainBefore != nil && !q.DocObtainFrom.Before(*q.DocObtainBefore) {
		return "query.doc_obtain_from 必须严格早于 query.doc_obtain_before"
	}
	for _, a := range []struct {
		name string
		val  *float64
	}{
		{"query.min_budget_cny", q.MinBudgetCNY}, {"query.max_budget_cny", q.MaxBudgetCNY},
		{"query.min_max_price_cny", q.MinMaxPriceCNY}, {"query.max_max_price_cny", q.MaxMaxPriceCNY},
		{"query.min_award_cny", q.MinAwardCNY}, {"query.max_award_cny", q.MaxAwardCNY},
		{"query.min_amount_cny", q.MinAmountCNY}, {"query.max_amount_cny", q.MaxAmountCNY},
	} {
		if msg := validatePublicAmountField(a.name, a.val); msg != "" {
			return msg
		}
	}
	if q.MinBudgetCNY != nil && q.MaxBudgetCNY != nil && *q.MinBudgetCNY > *q.MaxBudgetCNY {
		return "query.min_budget_cny 不能大于 query.max_budget_cny"
	}
	if q.MinMaxPriceCNY != nil && q.MaxMaxPriceCNY != nil && *q.MinMaxPriceCNY > *q.MaxMaxPriceCNY {
		return "query.min_max_price_cny 不能大于 query.max_max_price_cny"
	}
	if q.MinAwardCNY != nil && q.MaxAwardCNY != nil && *q.MinAwardCNY > *q.MaxAwardCNY {
		return "query.min_award_cny 不能大于 query.max_award_cny"
	}
	if q.MinAmountCNY != nil && q.MaxAmountCNY != nil && *q.MinAmountCNY > *q.MaxAmountCNY {
		return "query.min_amount_cny 不能大于 query.max_amount_cny"
	}
	for _, f := range []struct {
		name string
		val  string
	}{
		{"query.text", q.Text}, {"query.identifier", q.Identifier}, {"query.domain", q.Domain},
		{"query.region", q.Region}, {"query.notice_type", q.NoticeType},
		{"query.procurement_category", q.ProcurementCategory}, {"query.category", q.Category},
		{"query.method", q.Method}, {"query.trading_system", q.TradingSystem},
		{"query.project_id", q.ProjectID}, {"query.project_stage", q.ProjectStage},
		{"query.buyer", q.Buyer}, {"query.agency", q.Agency}, {"query.project_owner", q.ProjectOwner},
		{"query.winner", q.Winner}, {"query.single_source_supplier", q.SingleSourceSupplier},
		{"query.funding_source", q.FundingSource}, {"query.brand", q.Brand},
		{"query.requirement", q.Requirement}, {"query.sme_policy", q.SMEPolicy},
		{"query.tag", q.Tag}, {"query.evaluation_method", q.EvaluationMethod},
	} {
		if len(f.val) > 512 || !utf8.ValidString(f.val) {
			return fmt.Sprintf("%s 必须为有效 UTF-8 字符串且长度不超过 512 字节", f.name)
		}
	}
	if q.ProjectID != "" && !projectIDPattern.MatchString(q.ProjectID) {
		return fmt.Sprintf("query.project_id=%q 无效，须为 pp_ 开头的项目标识", q.ProjectID)
	}
	for _, l := range []struct {
		name string
		vals []string
	}{
		{"query.keywords_any", q.KeywordsAny}, {"query.keywords_all", q.KeywordsAll},
		{"query.exclude_keywords", q.ExcludeKeywords}, {"query.title_keywords", q.TitleKeywords},
		{"query.regions", q.Regions}, {"query.notice_types", q.NoticeTypes},
		{"query.procurement_categories", q.ProcurementCategories}, {"query.categories", q.Categories},
		{"query.exclude_categories", q.ExcludeCategories},
		{"query.methods", q.Methods}, {"query.trading_systems", q.TradingSystems},
		{"query.project_stages", q.ProjectStages},
		{"query.exclude_project_stages", q.ExcludeProjectStages},
		{"query.tags", q.Tags}, {"query.evaluation_methods", q.EvaluationMethods},
	} {
		if len(l.vals) > normMaxPublicFilterItems {
			return fmt.Sprintf("%s 元素数量（%d）超过上限 %d", l.name, len(l.vals), normMaxPublicFilterItems)
		}
		for idx, item := range l.vals {
			if item == "" || len(item) > 512 || !utf8.ValidString(item) {
				return fmt.Sprintf("%s[%d] 必须为非空有效 UTF-8 字符串且长度不超过 512 字节", l.name, idx)
			}
		}
	}
	if q.Region != "" && !isSixDigits(q.Region) {
		return fmt.Sprintf("query.region=%q 无效，请传入6位行政区划代码或有效的省/市/区县/大区名称（如 安徽省、合肥、长三角）", q.Region)
	}
	for idx, reg := range q.Regions {
		if !isSixDigits(reg) {
			return fmt.Sprintf("query.regions[%d]=%q 无效，请传入6位行政区划代码或有效的省/市/区县/大区名称（如 安徽省、合肥、长三角）", idx, reg)
		}
	}
	for _, spec := range []struct {
		singleName string
		singleVal  string
		sliceName  string
		sliceVals  []string
		allowed    string
		has        func(string) bool
	}{
		{"query.notice_type", q.NoticeType, "query.notice_types", q.NoticeTypes, sortedMapKeys(noticeTypeCodeLabels), func(v string) bool { return noticeTypeCodeLabels[v] != "" }},
		{"query.procurement_category", q.ProcurementCategory, "query.procurement_categories", q.ProcurementCategories, sortedMapKeys(procurementCategoryCodeLabels), func(v string) bool { return procurementCategoryCodeLabels[v] != "" }},
		{"query.category", q.Category, "query.categories", q.Categories, sortedMapKeys(subjectCategoryCodeLabels), func(v string) bool { return subjectCategoryCodeLabels[v] != "" }},
		{"query.method", q.Method, "query.methods", q.Methods, sortedBoolKeys(validMethodCodes), func(v string) bool { return validMethodCodes[v] }},
		{"query.trading_system", q.TradingSystem, "query.trading_systems", q.TradingSystems, sortedBoolKeys(validTradingSystemCodes), func(v string) bool { return validTradingSystemCodes[v] }},
		{"query.evaluation_method", q.EvaluationMethod, "query.evaluation_methods", q.EvaluationMethods, sortedBoolKeys(validEvaluationMethodCodes), func(v string) bool { return validEvaluationMethodCodes[v] }},
		{"query.project_stage", q.ProjectStage, "query.project_stages", q.ProjectStages, sortedMapKeys(projectStageCodeLabels), func(v string) bool { return projectStageCodeLabels[v] != "" }},
	} {
		if spec.singleVal != "" && !spec.has(spec.singleVal) {
			return fmt.Sprintf("%s=%q 无效，支持: %s", spec.singleName, spec.singleVal, spec.allowed)
		}
		for idx, val := range spec.sliceVals {
			if !spec.has(val) {
				return fmt.Sprintf("%s[%d]=%q 无效，支持: %s", spec.sliceName, idx, val, spec.allowed)
			}
		}
	}
	catAllowed := sortedMapKeys(subjectCategoryCodeLabels)
	for idx, val := range q.ExcludeCategories {
		if subjectCategoryCodeLabels[val] == "" {
			return fmt.Sprintf("query.exclude_categories[%d]=%q 无效，支持: %s", idx, val, catAllowed)
		}
	}
	stageAllowed := sortedMapKeys(projectStageCodeLabels)
	for idx, val := range q.ExcludeProjectStages {
		if projectStageCodeLabels[val] == "" {
			return fmt.Sprintf("query.exclude_project_stages[%d]=%q 无效，支持: %s", idx, val, stageAllowed)
		}
	}
	return ""
}

func sortedMapKeys(m map[string]string) string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	return strings.Join(keys, ", ")
}

func sortedBoolKeys(m map[string]bool) string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	return strings.Join(keys, ", ")
}

var (
	validMethodCodes = map[string]bool{
		"open_tender": true, "invited_tender": true, "negotiation": true, "consultation": true,
		"inquiry": true, "single_source": true, "framework": true, "comparison": true,
		"direct": true, "e_mall": true, "other": true, "selection": true,
	}
	validTradingSystemCodes = map[string]bool{
		"government_procurement": true, "construction_bidding": true, "soe_procurement": true,
	}
	validEvaluationMethodCodes = map[string]bool{
		"lowest_price": true, "comprehensive_scoring": true, "other": true,
	}
	noticeTypeCodeLabels = map[string]string{
		"intent": "采购意向", "plan": "招标计划", "prequalification": "资格预审",
		"tender": "招标公告", "negotiation": "竞争性谈判", "consultation": "竞争性磋商",
		"inquiry": "询价公告", "single_source": "单一来源", "framework": "框架协议",
		"amendment": "更正公告", "clarification": "澄清公告", "termination": "终止公告",
		"candidate": "中标候选人公示", "award": "中标公告", "failure": "流标/废标",
		"contract": "合同公告", "acceptance": "验收公告", "price_limit": "最高限价",
		"supplier_enrollment": "供应商征集",
	}
	procurementCategoryCodeLabels = map[string]string{
		"goods": "货物", "works": "工程", "services": "服务",
	}
	subjectCategoryCodeLabels = map[string]string{
		"construction_engineering": "房屋建筑工程", "municipal_infrastructure": "市政基础设施",
		"water_conservancy_agriculture": "水利农林", "electrical_power": "电力电气",
		"consulting_design": "勘察设计监理", "property_service": "物业管理服务",
		"environmental_protection": "环保环卫水务", "transport_logistics": "交通运输物流",
		"financial_legal_admin": "金融法律审计", "it_software": "信息化软件",
		"security_weak_current": "安防弱电集成", "medical_equipment": "医疗器械设备",
		"industrial_equipment": "工业机电设备", "education_research": "教育科研仪器",
		"building_materials": "建筑材料", "office_supplies": "办公设备家具",
		"food_catering": "食堂食材餐饮", "vehicles_fuel": "车辆燃油",
		"other": "其他",
	}
	projectStageCodeLabels = map[string]string{
		"intent":              "采购意向",
		"announced":           "已公告/招标中",
		"amended":             "已更正/澄清",
		"evaluating":          "评标中",
		"candidate_published": "候选人公示中",
		"awarded":             "已中标/成交",
		"failed":              "流标/废标",
		"terminated":          "已终止",
		"contracted":          "已签合同",
		"accepted":            "已验收",
		"shortlisted":         "框架入围",
		"acceptance_failed":   "验收未通过",
		"partially_accepted":  "部分验收",
		"acceptance_pending":  "待验收",
	}
)

func init() {
	for code, name := range codeToRegionName {
		if name != "" {
			if _, exists := regionNameToCode[name]; !exists {
				regionNameToCode[name] = code
			}
		}
	}
	for _, pair := range []struct {
		labels  map[string]string
		aliases map[string]string
	}{
		{noticeTypeCodeLabels, noticeTypeAliases},
		{procurementCategoryCodeLabels, procurementCategoryAliases},
		{subjectCategoryCodeLabels, subjectCategoryAliases},
		{projectStageCodeLabels, projectStageAliases},
	} {
		for code, label := range pair.labels {
			if label != "" {
				if _, exists := pair.aliases[label]; !exists {
					pair.aliases[label] = code
				}
			}
		}
	}
}

func labelFacetBuckets(buckets []searchapi.PublicFacetBucket, lookup func(string) string) {
	for i := range buckets {
		if buckets[i].Label == "" {
			if label := lookup(buckets[i].Value); label != "" {
				buckets[i].Label = label
			}
		}
	}
}

func enrichPublicSearchPageLabels(page *searchapi.PublicSearchPage) {
	if page == nil || page.Facets == nil {
		return
	}
	labelFacetBuckets(page.Facets.Regions, regionCodeToName)
	labelFacetBuckets(page.Facets.NoticeTypes, func(v string) string { return noticeTypeCodeLabels[v] })
	labelFacetBuckets(page.Facets.ProcurementCategories, func(v string) string { return procurementCategoryCodeLabels[v] })
	labelFacetBuckets(page.Facets.Categories, func(v string) string { return subjectCategoryCodeLabels[v] })
	labelFacetBuckets(page.Facets.ProjectStages, func(v string) string { return projectStageCodeLabels[v] })
}

func labelAnalyticsBuckets(buckets []searchapi.PublicAnalyticsBucket, lookup func(string) string) {
	for i := range buckets {
		if buckets[i].Label == "" {
			if label := lookup(buckets[i].Value); label != "" {
				buckets[i].Label = label
			}
		}
	}
}

func enrichPublicAnalyticsLabels(resp *searchapi.PublicAnalyticsResponse) {
	if resp == nil {
		return
	}
	labelAnalyticsBuckets(resp.TopProvinces, regionCodeToName)
	labelAnalyticsBuckets(resp.TopCities, regionCodeToName)
	labelAnalyticsBuckets(resp.TopCategories, func(v string) string { return subjectCategoryCodeLabels[v] })
	labelAnalyticsBuckets(resp.StageBreakdown, func(v string) string { return projectStageCodeLabels[v] })
	labelAnalyticsBuckets(resp.NoticeTypeBreakdown, func(v string) string { return noticeTypeCodeLabels[v] })
}
