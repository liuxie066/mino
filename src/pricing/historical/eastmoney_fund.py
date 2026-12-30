"""Eastmoney historical open-end fund NAV adapter."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from typing import Any, Callable, Mapping, Optional

from src.domain.nav.quote_evidence import TrustedAdapterBinding


class EastmoneyHistoricalFundProvider:
    """Reuse existing Eastmoney lsjz historical fund NAV loader."""

    def __init__(
        self,
        *,
        loader: Optional[Callable[[str, date], Mapping[str, Any]]] = None,
    ) -> None:
        self._loader = loader

    def fetch_fund_nav(
        self,
        *,
        code: str,
        nav_date: date,
    ) -> tuple[Optional[TrustedAdapterBinding], Optional[date], Optional[str]]:
        loader = self._loader
        if loader is None:
            from src.app.nav_valuation_evidence_service import _fetch_eastmoney_fund_nav

            loader = _fetch_eastmoney_fund_nav
        try:
            row = dict(loader(code, nav_date) or {})
        except Exception as exc:
            return None, None, f"eastmoney_fetch_failed:{type(exc).__name__}"
        raw_fact_date = str(row.get("fact_date") or "").strip()[:10]
        try:
            fact_date = date.fromisoformat(raw_fact_date)
        except ValueError:
            return None, None, "eastmoney_invalid_fact_date"
        if fact_date != nav_date:
            return None, None, "eastmoney_fact_date_mismatch"
        try:
            price = Decimal(str(row.get("price")).strip())
        except (InvalidOperation, ValueError, AttributeError):
            return None, None, "eastmoney_invalid_price"
        if not price.is_finite() or price <= 0:
            return None, None, "eastmoney_non_positive_price"

        canonical_row = json.dumps(
            {"adapter": "eastmoney", "code": code, "row": row},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        binding = TrustedAdapterBinding(
            adapter_id="eastmoney",
            symbol=str(code).strip().upper(),
            market="CN",
            trade_date=fact_date,
            close_price=price,
            currency="CNY",
            adjustment_basis="unadjusted",
            origin_vendor="eastmoney",
            raw_row_digest=hashlib.sha256(canonical_row.encode("utf-8")).hexdigest(),
            retrieved_at=datetime.now(timezone.utc).isoformat(),
            is_official_primary=False,
            evidence_ref=f"eastmoney:{code}:{fact_date.isoformat()}",
            instrument_type="otc_fund",
        )
        return binding, fact_date, None
