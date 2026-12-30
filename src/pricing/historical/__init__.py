"""Pluggable historical close quote providers and resolver."""
from .eastmoney_fund import EastmoneyHistoricalFundProvider
from .opend_provider import OpenDHistoricalQuoteProvider
from .resolver import HistoricalQuoteResolution, HistoricalQuoteResolver
from .tencent_fqkline import (
    TencentFqKlineHistoricalProvider,
    TencentFqKlineResult,
    build_tencent_fqkline_symbol,
)

__all__ = [
    "EastmoneyHistoricalFundProvider",
    "HistoricalQuoteResolution",
    "HistoricalQuoteResolver",
    "OpenDHistoricalQuoteProvider",
    "TencentFqKlineHistoricalProvider",
    "TencentFqKlineResult",
    "build_tencent_fqkline_symbol",
]
