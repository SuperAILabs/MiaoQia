import pytest

from miaoqia.sdk.zh import parse_datetime, parse_money, parse_multi_lot_money_cny


@pytest.mark.parametrize("text,want", [
    ("320万元", "3200000"),
    ("预算金额：320.5 万元（含税）", "3205000"),
    ("￥3,200,000.00", "3200000"),
    ("人民币 3,200,000.00 元", "3200000"),
    ("1.5亿元", "150000000"),
    ("人民币叁佰贰拾万元整", "3200000"),
    ("壹仟零伍拾元伍角", "1050.5"),
    ("壹亿贰仟万元", "120000000"),
    ("2980000.50元", "2980000.5"),
    ("284.863（万元）", "2848630"),
    ("100(元)", "100"),
    ("1.5（人民币亿元）", "150000000"),
    ("925047800 .00元", "925047800"),
    ("210000. 00 元", "210000"),
    ("33060000\n.00元", "33060000"),
    ("53000.0\n0元", "53000"),
    ("472796.00.00元", "472796"),
    ("1260000.00.00元", "1260000"),
    ("1.2 3万元", "30000"),
])
def test_money(text, want):
    assert parse_money(text) == (want, "CNY")


@pytest.mark.parametrize("text", ["3200000", "详见附件", "", "76.5%", "98.20%"])
def test_money_without_unit_is_not_guessed(text):
    assert parse_money(text) is None
    assert parse_money("76.5%", default_unit="元") is None


@pytest.mark.parametrize("text,value,precision", [
    ("2026年11月20日 09:30", "2026-11-20T01:30:00Z", "minute"),
    ("2026-11-20 09:30:15", "2026-11-20T01:30:15Z", "second"),
    ("2026年11月20日上午9时30分（北京时间）", "2026-11-20T01:30:00Z", "minute"),
    ("2026年11月20日下午2点", "2026-11-20T06:00:00Z", "minute"),
    ("2026/11/20", "2026-11-19T16:00:00Z", "day"),
    ("截止时间：2026.11.20", "2026-11-19T16:00:00Z", "day"),
    ("20261119", "2026-11-18T16:00:00Z", "day"),
    ("公示时间：20261119", "2026-11-18T16:00:00Z", "day"),
])
def test_datetime(text, value, precision):
    assert parse_datetime(text) == (value, precision, "+08:00")


def test_invalid_date():
    assert parse_datetime("2026年2月30日") is None
    assert parse_datetime("20260230") is None
    for code in ("项目编号：20261119001", "CG20261119", "HT-20261119-01", "20261119A", "20261119_01"):
        assert parse_datetime(code) is None, code


def test_money_with_default_unit_from_header():
    assert parse_money("20", default_unit="万元") == ("200000", "CNY")
    assert parse_money("￥84.867", default_unit="万元") == ("848670", "CNY")
    assert parse_money("¥ 12.5", default_unit="万元") == ("125000", "CNY")
    assert parse_money("500", default_unit="元") == ("500", "CNY")
    assert parse_money("20") is None                       # 没有单位来源时仍不猜测


def test_datetime_pick_last_range():
    txt = "2026年12月4日至2026年12月11日 17:00（北京时间）"
    assert parse_datetime(txt) == ("2026-12-03T16:00:00Z", "day", "+08:00")
    assert parse_datetime(txt, pick_last=True) == ("2026-12-11T09:00:00Z", "minute", "+08:00")
    assert parse_datetime("原截止20261210变更为20261218", pick_last=True) == ("2026-12-17T16:00:00Z", "day", "+08:00")
    # Short range omitting year on the end date
    assert parse_datetime("2026年11月24日至12月13日", pick_last=True) == ("2026-12-12T16:00:00Z", "day", "+08:00")
    assert parse_datetime("2026年12月28日至1月5日 17:00", pick_last=True) == ("2027-01-05T09:00:00Z", "minute", "+08:00")


def test_money_upper_vs_lowercase_wanyuan_typo_guard():
    assert parse_money("人民币肆拾伍万元整（小写：450000.00万元）") == ("450000", "CNY")
    # Consistent upper + lower figures preserve normal 万元 scaling
    assert parse_money("人民币壹佰万元整（小写：100.00万元）") == ("1000000", "CNY")
    assert parse_money("万元") is None
    assert parse_money("元") is None


def test_parse_datetime_range_tails():
    assert parse_datetime("2026年04月01日～2026年04月08日", pick_last=True)[:2] == ("2026-04-07T16:00:00Z", "day")
    assert parse_datetime("2026年4月1日起至4月8日 17:00", pick_last=True)[:2] == ("2026-04-08T09:00:00Z", "minute")
    assert parse_datetime("2026-04-01至04-08", pick_last=True)[:2] == ("2026-04-07T16:00:00Z", "day")
    assert parse_datetime("2026.04.01-04.08", pick_last=True)[:2] == ("2026-04-07T16:00:00Z", "day")


def test_parse_multi_lot_no_delimiter_before_amount():
    from decimal import Decimal

    raw = "标段一1362.192789万元，标段二1077.723772万元"
    assert parse_multi_lot_money_cny(raw) == Decimal("24399165.61")


def test_parse_money_rejects_comma_lists_and_implausible_cny():
    assert parse_money("700000,800000,320000,300000,500000元") is None
    assert parse_money("640000，180000元") is None
    assert parse_money("60000,60000,60000", default_unit="元") is None
    assert parse_money("822500000000元") is None
    assert parse_money("3,200,000.00元") == ("3200000", "CNY")

