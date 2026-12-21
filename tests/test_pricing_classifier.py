from __future__ import annotations

from src.pricing.classifier import (
    canonicalize_pricing_code,
    get_exchange_prefix,
    get_type_hints_from_name,
    is_etf,
    is_otc_fund,
    normalize_code_with_name,
)


def test_pricing_classifier_outputs_are_stable():
    assert normalize_code_with_name("600519", "贵州茅台股份") == "SH600519"
    assert get_type_hints_from_name("华夏成长混合基金") == {
        "is_fund": True,
        "is_etf": False,
        "is_stock": False,
        "is_cash": False,
    }
    assert is_etf("510300") is True
    assert is_otc_fund("004001") is True
    assert get_exchange_prefix("510300") == "sh"


def test_pricing_classifier_keeps_ambiguous_a_stock_codes_out_of_funds():
    assert is_otc_fund("000001") is False
    assert is_otc_fund("300750") is False
    assert is_otc_fund("004001") is True
    assert is_etf("510300") is True


def test_pricing_code_canonicalization_strips_only_known_terminal_suffixes():
    assert canonicalize_pricing_code("FUTU.US") == "FUTU"
    assert canonicalize_pricing_code("0700.HK") == "00700"
    assert canonicalize_pricing_code("600519.SH") == "600519"
    assert canonicalize_pricing_code("000001.SZ") == "000001"
    assert canonicalize_pricing_code("BRK.B") == "BRK.B"


def test_pricing_classifier_preserves_explicit_compact_sh_sz_prefixes():
    assert canonicalize_pricing_code("SH000001") == "SH000001"
    assert canonicalize_pricing_code("SH000300") == "SH000300"
    assert canonicalize_pricing_code("SH004001") == "SH004001"
    assert canonicalize_pricing_code("SH600519") == "SH600519"
    assert canonicalize_pricing_code("SZ000001") == "SZ000001"
    assert normalize_code_with_name("SH000001", "上证指数") == "SH000001"
    assert normalize_code_with_name("SH000300", "沪深300") == "SH000300"
    assert normalize_code_with_name("SH004001", "") == "SH004001"
    assert is_otc_fund(normalize_code_with_name("SH004001", "")) is False
