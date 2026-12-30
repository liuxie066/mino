"""OpenD historical close adapter wrapping existing Futu kline/option fetchers."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from typing import Any, Callable, Mapping, Optional, Sequence

from src.domain.nav.quote_evidence import TrustedAdapterBinding, normalize_quote_symbol


def _market_from_opend_symbol(opend_symbol: str) -> tuple[str, str]:
    prefix, _, code = str(opend_symbol or "").partition(".")
    prefix_upper = prefix.upper()
    if prefix_upper in {"SH", "SZ"}:
        return "CN", "CNY"
    if prefix_upper == "HK":
        return "HK", "HKD"
    if prefix_upper == "US":
        return "US", "USD"
    raise ValueError(f"unsupported OpenD symbol: {opend_symbol}")


class OpenDHistoricalQuoteProvider:
    """Reuse existing OpenD historical close loader while preserving raw-row digests."""

    def __init__(
        self,
        *,
        loader: Optional[Callable[[Sequence[str], date], Mapping[str, Mapping[str, Any]]]] = None,
        enabled: bool = True,
    ) -> None:
        self._loader = loader
        self.enabled = bool(enabled)

    def fetch_unadjusted_closes(
        self,
        opend_symbols: Sequence[str],
        *,
        trade_date: date,
        expected_currencies: Optional[Mapping[str, str]] = None,
    ) -> dict[str, TrustedAdapterBinding]:
        if not self.enabled or not opend_symbols:
            return {}
        loader = self._loader
        if loader is None:
            from src.app.nav_valuation_evidence_service import _fetch_opend_daily_closes

            def _strict_loader(syms: Sequence[str], day: date) -> Mapping[str, Mapping[str, Any]]:
                return _fetch_opend_daily_closes(syms, day, require_exact_code=True)

            loader = _strict_loader

        unique_syms = tuple(sorted(set(opend_symbols)))
        try:
            raw_rows = loader(unique_syms, trade_date, require_exact_code=True)  # type: ignore[call-arg]
        except TypeError:
            raw_rows = loader(unique_syms, trade_date)
        bindings: dict[str, TrustedAdapterBinding] = {}
        retrieved_at = datetime.now(timezone.utc).isoformat()
        for sym in opend_symbols:
            row = raw_rows.get(sym)
            if not isinstance(row, Mapping):
                continue
            if str(row.get("fact_date") or "")[:10] != trade_date.isoformat():
                continue
            market, default_ccy = _market_from_opend_symbol(sym)
            # Finding 05: Never relabel a row whose actual code is missing or mismatched!
            raw_code = str(row.get("code") or row.get("symbol") or "").strip()
            if not raw_code:
                continue
            expected_norm = normalize_quote_symbol(sym, market)
            if normalize_quote_symbol(raw_code, market) != expected_norm:
                continue
            # Also verify market prefix if the raw code carries one (e.g. SH./SZ./HK./US.)
            if "." in raw_code and "." in sym:
                if raw_code.split(".", 1)[0].upper() != sym.split(".", 1)[0].upper():
                    continue
            # Verify unadjusted basis explicitly when present
            raw_adj = str(row.get("adjustment_basis") or row.get("adjustment") or "unadjusted").strip().lower()
            if raw_adj not in {"unadjusted", "raw", "none", "no_adj", "au_none"}:
                continue
            try:
                price = Decimal(str(row.get("price")).strip())
            except (InvalidOperation, ValueError, AttributeError):
                continue
            if not price.is_finite() or price <= 0:
                continue
            expected_ccy = (
                str(expected_currencies.get(sym) or default_ccy).strip().upper()
                if expected_currencies
                else default_ccy
            )
            # HK 8xxxx dual-counter RMB securities or non-default currencies MUST provide explicit currency
            raw_ccy = str(row.get("currency") or "").strip().upper()
            if not raw_ccy:
                if (market == "HK" and expected_norm.startswith("8") and len(expected_norm) == 5) or (
                    expected_ccy != default_ccy
                ):
                    continue
                row_ccy = default_ccy
            else:
                row_ccy = raw_ccy
            if row_ccy != expected_ccy:
                continue
            canonical_row = json.dumps(
                {"adapter": "futu_opend", "symbol": sym, "code": raw_code, "row": dict(row)},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
            bindings[sym] = TrustedAdapterBinding(
                adapter_id="futu_opend",
                symbol=expected_norm,
                market=market,
                trade_date=trade_date,
                close_price=price,
                currency=expected_ccy,
                adjustment_basis="unadjusted",
                origin_vendor="futu_opend",
                raw_row_digest=hashlib.sha256(canonical_row.encode("utf-8")).hexdigest(),
                retrieved_at=retrieved_at,
                is_official_primary=False,
                evidence_ref=f"futu_opend:{sym}:{trade_date.isoformat()}",
            )
        return bindings
