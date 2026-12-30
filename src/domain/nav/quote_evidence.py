"""Pure domain verification and multi-source consensus for historical close quotes.

All trust decisions stay strictly inside this module:
- External agents/callers cannot self-certify ``exchange_official`` or upstream
  independence.
- Every external candidate must supply verbatim ``raw_payload`` that this module
  parses independently to verify ``symbol``, ``market``, ``trade_date``,
  ``close_price``, ``currency``, and ``adjustment_basis == "unadjusted"``.
- Same-document or same-underlying-row reuse is deduplicated to a single vote
  even if labeled with different vendor names.
- Same-precision prices differing by even 1 tick (e.g. 200.00 vs 200.01) trigger
  ``quote_source_conflict`` and stop valuation.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import io
import json
import re
from typing import Any, Optional, Sequence
from urllib.parse import urlparse


# Market-verified official exchange primary source registry:
# (market -> tuple of (canonical_domain_suffix, allowed_official_format_kinds, expected_exchange_ids))
VERIFIED_OFFICIAL_EXCHANGE_SOURCES: dict[str, tuple[tuple[str, frozenset[str], frozenset[str]], ...]] = {
    "CN": (
        ("sse.com.cn", frozenset({"exchange_official_json", "exchange_official_csv"}), frozenset({"SSE", "SH", "XSHG"})),
        ("szse.cn", frozenset({"exchange_official_json", "exchange_official_csv"}), frozenset({"SZSE", "SZ", "XSHE"})),
    ),
    "HK": (
        ("hkex.com.hk", frozenset({"exchange_official_json", "exchange_official_csv"}), frozenset({"HKEX", "HK", "XHKG"})),
    ),
    "US": (
        ("nyse.com", frozenset({"exchange_official_json", "exchange_official_csv"}), frozenset({"NYSE", "XNYS", "ARCX", "NYSE_ARCA"})),
        ("nasdaq.com", frozenset({"exchange_official_json", "exchange_official_csv"}), frozenset({"NASDAQ", "XNAS"})),
        ("cboe.com", frozenset({"exchange_official_json", "exchange_official_csv"}), frozenset({"CBOE", "BATS", "BZX"})),
    ),
}

# Verified HTTPS publisher domains -> canonical origin vendor.
# Unregistered domains/repost blogs CANNOT self-certify an origin_vendor from JSON body alone.
VERIFIED_PUBLISHER_HOST_ORIGINS: tuple[tuple[str, str], ...] = (
    ("sse.com.cn", "sse_official"),
    ("szse.cn", "szse_official"),
    ("hkex.com.hk", "hkex_official"),
    ("nyse.com", "nyse_official"),
    ("nasdaq.com", "nasdaq_official"),
    ("cboe.com", "cboe_official"),
    ("theocc.com", "occ_official"),
    ("gtimg.cn", "tencent_gtimg"),
    ("qq.com", "tencent_gtimg"),
    ("eastmoney.com", "eastmoney"),
    ("1234567.com.cn", "eastmoney"),
    ("tiantianfund.com", "eastmoney"),
    ("lseg.com", "lseg_refinitiv"),
    ("refinitiv.com", "lseg_refinitiv"),
    ("reuters.com", "lseg_refinitiv"),
    ("factset.com", "factset"),
    ("morningstar.com", "morningstar"),
    ("morningstar.cn", "morningstar"),
    ("bloomberg.com", "bloomberg"),
    ("wind.com.cn", "wind"),
    ("polygon.io", "massive_polygon"),
    ("massive.com", "massive_polygon"),
    ("eodhd.com", "eodhd"),
    ("alphavantage.co", "alpha_vantage"),
    ("theice.com", "ice_data"),
    ("ice.com", "ice_data"),
    ("stooq.com", "stooq"),
    ("csindex.com.cn", "csindex"),
    ("amac.org.cn", "amac"),
    ("csrc.gov.cn", "csrc_fund"),
    ("sina.com.cn", "sina_finance"),
    ("sinajs.cn", "sina_finance"),
    ("10jqka.com.cn", "ths_10jqka"),
)

# Canonical known upstream vendor normalization map. Unknown/missing origins
# are NEVER promoted to independent votes.
CANONICAL_ORIGIN_ALIASES: dict[str, str] = {
    "futu_opend": "futu_opend",
    "futu": "futu_opend",
    "moomoo": "futu_opend",
    "tencent_fqkline": "tencent_gtimg",
    "tencent_gtimg": "tencent_gtimg",
    "tencent": "tencent_gtimg",
    "gtimg": "tencent_gtimg",
    "eastmoney": "eastmoney",
    "tiantianfund": "eastmoney",
    "refinitiv": "lseg_refinitiv",
    "lseg": "lseg_refinitiv",
    "lseg_refinitiv": "lseg_refinitiv",
    "thomson_reuters": "lseg_refinitiv",
    "reuters": "lseg_refinitiv",
    "ice": "ice_data",
    "idc": "ice_data",
    "ice_data": "ice_data",
    "factset": "factset",
    "morningstar": "morningstar",
    "bloomberg": "bloomberg",
    "wind": "wind",
    "choice": "eastmoney_choice",
    "polygon": "massive_polygon",
    "massive": "massive_polygon",
    "massive_polygon": "massive_polygon",
    "eodhd": "eodhd",
    "alpha_vantage": "alpha_vantage",
    "alphavantage": "alpha_vantage",
    "stooq": "stooq",
    "csindex": "csindex",
    "amac": "amac",
    "csrc_fund": "csrc_fund",
    "sina_finance": "sina_finance",
    "ths_10jqka": "ths_10jqka",
    "sip": "us_sip",
    "cta": "us_cta",
    "utp": "us_utp",
    "sse": "sse_official",
    "sse_official": "sse_official",
    "szse": "szse_official",
    "szse_official": "szse_official",
    "hkex": "hkex_official",
    "hkex_official": "hkex_official",
    "nyse": "nyse_official",
    "nyse_official": "nyse_official",
    "nasdaq": "nasdaq_official",
    "nasdaq_official": "nasdaq_official",
    "cboe": "cboe_official",
    "cboe_official": "cboe_official",
    "occ_official": "occ_official",
}

_EXCHANGE_ID_CANONICAL: dict[str, str] = {
    "SSE": "SSE", "SH": "SSE", "XSHG": "SSE",
    "SZSE": "SZSE", "SZ": "SZSE", "XSHE": "SZSE",
    "HKEX": "HKEX", "HK": "HKEX", "XHKG": "HKEX",
    "NYSE": "NYSE", "XNYS": "NYSE", "ARCX": "NYSE", "NYSE_ARCA": "NYSE",
    "AMEX": "NYSE", "XASE": "NYSE", "NYSE_AMERICAN": "NYSE",
    "NASDAQ": "NASDAQ", "XNAS": "NASDAQ", "XNGS": "NASDAQ", "XNMS": "NASDAQ", "XNCM": "NASDAQ",
    "CBOE": "CBOE", "BATS": "CBOE", "BZX": "CBOE",
    "IEX": "IEX", "IEXG": "IEX",
}

_EXCHANGE_TO_MARKET: dict[str, str] = {
    "SSE": "CN",
    "SZSE": "CN",
    "HKEX": "HK",
    "NYSE": "US",
    "NASDAQ": "US",
    "CBOE": "US",
    "IEX": "US",
}

_FUND_INSTRUMENT_ALIASES = frozenset({"otc_fund", "fund", "open_end_fund", "mutual_fund"})
_EXCHANGE_INSTRUMENT_ALIASES = frozenset({"exchange_security", "stock", "equity", "a_stock", "hk_stock", "us_stock", "etf", "exchange_fund"})
_OPTION_INSTRUMENT_ALIASES = frozenset({"option", "options"})

MARKET_DEFAULT_TICK_DP: dict[str, int] = {
    "CN": 2,
    "HK": 3,
    "US": 2,
}

_UNADJUSTED_VALUES = frozenset({"unadjusted", "raw", "none", "no_adj", "au_none"})


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_quote_symbol(symbol: str, market: str) -> str:
    """Normalize symbol consistently within a given market."""
    raw = str(symbol or "").strip().upper()
    mkt = str(market or "").strip().upper()
    if mkt == "HK":
        # Strip HK. / .HK prefixes/suffixes and zero-pad numeric HK codes to 5 digits.
        cleaned = re.sub(r"^(HK\.|HK)", "", raw)
        cleaned = re.sub(r"\.HK$", "", cleaned)
        if cleaned.isdigit():
            return cleaned.zfill(5)
        return cleaned
    if mkt == "CN":
        cleaned = re.sub(r"^(SH\.|SZ\.|SH|SZ)", "", raw)
        cleaned = re.sub(r"\.(SH|SZ|SS|SHG|SHE)$", "", cleaned)
        return cleaned
    if mkt == "US":
        cleaned = re.sub(r"^US\.", "", raw)
        cleaned = re.sub(r"\.(US|N|OQ|AM|ARCX)$", "", cleaned)
        return cleaned
    return raw


def normalize_origin_vendor(raw_origin: Optional[str]) -> Optional[str]:
    if raw_origin is None:
        return None
    cleaned = re.sub(r"[^a-z0-9]+", "_", str(raw_origin).strip().lower()).strip("_")
    if not cleaned or cleaned in {"unknown", "none", "null", "n_a", "na", "unspecified", "other"}:
        return None
    return CANONICAL_ORIGIN_ALIASES.get(cleaned)


def _parse_positive_decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return dec


def _decimal_scale(value: Decimal) -> int:
    exp = value.as_tuple().exponent
    if isinstance(exp, int) and exp < 0:
        return -exp
    return 0


def _quantize_for_compare(
    price: Decimal,
    *,
    tick_dp: int,
    sub_tick_unrounded: bool,
) -> Decimal:
    """Compare at exact precision; only round proven sub-tick raw decimals."""
    if sub_tick_unrounded and _decimal_scale(price) > tick_dp:
        quantum = Decimal(10) ** (-tick_dp)
        return price.quantize(quantum, rounding=ROUND_HALF_UP)
    return price.normalize()


def _domain_matches(url: str, suffix: str, *, require_https: bool = False) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return False
    allowed_schemes = {"https"} if require_https else {"http", "https"}
    if parsed.scheme.lower() not in allowed_schemes or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    return host == suffix or host.endswith(f".{suffix}")


def _resolve_verified_host_origin(url: str) -> Optional[str]:
    """Return canonical publisher origin ONLY for verified HTTPS hosts in our registry."""
    for domain_suffix, canonical_origin in VERIFIED_PUBLISHER_HOST_ORIGINS:
        if _domain_matches(url, domain_suffix, require_https=True):
            return canonical_origin
    return None


def _infer_expected_cn_exchange(symbol: str, *, instrument_type: str) -> Optional[str]:
    if instrument_type != "exchange_security":
        return None
    raw = str(symbol or "").strip().upper()
    if raw.startswith(("SH.", "SH")) or raw.endswith((".SH", ".SS", ".SHG")):
        return "SSE"
    if raw.startswith(("SZ.", "SZ")) or raw.endswith((".SZ", ".SHE")):
        return "SZSE"
    digits = normalize_quote_symbol(raw, "CN")
    if digits.isdigit() and len(digits) == 6:
        if digits.startswith(("5", "6")):
            return "SSE"
        if digits.startswith(("0", "1", "2", "3")):
            return "SZSE"
    return None


_OTC_FUND_NAV_FIELDS = ("unit_nav", "dwjz", "fund_nav", "nav")


def _extract_symbol_exchange_prefix(raw_symbol: str) -> Optional[str]:
    """Extract specific exchange prefix/suffix (both dotted ``SH.000001`` and dotless ``SH000001``).

    Distinguishes specific exchange identifiers (``SSE``, ``SZSE``, ``HKEX``) from market-level
    prefixes like ``US.`` / ``.US`` (handled by ``_extract_symbol_market_prefix``).
    Requires a dot or digit immediately after 2-letter prefixes (``SH``, ``SZ``, ``HK``) so
    US alphabetic tickers like ``SHOP`` or ``SHAK`` are never misclassified.
    """
    raw = str(raw_symbol or "").strip().upper()
    if re.match(r"^SH(?:\.|\d)", raw) or raw.endswith((".SH", ".SS", ".SHG")):
        return "SSE"
    if re.match(r"^SZ(?:\.|\d)", raw) or raw.endswith((".SZ", ".SHE")):
        return "SZSE"
    if re.match(r"^HK(?:\.|\d)", raw) or raw.endswith(".HK"):
        return "HKEX"
    return None


def _extract_symbol_market_prefix(raw_symbol: str) -> Optional[str]:
    """Extract market-level prefix/suffix (``CN``, ``HK``, or ``US``) from a raw symbol."""
    ex = _extract_symbol_exchange_prefix(raw_symbol)
    if ex is not None:
        return _EXCHANGE_TO_MARKET.get(ex)
    raw = str(raw_symbol or "").strip().upper()
    if raw.startswith("US.") or raw.endswith(".US"):
        return "US"
    return None


def _validate_http_source_url(url: str) -> Optional[tuple[str, str]]:
    """Return ``(normalized_host, normalized_url)`` for a valid http(s) URL, else ``None``."""
    raw = str(url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    host = parsed.hostname.lower().rstrip(".")
    if not host or "." not in host and host != "localhost":
        return None
    norm_url = f"{scheme}://{host}{parsed.path or ''}"
    return host, norm_url


def _extract_matching_rows_from_payload(
    raw_payload: str,
    *,
    format_kind: str,
    target_symbol: str,
    target_market: str,
    target_date: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Independently parse raw JSON/CSV payload strictly bound to ``format_kind``.

    Never merges top-level wrapper scalars into list rows (prevents repackaging a
    single row with forged container-level ``origin_vendor``).
    """
    text = str(raw_payload or "").strip()
    fmt = str(format_kind or "").strip().lower()
    if not text or not fmt:
        return [], {}
    rows: list[dict[str, Any]] = []
    top_meta: dict[str, Any] = {}
    if fmt.endswith("_json"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return [], {}
        if isinstance(parsed, dict):
            top_meta = {
                k: v
                for k, v in parsed.items()
                if k not in {"rows", "data", "items", "records"} and not isinstance(v, (list, dict))
            }
            seq = None
            for key in ("rows", "data", "items", "records"):
                if isinstance(parsed.get(key), list):
                    seq = parsed[key]
                    break
            if seq is not None:
                for item in seq:
                    if isinstance(item, dict):
                        rows.append(dict(item))
            else:
                rows.append(dict(parsed))
        elif isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict):
                    rows.append(dict(item))
        else:
            return [], {}
    elif fmt.endswith("_csv"):
        if text.startswith("{") or text.startswith("["):
            return [], {}
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames or len([f for f in reader.fieldnames if f and str(f).strip()]) < 3:
            return [], {}
        for item in reader:
            if isinstance(item, dict):
                rows.append({str(k).strip(): v for k, v in item.items() if k is not None})
    else:
        return [], {}

    expected_norm = normalize_quote_symbol(target_symbol, target_market)
    matched: list[dict[str, Any]] = []
    for row in rows:
        row_sym = row.get("symbol") or row.get("code") or row.get("ticker") or row.get("security_code")
        row_date = row.get("trade_date") or row.get("date") or row.get("trading_date")
        if row_sym is None or row_date is None:
            continue
        row_market = str(row.get("market") or "").strip().upper()
        if not row_market or row_market != target_market:
            continue
        if str(row_date).strip()[:10] != target_date:
            continue
        if normalize_quote_symbol(str(row_sym), target_market) != expected_norm:
            continue
        matched.append(row)
    return matched, top_meta


@dataclass(frozen=True)
class TrustedAdapterBinding:
    """In-process adapter-verified historical close row (never self-claimed by external agent)."""

    adapter_id: str
    symbol: str
    market: str
    trade_date: date
    close_price: Decimal
    currency: str
    adjustment_basis: str
    origin_vendor: str
    raw_row_digest: str
    retrieved_at: str
    is_official_primary: bool = False
    price_scale_note: Optional[str] = None
    evidence_ref: Optional[str] = None
    instrument_type: str = "exchange_security"


@dataclass(frozen=True)
class RawSourceEvidence:
    """Raw external retrieval artifact from Agent supplement; verified strictly by module."""

    source_url: str
    fetched_at: str
    format_kind: str
    raw_payload: str
    raw_payload_sha256: Optional[str] = None
    claimed_symbol: Optional[str] = None
    claimed_market: Optional[str] = None
    claimed_trade_date: Optional[str] = None
    claimed_close: Optional[str] = None
    claimed_currency: Optional[str] = None
    claimed_adjustment_basis: Optional[str] = None
    claimed_origin_vendor: Optional[str] = None
    claimed_official: bool = False
    evidence_ref: Optional[str] = None
    price_scale_note: Optional[str] = None


@dataclass(frozen=True)
class VerifiedQuoteVote:
    """Normalized, module-verified vote eligible for consensus evaluation."""

    source_name: str
    origin_vendor: str
    is_verified_official: bool
    close_price: Decimal
    currency: str
    trade_date: date
    market: str
    symbol: str
    raw_document_digest: str
    underlying_row_digest: str
    retrieved_at: str
    sub_tick_unrounded: bool = False
    source_url: Optional[str] = None
    evidence_ref: Optional[str] = None
    upstream_record_id: Optional[str] = None
    raw_table_digest: Optional[str] = None
    instrument_type: str = "exchange_security"
    origin_aliases: tuple[str, ...] = field(default_factory=tuple)

    def to_provenance(self) -> dict[str, Any]:
        return {
            "source_name": self.source_name,
            "origin_vendor": self.origin_vendor,
            "verified_exchange_official": self.is_verified_official,
            "close_price": str(self.close_price),
            "currency": self.currency,
            "trade_date": self.trade_date.isoformat(),
            "market": self.market,
            "symbol": self.symbol,
            "raw_document_digest": self.raw_document_digest,
            "underlying_row_digest": self.underlying_row_digest,
            "retrieved_at": self.retrieved_at,
            **({"upstream_record_id": self.upstream_record_id} if self.upstream_record_id else {}),
            **({"raw_table_digest": self.raw_table_digest} if self.raw_table_digest else {}),
            **({"source_url": self.source_url} if self.source_url else {}),
            **({"evidence_ref": self.evidence_ref} if self.evidence_ref else {}),
        }


@dataclass(frozen=True)
class QuoteConsensusResult:
    status: str  # accepted | insufficient_independent_sources | quote_source_conflict | invalid_candidates
    accepted_price: Optional[Decimal] = None
    currency: Optional[str] = None
    reason: str = ""
    accepted_votes: tuple[VerifiedQuoteVote, ...] = field(default_factory=tuple)
    rejected_candidates: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    conflict_details: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "accepted_price": str(self.accepted_price) if self.accepted_price is not None else None,
            "currency": self.currency,
            "reason": self.reason,
            "sources": [vote.to_provenance() for vote in self.accepted_votes],
            "rejected_candidates": list(self.rejected_candidates),
            "conflict_details": list(self.conflict_details),
        }


def _verify_trusted_adapter_binding(
    candidate: TrustedAdapterBinding,
    *,
    target_symbol: str,
    target_market: str,
    target_date: date,
    expected_currency: str,
    instrument_type: str = "exchange_security",
) -> tuple[Optional[VerifiedQuoteVote], Optional[dict[str, Any]]]:
    mkt = str(target_market).strip().upper()
    ccy = str(expected_currency).strip().upper()
    if str(candidate.instrument_type or "exchange_security").strip().lower() != instrument_type:
        return None, {"adapter": candidate.adapter_id, "reason": "instrument_type_mismatch"}
    if str(candidate.market).strip().upper() != mkt:
        return None, {"adapter": candidate.adapter_id, "reason": "market_mismatch"}
    if normalize_quote_symbol(candidate.symbol, mkt) != normalize_quote_symbol(target_symbol, mkt):
        return None, {"adapter": candidate.adapter_id, "reason": "symbol_mismatch"}
    if mkt == "CN" and instrument_type == "exchange_security":
        expected_ex = _infer_expected_cn_exchange(target_symbol, instrument_type=instrument_type)
        cand_ex = _extract_symbol_exchange_prefix(candidate.symbol)
        if expected_ex and cand_ex and cand_ex != expected_ex:
            return None, {"adapter": candidate.adapter_id, "reason": "exchange_mismatch"}
    if candidate.trade_date != target_date:
        return None, {"adapter": candidate.adapter_id, "reason": "trade_date_mismatch"}
    if str(candidate.currency).strip().upper() != ccy:
        return None, {"adapter": candidate.adapter_id, "reason": "currency_mismatch"}
    if str(candidate.adjustment_basis or "").strip().lower() not in _UNADJUSTED_VALUES:
        return None, {"adapter": candidate.adapter_id, "reason": "adjustment_basis_not_unadjusted"}
    price = _parse_positive_decimal(candidate.close_price)
    if price is None:
        return None, {"adapter": candidate.adapter_id, "reason": "invalid_close_price"}
    origin = normalize_origin_vendor(candidate.origin_vendor)
    if origin is None:
        return None, {"adapter": candidate.adapter_id, "reason": "unverifiable_origin_attribution"}
    if not str(candidate.raw_row_digest or "").strip():
        return None, {"adapter": candidate.adapter_id, "reason": "missing_raw_row_digest"}

    return (
        VerifiedQuoteVote(
            source_name=candidate.adapter_id,
            origin_vendor=origin,
            is_verified_official=bool(candidate.is_official_primary) and instrument_type != "otc_fund",
            close_price=price,
            currency=ccy,
            trade_date=target_date,
            market=mkt,
            symbol=normalize_quote_symbol(target_symbol, mkt),
            raw_document_digest=candidate.raw_row_digest,
            underlying_row_digest=candidate.raw_row_digest,
            retrieved_at=candidate.retrieved_at,
            sub_tick_unrounded=(candidate.price_scale_note == "sub_tick_unrounded"),
            evidence_ref=candidate.evidence_ref,
            instrument_type=instrument_type,
            origin_aliases=(origin,),
        ),
        None,
    )


def _verify_raw_source_evidence(
    candidate: RawSourceEvidence,
    *,
    target_symbol: str,
    target_market: str,
    target_date: date,
    expected_currency: str,
    instrument_type: str = "exchange_security",
) -> tuple[Optional[VerifiedQuoteVote], Optional[dict[str, Any]]]:
    mkt = str(target_market).strip().upper()
    ccy = str(expected_currency).strip().upper()
    target_date_str = target_date.isoformat()
    fmt_lower = str(candidate.format_kind or "").strip().lower()

    url_info = _validate_http_source_url(candidate.source_url)
    if url_info is None:
        return None, {"source_url": candidate.source_url, "reason": "invalid_source_url"}
    parsed_host, _norm_url = url_info

    raw_text = str(candidate.raw_payload or "")
    if not raw_text.strip():
        return None, {"source_url": candidate.source_url, "reason": "raw_evidence_binding_failed"}

    actual_doc_sha = _sha256_text(raw_text)
    if candidate.raw_payload_sha256 and str(candidate.raw_payload_sha256).strip().lower() != actual_doc_sha:
        return None, {
            "source_url": candidate.source_url,
            "reason": "raw_payload_digest_mismatch",
        }

    # Check explicit claimed mismatches first if caller supplied claims.
    if candidate.claimed_market and str(candidate.claimed_market).strip().upper() != mkt:
        return None, {"source_url": candidate.source_url, "reason": "market_mismatch"}
    if candidate.claimed_trade_date and str(candidate.claimed_trade_date).strip()[:10] != target_date_str:
        return None, {"source_url": candidate.source_url, "reason": "trade_date_mismatch"}
    if candidate.claimed_currency and str(candidate.claimed_currency).strip().upper() != ccy:
        return None, {"source_url": candidate.source_url, "reason": "currency_mismatch"}
    if (
        candidate.claimed_adjustment_basis
        and str(candidate.claimed_adjustment_basis).strip().lower() not in _UNADJUSTED_VALUES
    ):
        return None, {"source_url": candidate.source_url, "reason": "adjustment_basis_not_unadjusted"}

    matched_rows, _top_meta = _extract_matching_rows_from_payload(
        raw_text,
        format_kind=candidate.format_kind,
        target_symbol=target_symbol,
        target_market=mkt,
        target_date=target_date_str,
    )
    if len(matched_rows) != 1:
        return None, {
            "source_url": candidate.source_url,
            "reason": "raw_evidence_binding_failed",
            "matched_row_count": len(matched_rows),
        }
    row = matched_rows[0]

    # Strict instrument_type, market & exchange disambiguation
    # (prevents OTC fund vs same-code stock/index collision AND cross-market/cross-exchange leaks!)
    raw_row_sym = str(row.get("symbol") or row.get("code") or row.get("ticker") or row.get("security_code") or "").strip()
    raw_row_inst = str(row.get("instrument_type") or row.get("asset_type") or "").strip().lower()
    row_exchange_raw = str(row.get("exchange") or row.get("publisher") or "").strip().upper()
    row_exchange_canon = _EXCHANGE_ID_CANONICAL.get(row_exchange_raw)
    sym_prefix_ex = _extract_symbol_exchange_prefix(raw_row_sym)
    sym_prefix_mkt = _extract_symbol_market_prefix(raw_row_sym)

    if instrument_type == "otc_fund":
        # OTC fund NAV MUST NEVER accept exchange stock/ETF closes or market/exchange-prefixed symbols!
        if (
            fmt_lower.startswith("exchange_official")
            or row_exchange_canon is not None
            or sym_prefix_ex is not None
            or sym_prefix_mkt is not None
        ):
            return None, {"source_url": candidate.source_url, "reason": "instrument_type_mismatch"}
        if raw_row_inst and raw_row_inst not in _FUND_INSTRUMENT_ALIASES:
            return None, {"source_url": candidate.source_url, "reason": "instrument_type_mismatch"}
        present_nav_values: list[Decimal] = []
        for nav_field in _OTC_FUND_NAV_FIELDS:
            val = row.get(nav_field)
            if val not in (None, ""):
                dec_val = _parse_positive_decimal(val)
                if dec_val is None:
                    return None, {"source_url": candidate.source_url, "reason": "raw_evidence_binding_failed"}
                present_nav_values.append(dec_val)
        is_fund_format = fmt_lower.startswith("fund_")
        if present_nav_values:
            distinct_navs = {v.normalize() for v in present_nav_values}
            if len(distinct_navs) > 1:
                return None, {"source_url": candidate.source_url, "reason": "conflicting_fund_nav_fields"}
            raw_price_val = present_nav_values[0]
        elif is_fund_format and raw_row_inst in _FUND_INSTRUMENT_ALIASES:
            raw_price_val = row.get("close")
        else:
            return None, {"source_url": candidate.source_url, "reason": "missing_otc_fund_nav_binding"}
    else:
        if fmt_lower.startswith("fund_") or raw_row_inst in _FUND_INSTRUMENT_ALIASES:
            return None, {"source_url": candidate.source_url, "reason": "instrument_type_mismatch"}
        # Cross-market prefix check (e.g. US.AAPL on CN target, HK00700 on US target)
        if sym_prefix_mkt and sym_prefix_mkt != mkt:
            return None, {"source_url": candidate.source_url, "reason": "exchange_mismatch"}
        # Cross-market / cross-exchange consistency check against explicit exchange field:
        # market prefix (e.g. US.) is compatible with any US exchange (NASDAQ, NYSE, CBOE, IEX),
        # while specific exchange prefix (SSE/SZSE/HKEX) must match exact exchange!
        if row_exchange_canon:
            ex_mkt = _EXCHANGE_TO_MARKET.get(row_exchange_canon)
            if ex_mkt and ex_mkt != mkt:
                return None, {"source_url": candidate.source_url, "reason": "exchange_mismatch"}
            if sym_prefix_mkt and ex_mkt and ex_mkt != sym_prefix_mkt:
                return None, {"source_url": candidate.source_url, "reason": "exchange_mismatch"}
            if sym_prefix_ex and sym_prefix_ex != row_exchange_canon:
                return None, {"source_url": candidate.source_url, "reason": "exchange_mismatch"}
        if instrument_type == "exchange_security":
            if raw_row_inst in _OPTION_INSTRUMENT_ALIASES:
                return None, {"source_url": candidate.source_url, "reason": "instrument_type_mismatch"}
            if mkt == "CN":
                expected_ex = _infer_expected_cn_exchange(target_symbol, instrument_type=instrument_type)
                if expected_ex:
                    if sym_prefix_ex and sym_prefix_ex != expected_ex:
                        return None, {"source_url": candidate.source_url, "reason": "exchange_mismatch"}
                    if row_exchange_canon and row_exchange_canon != expected_ex:
                        return None, {"source_url": candidate.source_url, "reason": "exchange_mismatch"}
        elif instrument_type == "option":
            if raw_row_inst and raw_row_inst not in _OPTION_INSTRUMENT_ALIASES:
                return None, {"source_url": candidate.source_url, "reason": "instrument_type_mismatch"}
        raw_price_val = row.get("close") if row.get("close") is not None else row.get("close_price")

    parsed_price = _parse_positive_decimal(raw_price_val)
    if parsed_price is None:
        return None, {"source_url": candidate.source_url, "reason": "raw_evidence_binding_failed"}

    if candidate.claimed_close is not None:
        claimed_dec = _parse_positive_decimal(candidate.claimed_close)
        if claimed_dec is None or claimed_dec != parsed_price:
            return None, {
                "source_url": candidate.source_url,
                "reason": "raw_evidence_binding_failed",
                "detail": "claimed_close_differs_from_raw_row",
            }

    row_ccy = str(row.get("currency") or "").strip().upper()
    if row_ccy != ccy:
        return None, {"source_url": candidate.source_url, "reason": "currency_mismatch"}

    row_adj = str(row.get("adjustment_basis") or row.get("adjustment") or "").strip().lower()
    if row_adj not in _UNADJUSTED_VALUES:
        return None, {"source_url": candidate.source_url, "reason": "adjustment_basis_not_unadjusted"}

    row_market = str(row.get("market") or "").strip().upper()
    if not row_market or row_market != mkt:
        return None, {"source_url": candidate.source_url, "reason": "market_mismatch"}

    # Module-verified exchange official identity (HTTPS domain + bound format + matching exchange ID
    # inside the verified row itself — NEVER for OTC funds, NEVER wrapper-only claims).
    verified_official = False
    official_origin: Optional[str] = None
    expected_cn_ex = _infer_expected_cn_exchange(target_symbol, instrument_type=instrument_type) if mkt == "CN" else None
    if instrument_type != "otc_fund":
        for domain_suffix, allowed_formats, exchange_ids in VERIFIED_OFFICIAL_EXCHANGE_SOURCES.get(mkt, ()):
            if (
                _domain_matches(candidate.source_url, domain_suffix, require_https=True)
                and fmt_lower in allowed_formats
                and row_exchange_raw in exchange_ids
            ):
                if expected_cn_ex and row_exchange_canon != expected_cn_ex:
                    continue
                verified_official = True
                official_origin = normalize_origin_vendor(row_exchange_raw) or f"{mkt.lower()}_official"
                break

    if candidate.claimed_official and not verified_official:
        return None, {
            "source_url": candidate.source_url,
            "reason": "unverified_official_claim",
        }

    # Module-verified publisher origin from HTTPS host registry (never trust self-declared vendor on arbitrary repost URLs!).
    host_origin = _resolve_verified_host_origin(candidate.source_url)
    origin_aliases: list[str] = []
    if verified_official:
        origin = official_origin or host_origin or f"{mkt.lower()}_official"
        origin_aliases.append(origin)
    else:
        if host_origin is None:
            return None, {
                "source_url": candidate.source_url,
                "reason": "unverified_source_host_lead_only",
            }
        raw_origin = (
            row.get("origin_vendor")
            or row.get("upstream_vendor")
            or row.get("feed_origin")
            or row.get("data_vendor")
        )
        row_origin = normalize_origin_vendor(raw_origin) if raw_origin is not None else None
        if row_origin is None:
            return None, {
                "source_url": candidate.source_url,
                "reason": "unverifiable_origin_attribution",
            }
        if candidate.claimed_origin_vendor is not None:
            claimed_origin = normalize_origin_vendor(candidate.claimed_origin_vendor)
            if claimed_origin is not None and claimed_origin != row_origin:
                return None, {
                    "source_url": candidate.source_url,
                    "reason": "raw_evidence_binding_failed",
                    "detail": "claimed_origin_differs_from_raw_row",
                }
        origin = host_origin
        origin_aliases.append(host_origin)
        if row_origin not in origin_aliases:
            origin_aliases.append(row_origin)

    # Underlying row fingerprint: catches two candidates reusing the exact same
    # upstream raw record/table/document.
    upstream_record_id = str(row.get("upstream_record_id") or row.get("source_record_id") or "").strip()
    raw_table_digest = str(row.get("raw_table_digest") or "").strip().lower()
    if raw_table_digest:
        underlying_digest = f"table:{raw_table_digest}"
    elif upstream_record_id:
        underlying_digest = f"record:{upstream_record_id}"
    else:
        underlying_digest = f"doc:{actual_doc_sha}"

    return (
        VerifiedQuoteVote(
            source_name=parsed_host,
            origin_vendor=origin,
            is_verified_official=verified_official,
            close_price=parsed_price,
            currency=ccy,
            trade_date=target_date,
            market=mkt,
            symbol=normalize_quote_symbol(target_symbol, mkt),
            raw_document_digest=actual_doc_sha,
            underlying_row_digest=underlying_digest,
            retrieved_at=candidate.fetched_at,
            # Only trust sub_tick_unrounded when attested inside the verified raw row itself,
            # NEVER from outer unverified caller metadata (`candidate.price_scale_note`).
            sub_tick_unrounded=(
                str(row.get("price_scale_note") or "").strip().lower() == "sub_tick_unrounded"
            ),
            source_url=candidate.source_url,
            evidence_ref=candidate.evidence_ref,
            upstream_record_id=upstream_record_id or None,
            raw_table_digest=raw_table_digest or None,
            instrument_type=instrument_type,
            origin_aliases=tuple(origin_aliases),
        ),
        None,
    )


def evaluate_quote_consensus(
    candidates: Sequence[TrustedAdapterBinding | RawSourceEvidence],
    *,
    target_symbol: str,
    target_market: str,
    target_date: date,
    expected_currency: str,
    tick_dp: Optional[int] = None,
    instrument_type: str = "exchange_security",
) -> QuoteConsensusResult:
    """Verify all candidates independently and adjudicate official / 2-source consensus."""
    mkt = str(target_market).strip().upper()
    ccy = str(expected_currency).strip().upper()
    resolved_tick_dp = MARKET_DEFAULT_TICK_DP.get(mkt, 2) if tick_dp is None else int(tick_dp)

    valid_votes: list[VerifiedQuoteVote] = []
    rejected: list[dict[str, Any]] = []

    for candidate in candidates:
        if isinstance(candidate, TrustedAdapterBinding):
            vote, err = _verify_trusted_adapter_binding(
                candidate,
                target_symbol=target_symbol,
                target_market=mkt,
                target_date=target_date,
                expected_currency=ccy,
                instrument_type=instrument_type,
            )
        elif isinstance(candidate, RawSourceEvidence):
            vote, err = _verify_raw_source_evidence(
                candidate,
                target_symbol=target_symbol,
                target_market=mkt,
                target_date=target_date,
                expected_currency=ccy,
                instrument_type=instrument_type,
            )
        else:
            vote, err = None, {"reason": "unsupported_candidate_type"}
        if vote is not None:
            valid_votes.append(vote)
        elif err is not None:
            rejected.append(err)

    if not valid_votes:
        return QuoteConsensusResult(
            status="invalid_candidates" if rejected else "insufficient_independent_sources",
            reason="no_verifiable_quote_candidates",
            rejected_candidates=tuple(rejected),
        )

    # Check for ANY price conflict across all verified votes before accepting.
    compared_prices: list[tuple[VerifiedQuoteVote, Decimal]] = [
        (
            vote,
            _quantize_for_compare(
                vote.close_price,
                tick_dp=resolved_tick_dp,
                sub_tick_unrounded=vote.sub_tick_unrounded,
            ),
        )
        for vote in valid_votes
    ]
    distinct_prices = {p for _, p in compared_prices}
    if len(distinct_prices) > 1:
        return QuoteConsensusResult(
            status="quote_source_conflict",
            currency=ccy,
            reason="conflicting_verified_close_prices",
            accepted_votes=tuple(valid_votes),
            rejected_candidates=tuple(rejected),
            conflict_details=tuple(
                {
                    **vote.to_provenance(),
                    "compared_price": str(comp),
                }
                for vote, comp in compared_prices
            ),
        )

    # Deduplicate independent votes across ALL comparable source & payload identifiers:
    # origin_vendor, all origin_aliases (host + declared upstream), source_host,
    # raw_document_digest, underlying_row_digest, upstream_record_id, and raw_table_digest.
    independent_votes: list[VerifiedQuoteVote] = []
    seen_origins: set[str] = set()
    seen_hosts: set[str] = set()
    seen_docs: set[str] = set()
    seen_underlying: set[str] = set()
    seen_record_ids: set[str] = set()
    seen_table_digests: set[str] = set()
    for vote in valid_votes:
        vote_host = (urlparse(vote.source_url).hostname or "").lower().rstrip(".") if vote.source_url else ""
        vote_origins = set(vote.origin_aliases or (vote.origin_vendor,))
        vote_origins.add(vote.origin_vendor)
        if (
            bool(vote_origins & seen_origins)
            or (vote_host and vote_host in seen_hosts)
            or vote.raw_document_digest in seen_docs
            or vote.underlying_row_digest in seen_underlying
            or (vote.upstream_record_id and vote.upstream_record_id in seen_record_ids)
            or (vote.raw_table_digest and vote.raw_table_digest in seen_table_digests)
        ):
            rejected.append({
                "source_name": vote.source_name,
                "origin_vendor": vote.origin_vendor,
                "reason": "duplicate_origin_or_raw_payload",
            })
            continue
        seen_origins.update(vote_origins)
        if vote_host:
            seen_hosts.add(vote_host)
        seen_docs.add(vote.raw_document_digest)
        seen_underlying.add(vote.underlying_row_digest)
        if vote.upstream_record_id:
            seen_record_ids.add(vote.upstream_record_id)
        if vote.raw_table_digest:
            seen_table_digests.add(vote.raw_table_digest)
        independent_votes.append(vote)

    official_votes = [v for v in independent_votes if v.is_verified_official]
    if official_votes:
        chosen = official_votes[0]
        return QuoteConsensusResult(
            status="accepted",
            accepted_price=chosen.close_price,
            currency=ccy,
            reason="verified_exchange_official_single_source",
            accepted_votes=tuple(independent_votes),
            rejected_candidates=tuple(rejected),
        )

    if len(independent_votes) >= 2:
        # Prefer non-sub-tick exact price if available.
        chosen = next(
            (v for v in independent_votes if not v.sub_tick_unrounded),
            independent_votes[0],
        )
        return QuoteConsensusResult(
            status="accepted",
            accepted_price=_quantize_for_compare(
                chosen.close_price,
                tick_dp=resolved_tick_dp,
                sub_tick_unrounded=chosen.sub_tick_unrounded,
            ),
            currency=ccy,
            reason="independent_multi_source_consensus",
            accepted_votes=tuple(independent_votes),
            rejected_candidates=tuple(rejected),
        )

    return QuoteConsensusResult(
        status="insufficient_independent_sources",
        currency=ccy,
        reason="requires_verified_official_or_two_independent_sources",
        accepted_votes=tuple(independent_votes),
        rejected_candidates=tuple(rejected),
    )
