#!/usr/bin/env python3

from __future__ import annotations

import pytest


def test_validate_code_strips_market_suffix_and_normalizes_hk():
    from src.asset_utils import validate_code

    assert validate_code('FUTU.US') == 'FUTU'
    assert validate_code('0700.HK') == '00700'
    assert validate_code('700.HK') == '00700'
    assert validate_code('HK700') == '00700'
    assert validate_code('600519.SH') == '600519'
    assert validate_code('000001.SZ') == '000001'


def test_detect_market_type_respects_suffix():
    from src.asset_utils import detect_market_type

    assert detect_market_type('FUTU.US') == 'us'
    assert detect_market_type('0700.HK') == 'hk'
    assert detect_market_type('600519.SH') == 'cn'


@pytest.mark.parametrize(
    "raw,expected",
    [
        # HK numeric forms (suffix, dotted prefix, compact prefix, short digits)
        ("0700.HK", "00700"),
        ("700.HK", "00700"),
        ("HK.00700", "00700"),
        ("HK.700", "00700"),
        ("hk.5", "00005"),
        ("HK700", "00700"),
        ("HK00700", "00700"),
        ("700", "00700"),
        ("00700", "00700"),
        # CN A-share / fund 6-digit forms
        ("600519.SH", "600519"),
        ("000001.SZ", "000001"),
        ("SH.600519", "600519"),
        ("SZ.000001", "000001"),
        ("SH600519", "600519"),
        ("SZ000001", "000001"),
        ("sh.510300", "510300"),
        ("sz.159941", "159941"),
        ("600519", "600519"),
        # US equity forms (preserve internal dot, handle US.SH without misreading .SH suffix)
        ("FUTU.US", "FUTU"),
        ("US.AAPL", "AAPL"),
        ("us.aapl", "AAPL"),
        ("US.BRK.B", "BRK.B"),
        ("BRK.B.US", "BRK.B"),
        ("US.BRK.B.US", "BRK.B"),
        ("US.US.AAPL", "AAPL"),
        ("AAPL.US.US", "AAPL"),
        ("US. AAPL", "AAPL"),
        ("AAPL .US", "AAPL"),
        ("US.", ""),
        (".US", ""),
        ("US..US", ""),
        ("US.   .US", ""),
        ("US.US", "US"),
        ("BRK.B", "BRK.B"),
        ("US.SH", "SH"),
        # Fullwidth / Unicode digits MUST NOT match ASCII numeric rules or be zero-padded
        ("HK.７００", "HK.７００"),
        ("７００", "７００"),
        ("SH.６００５１９", "SH.６００５１９"),
        ("６００５１９.SH", "６００５１９"),
        # Option contracts MUST NEVER have their market prefix stripped
        ("HK.MET261230C82500", "HK.MET261230C82500"),
        ("hk.met261230c82500", "HK.MET261230C82500"),
        ("US.AAPL261218C200000", "US.AAPL261218C200000"),
        ("US.AAPL260619C00200000", "US.AAPL260619C00200000"),
        ("US.BRK.B260619C450000", "US.BRK.B260619C450000"),
        # Cash / MMF / reserved pending
        ("cny-cash", "CNY-CASH"),
        ("usd-cash", "USD-CASH"),
        ("cny-mmf", "CNY-MMF"),
        ("cny-futu-pending", "CNY-FUTU-PENDING"),
        ("  ", ""),
    ],
)
def test_normalize_code_handles_prefixes_suffixes_and_preserves_options(raw, expected):
    from src.asset_utils import normalize_code

    out = normalize_code(raw)
    assert out == expected
    # Strict idempotency and no leading/trailing whitespace
    assert out == out.strip()
    assert normalize_code(out) == out


@pytest.mark.parametrize(
    "raw,asset_type,expected",
    [
        # hk_stock & hk_fund
        ("HK.700", "hk_stock", "00700"),
        ("HK.00700", "hk_stock", "00700"),
        ("0700.HK", "hk_stock", "00700"),
        ("700.HK", "hk_stock", "00700"),
        ("HK700", "hk_stock", "00700"),
        ("700", "hk_stock", "00700"),
        ("  0700.hk  ", "hk_stock", "00700"),
        ("80700-r", "hk_stock", "80700-R"),
        ("HK.SPECIAL", "hk_stock", "HK.SPECIAL"),
        ("HK.2800", "hk_fund", "02800"),
        ("2800.hk", "hk_fund", "02800"),
        # a_stock / exchange_fund / otc_fund / cn_fund / fund
        ("SH.600519", "a_stock", "600519"),
        ("SZ.000001", "a_stock", "000001"),
        ("600519.SH", "a_stock", "600519"),
        ("000001.SZ", "a_stock", "000001"),
        ("SH600519", "a_stock", "600519"),
        ("SZ000001", "a_stock", "000001"),
        ("600519", "a_stock", "600519"),
        ("abc", "a_stock", "ABC"),
        ("sh.510300", "exchange_fund", "510300"),
        ("159941.sz", "exchange_fund", "159941"),
        ("sz.110011", "otc_fund", "110011"),
        ("110011.sh", "cn_fund", "110011"),
        ("SH110011", "fund", "110011"),
        # us_stock & us_fund
        ("aapl", "us_stock", "AAPL"),
        ("US.AAPL", "us_stock", "AAPL"),
        ("AAPL.US", "us_stock", "AAPL"),
        ("brk.b", "us_stock", "BRK.B"),
        ("US.BRK.B", "us_stock", "BRK.B"),
        ("BRK.B.US", "us_stock", "BRK.B"),
        ("us.brk.b.us", "us_stock", "BRK.B"),
        ("US.QQQ", "us_fund", "QQQ"),
        ("spy.us", "us_fund", "SPY"),
        ("US.US.AAPL", "us_stock", "AAPL"),
        ("AAPL.US.US", "us_stock", "AAPL"),
        ("US. AAPL", "us_stock", "AAPL"),
        ("AAPL .US", "us_stock", "AAPL"),
        ("US.", "us_stock", ""),
        (".US", "us_stock", ""),
        ("US..US", "us_stock", ""),
        ("US.   .US", "us_stock", ""),
        ("US.US", "us_stock", "US"),
        ("US.   .US", "us_fund", ""),
        # Fullwidth / non-ASCII digits MUST NOT be padded into mixed ASCII/fullwidth malformed codes
        ("HK.７００", "hk_stock", "HK.７００"),
        ("７００", "hk_stock", "７００"),
        ("SH.６００５１９", "a_stock", "SH.６００５１９"),
        ("SZ６００５１９", "a_stock", "SZ６００５１９"),
        # cash
        ("cny-cash", "cash", "CNY-CASH"),
        (" usd-cash ", "cash", "USD-CASH"),
        ("hkd-cash", "cash", "HKD-CASH"),
        # option / other / mmf / crypto / bond: strip + upper ONLY, never strip prefixes
        ("HK.MET261230C82500", "option", "HK.MET261230C82500"),
        ("hk.met261230c82500", "option", "HK.MET261230C82500"),
        ("US.AAPL261218C200000", "option", "US.AAPL261218C200000"),
        ("us.aapl260619c00200000", "option", "US.AAPL260619C00200000"),
        ("cny-futu-pending", "other", "CNY-FUTU-PENDING"),
        ("US.OTHER-ITEM", "other", "US.OTHER-ITEM"),
        ("cny-mmf", "mmf", "CNY-MMF"),
        ("btc", "crypto", "BTC"),
        ("us.t-bond", "bond", "US.T-BOND"),
        ("   ", "us_stock", ""),
    ],
)
def test_normalize_holding_asset_id_by_asset_type(raw, asset_type, expected):
    from src.asset_utils import normalize_holding_asset_id
    from src.models import AssetType

    out_str = normalize_holding_asset_id(raw, asset_type)
    out_enum = normalize_holding_asset_id(raw, AssetType(asset_type))
    assert out_str == expected
    assert out_enum == expected
    # Strict idempotency and no leading/trailing whitespace
    assert out_str == out_str.strip()
    assert normalize_holding_asset_id(out_str, asset_type) == out_str
    assert normalize_holding_asset_id(out_enum, AssetType(asset_type)) == out_enum


if __name__ == '__main__':
    test_validate_code_strips_market_suffix_and_normalizes_hk()
    test_detect_market_type_respects_suffix()
    print('OK')
