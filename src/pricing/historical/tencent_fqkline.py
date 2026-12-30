"""Tencent fqkline historical unadjusted daily close adapter.

Compliance gate: ``live_network_authorized`` defaults to ``False``. Unless an
offline synthetic ``transport`` is injected (for offline testing) or formal
authorization is explicitly granted, this adapter NEVER initiates live HTTP
requests and returns ``source_live_disabled_unlicensed``.

Empty day arrays (``day=[]``) are strictly classified as ``missing_quote_data``
and NEVER inferred as market holiday or stock suspension.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from typing import Any, Callable, Mapping, Optional

from src.domain.nav.quote_evidence import TrustedAdapterBinding, normalize_quote_symbol


def build_tencent_fqkline_symbol(symbol: str, market: str) -> str:
    mkt = str(market or "").strip().upper()
    norm = normalize_quote_symbol(symbol, mkt)
    if mkt == "CN":
        if not (norm.isdigit() and len(norm) == 6):
            raise ValueError(f"invalid CN symbol for fqkline: {symbol}")
        prefix = "sh" if norm.startswith(("5", "6")) else "sz"
        return f"{prefix}{norm}"
    if mkt == "HK":
        if not (norm.isdigit() and len(norm) == 5):
            raise ValueError(f"invalid HK symbol for fqkline: {symbol}")
        return f"hk{norm}"
    if mkt == "US":
        if not norm:
            raise ValueError(f"invalid US symbol for fqkline: {symbol}")
        return f"us{norm}"
    raise ValueError(f"unsupported market for fqkline: {market}")


@dataclass(frozen=True)
class TencentFqKlineResult:
    status: str  # ok | source_live_disabled_unlicensed | missing_quote_data | invalid_response | currency_mismatch
    binding: Optional[TrustedAdapterBinding] = None
    reason: str = ""
    raw_symbol: Optional[str] = None


class TencentFqKlineHistoricalProvider:
    """Offline-verifiable Tencent fqkline adapter with fail-closed licensing guard."""

    ENDPOINT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"

    def __init__(
        self,
        *,
        live_network_authorized: bool = False,
        transport: Optional[Callable[[str, Mapping[str, Any]], Mapping[str, Any]]] = None,
    ) -> None:
        self.live_network_authorized = bool(live_network_authorized)
        self._transport = transport

    def fetch_unadjusted_close(
        self,
        *,
        symbol: str,
        market: str,
        trade_date: date,
        expected_currency: str,
    ) -> TencentFqKlineResult:
        mkt = str(market or "").strip().upper()
        ccy = str(expected_currency or "").strip().upper()
        fq_symbol = build_tencent_fqkline_symbol(symbol, mkt)
        day_str = trade_date.isoformat()

        if self._transport is None and not self.live_network_authorized:
            return TencentFqKlineResult(
                status="source_live_disabled_unlicensed",
                reason="tencent_fqkline live network calls are disabled without explicit authorization",
                raw_symbol=fq_symbol,
            )

        if self._transport is None:
            # Even if live_network_authorized were toggled, live HTTP probing is
            # intentionally disallowed without an explicit configured transport.
            return TencentFqKlineResult(
                status="source_live_disabled_unlicensed",
                reason="no authorized transport configured for tencent_fqkline",
                raw_symbol=fq_symbol,
            )

        params = {
            "param": f"{fq_symbol},day,{day_str},{day_str},5,",
        }
        payload = self._transport(self.ENDPOINT, params)
        if not isinstance(payload, Mapping) or payload.get("code") not in (0, "0", None):
            return TencentFqKlineResult(
                status="invalid_response",
                reason="tencent_fqkline returned non-zero or malformed envelope",
                raw_symbol=fq_symbol,
            )

        data_map = payload.get("data")
        if not isinstance(data_map, Mapping):
            return TencentFqKlineResult(
                status="invalid_response",
                reason="tencent_fqkline missing data map",
                raw_symbol=fq_symbol,
            )
        entry = data_map.get(fq_symbol)
        if not isinstance(entry, Mapping):
            return TencentFqKlineResult(
                status="missing_quote_data",
                reason="tencent_fqkline symbol not present in payload",
                raw_symbol=fq_symbol,
            )

        # Reject adjusted series if unadjusted "day" is absent (never accept qfqday/hfqday).
        raw_days = entry.get("day")
        if not isinstance(raw_days, list) or not raw_days:
            return TencentFqKlineResult(
                status="missing_quote_data",
                reason="tencent_fqkline returned empty unadjusted day rows (not inferred as holiday/suspension)",
                raw_symbol=fq_symbol,
            )

        # Optional currency metadata guard (critical for HK RMB dual-counter 8xxxx).
        qt_meta = entry.get("qt")
        if isinstance(qt_meta, Mapping):
            meta_currency = str(qt_meta.get("currency") or "").strip().upper()
            if meta_currency and meta_currency != ccy:
                return TencentFqKlineResult(
                    status="currency_mismatch",
                    reason=f"tencent_fqkline currency {meta_currency} != expected {ccy}",
                    raw_symbol=fq_symbol,
                )
        if mkt == "HK" and normalize_quote_symbol(symbol, "HK").startswith("8") and ccy == "HKD":
            return TencentFqKlineResult(
                status="currency_mismatch",
                reason="HK 8xxxx dual-counter symbol cannot default to HKD without verified currency",
                raw_symbol=fq_symbol,
            )

        # fqkline row format: [date_str, open, close, high, low, volume, ...]
        matches = [
            row
            for row in raw_days
            if isinstance(row, (list, tuple))
            and len(row) >= 3
            and str(row[0]).strip()[:10] == day_str
        ]
        if len(matches) != 1:
            return TencentFqKlineResult(
                status="missing_quote_data",
                reason="tencent_fqkline returned no unique exact-date unadjusted row",
                raw_symbol=fq_symbol,
            )

        matched_row = list(matches[0])
        try:
            close_dec = Decimal(str(matched_row[2]).strip())
        except (InvalidOperation, ValueError):
            return TencentFqKlineResult(
                status="invalid_response",
                reason="tencent_fqkline close price is not a valid decimal",
                raw_symbol=fq_symbol,
            )
        if not close_dec.is_finite() or close_dec <= 0:
            return TencentFqKlineResult(
                status="invalid_response",
                reason="tencent_fqkline close price must be positive and finite",
                raw_symbol=fq_symbol,
            )

        canonical_row = json.dumps(
            {"adapter": "tencent_fqkline", "fq_symbol": fq_symbol, "row": matched_row},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        raw_digest = hashlib.sha256(canonical_row.encode("utf-8")).hexdigest()
        binding = TrustedAdapterBinding(
            adapter_id="tencent_fqkline",
            symbol=normalize_quote_symbol(symbol, mkt),
            market=mkt,
            trade_date=trade_date,
            close_price=close_dec,
            currency=ccy,
            adjustment_basis="unadjusted",
            origin_vendor="tencent_fqkline",
            raw_row_digest=raw_digest,
            retrieved_at=datetime.now(timezone.utc).isoformat(),
            is_official_primary=False,
            evidence_ref=f"tencent_fqkline:{fq_symbol}:{day_str}",
        )
        return TencentFqKlineResult(
            status="ok",
            binding=binding,
            reason="ok",
            raw_symbol=fq_symbol,
        )
