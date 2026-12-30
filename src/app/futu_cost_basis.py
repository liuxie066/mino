"""Stateless source-boundary 8dp quantization for Futu native-float average_cost.

Raw snapshots are never mutated or replaced. Quantization applies once at the
official `futu-openapi` source boundary before diffing; persistence, readback,
reconciliation, and digest proofs remain strictly zero-tolerance exact.
"""
from dataclasses import dataclass
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    ROUND_HALF_UP,
    localcontext,
)
import math
from typing import Any, Collection

from src.domain.holding_values import canonical_holding_number
from src.domain.holdings import ProviderValueState
from src.storage.sqlite.connection import (
    MAX_PRICE_OR_COST,
    MAX_PRICE_OR_COST_SCALE,
    decimal_scale,
)


FUTU_FLOAT_QUANTIZE_REASON = "futu_native_float_quantized_8dp"
_COST_QUANT = Decimal("0.00000001")
FUTU_DECIMAL_CONTEXT = Context(
    prec=80,
    rounding=ROUND_HALF_UP,
    Emax=999999,
    Emin=-999999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


class FutuPositionProofError(ValueError):
    def __init__(self, fields, differences=()):
        self.fields = frozenset(fields)
        self.differences = tuple(differences)
        super().__init__(
            f"Futu final position exact readback mismatch: fields={sorted(fields)}"
        )


@dataclass(frozen=True)
class FutuPositionTarget:
    asset_id: str
    account: str
    broker: str
    asset_type: Any
    currency: str
    quantity: Decimal
    avg_cost: Decimal | None
    contract_multiplier: int | None
    record_id: str | None
    allow_missing: bool


@dataclass(frozen=True)
class QuantizedCostPosition:
    raw_position: Any
    adopted_cost: Decimal

    def __getattr__(self, name: str) -> Any:
        return getattr(self.raw_position, name)

    @property
    def exact_average_cost(self) -> Decimal:
        return self.adopted_cost


@dataclass(frozen=True)
class CostDecisionSnapshot:
    raw_snapshot: Any
    positions: tuple[Any, ...]
    cost_basis_decisions: tuple[dict[str, Any], ...]

    def __getattr__(self, name: str) -> Any:
        return getattr(self.raw_snapshot, name)


def quantize_futu_float_cost(position: Any) -> Decimal | None:
    """Return canonical 8dp ROUND_HALF_UP Decimal for an over-scale Futu native float cost.

    Returns None (keeping the exact raw observation for strict fail-closed handling)
    when the position is zero, the raw value is not a finite nonnegative native Python
    `float` below 10^9, the effective decimal scale is already <= 8, or quantization
    would collapse a positive cost to 0 or carry to >= 10^9.
    """
    quantity = position.exact_quantity
    if quantity is None or not quantity.is_finite() or quantity == 0:
        return None
    fact = position.average_cost_fact
    if fact.state != ProviderValueState.VALID:
        return None
    raw = fact.raw
    if type(raw) is not float or not math.isfinite(raw) or raw < 0:
        return None
    exact = position.exact_average_cost
    if exact is None or not exact.is_finite() or exact < 0 or exact >= MAX_PRICE_OR_COST:
        return None
    if decimal_scale(exact) <= MAX_PRICE_OR_COST_SCALE:
        return None
    with localcontext(FUTU_DECIMAL_CONTEXT):
        quantized = exact.quantize(_COST_QUANT, rounding=ROUND_HALF_UP)
    if exact > 0 and quantized == 0:
        return None
    if quantized >= MAX_PRICE_OR_COST:
        return None
    return Decimal(canonical_holding_number(quantized))


def resolve_futu_position_costs(
    snapshot: Any,
    *,
    account: str,
    broker: str,
    eligible_security_types: Collection[str],
) -> Any:
    """Pure stateless source-boundary cost quantization for official Futu snapshots."""
    if getattr(snapshot, "source", None) != "futu-openapi" or broker != "富途":
        return snapshot
    positions: list[Any] = []
    decisions: list[dict[str, Any]] = []
    for position in snapshot.positions:
        quantized = (
            quantize_futu_float_cost(position)
            if position.security_type in eligible_security_types
            else None
        )
        if quantized is not None:
            positions.append(QuantizedCostPosition(position, quantized))
            decisions.append({
                "account": account,
                "broker": broker,
                "asset_id": position.asset_id,
                "observed_cost": canonical_holding_number(position.exact_average_cost),
                "adopted_cost": canonical_holding_number(quantized),
                "reason": FUTU_FLOAT_QUANTIZE_REASON,
                "scale": MAX_PRICE_OR_COST_SCALE,
                "rounding": "ROUND_HALF_UP",
            })
        else:
            positions.append(position)
    return CostDecisionSnapshot(snapshot, tuple(positions), tuple(decisions))
