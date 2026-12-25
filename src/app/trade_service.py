"""Retired cash-flow entrypoints."""
from __future__ import annotations

from datetime import date
from typing import Any, Optional

from src.models import CashFlow


class TradeService:
    """Reject legacy writes before they reach storage."""

    def __init__(self, manager: Any, storage: Any):
        # Keep the legacy constructor signature without retaining write dependencies.
        pass

    def deposit(
        self,
        flow_date: date,
        account: str,
        amount: float,
        currency: str,
        cny_amount: Optional[float] = None,
        exchange_rate: Optional[float] = None,
        source: str = "",
        remark: str = "",
    ) -> CashFlow:
        raise RuntimeError("cash_flow_entry_disabled")

    def withdraw(
        self,
        flow_date: date,
        account: str,
        amount: float,
        currency: str,
        cny_amount: Optional[float] = None,
        exchange_rate: Optional[float] = None,
        remark: str = "",
    ) -> CashFlow:
        raise RuntimeError("cash_flow_entry_disabled")
