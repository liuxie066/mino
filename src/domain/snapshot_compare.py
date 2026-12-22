"""Pure exact-Decimal holding snapshot comparison without asserting trades."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Any, Iterable, Mapping, Optional

from src.asset_utils import normalize_holding_asset_id
from src.domain.holding_values import canonical_holding_number
from src.storage.sqlite.connection import NumericDomainError, parse_strict_decimal


COMPARE_PREC = 80
MONEY_QUANT = Decimal("0.01")


def _opt_decimal(value: Any, *, field_name: str) -> tuple[Optional[Decimal], bool]:
    """Parse optional decimal strictly. Returns (value, valid)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, True
    try:
        return parse_strict_decimal(value, field_name=field_name), True
    except NumericDomainError:
        return None, False


def _fmt_money(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    with localcontext() as ctx:
        ctx.prec = COMPARE_PREC
        q = value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        if q == 0:
            q = Decimal("0.00")
        return format(q, "f")


def _fmt_qty(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    return canonical_holding_number(value)


def _normalize_alias_key(asset_id: str) -> str:
    raw = str(asset_id or "").strip()
    if not raw:
        return ""
    for candidate_type in ("hk_stock", "a_stock", "us_stock", "fund"):
        norm = normalize_holding_asset_id(raw, candidate_type)
        if norm != raw:
            return norm.upper()
    return raw.upper()


def _serialize_side(row: Mapping[str, Any], qty: Optional[Decimal], mv: Optional[Decimal]) -> dict[str, Any]:
    return {
        "account_id": str(row.get("account_id") or row.get("account") or ""),
        "broker": str(row.get("broker") or ""),
        "asset_id": str(row.get("asset_id") or ""),
        "asset_name": row.get("asset_name"),
        "quantity": _fmt_qty(qty),
        "market_value": _fmt_money(mv),
        "currency": row.get("currency"),
    }


def compare_holding_snapshots(
    before_rows: Iterable[Mapping[str, Any]],
    after_rows: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compare two holding snapshots strictly by (account_id, broker, asset_id).

    - Never asserts buy/sell trade executions.
    - Separates duplicate keys, invalid quantities, and cross-snapshot asset_id alias
      mismatches (e.g. '700.HK' vs '00700') into ``unmatched[]``.
    - Keeps missing market values as ``null`` instead of zero-filling.
    """
    unmatched: list[dict[str, Any]] = []

    def _index_rows(
        rows: Iterable[Mapping[str, Any]],
        side_label: str,
    ) -> dict[tuple[str, str, str], tuple[Mapping[str, Any], Decimal, Optional[Decimal]]]:
        indexed: dict[tuple[str, str, str], tuple[Mapping[str, Any], Decimal, Optional[Decimal]]] = {}
        duplicate_keys: set[tuple[str, str, str]] = set()
        for row in rows:
            account_id = str(row.get("account_id") or row.get("account") or "").strip()
            broker = str(row.get("broker") or "").strip()
            asset_id = str(row.get("asset_id") or "").strip()
            qty, qty_ok = _opt_decimal(row.get("quantity"), field_name="quantity")
            mv, mv_ok = _opt_decimal(
                row.get("market_value") if "market_value" in row else row.get("market_value_cny"),
                field_name="market_value",
            )
            if not account_id or not broker or not asset_id or not qty_ok or qty is None:
                unmatched.append({
                    "reason": "invalid_row_identity_or_quantity",
                    "side": side_label,
                    "broker": broker or None,
                    "asset_id": asset_id or None,
                    "row": dict(row),
                })
                continue
            if not mv_ok:
                mv = None
            key = (account_id, broker, asset_id)
            if key in indexed or key in duplicate_keys:
                if key in indexed:
                    prev_row, prev_qty, prev_mv = indexed.pop(key)
                    unmatched.append({
                        "reason": "duplicate_snapshot_key",
                        "side": side_label,
                        "broker": broker,
                        "asset_id": asset_id,
                        "row": _serialize_side(prev_row, prev_qty, prev_mv),
                    })
                duplicate_keys.add(key)
                unmatched.append({
                    "reason": "duplicate_snapshot_key",
                    "side": side_label,
                    "broker": broker,
                    "asset_id": asset_id,
                    "row": _serialize_side(row, qty, mv),
                })
                continue
            indexed[key] = (row, qty, mv)
        return indexed

    before_map = _index_rows(before_rows, "before")
    after_map = _index_rows(after_rows, "after")

    before_only_keys = set(before_map) - set(after_map)
    after_only_keys = set(after_map) - set(before_map)

    # Detect non-canonical alias collisions across snapshots within the same (account_id, broker)
    before_by_alias: dict[tuple[str, str, str], list[tuple[str, str, str]]] = {}
    for key in sorted(before_only_keys):
        acct, brk, aid = key
        before_by_alias.setdefault((acct, brk, _normalize_alias_key(aid)), []).append(key)

    after_by_alias: dict[tuple[str, str, str], list[tuple[str, str, str]]] = {}
    for key in sorted(after_only_keys):
        acct, brk, aid = key
        after_by_alias.setdefault((acct, brk, _normalize_alias_key(aid)), []).append(key)

    alias_claimed_before: set[tuple[str, str, str]] = set()
    alias_claimed_after: set[tuple[str, str, str]] = set()
    for alias_key in sorted(set(before_by_alias) & set(after_by_alias)):
        b_keys = before_by_alias[alias_key]
        a_keys = after_by_alias[alias_key]
        alias_claimed_before.update(b_keys)
        alias_claimed_after.update(a_keys)
        unmatched.append({
            "reason": "asset_id_alias_mismatch",
            "broker": alias_key[1],
            "normalized_asset_id": alias_key[2],
            "before": [_serialize_side(*before_map[k]) for k in b_keys],
            "after": [_serialize_side(*after_map[k]) for k in a_keys],
        })

    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    unchanged_count = 0

    for key in sorted(after_only_keys - alias_claimed_after):
        row, qty, mv = after_map[key]
        added.append(_serialize_side(row, qty, mv))

    for key in sorted(before_only_keys - alias_claimed_before):
        row, qty, mv = before_map[key]
        removed.append(_serialize_side(row, qty, mv))

    with localcontext() as ctx:
        ctx.prec = COMPARE_PREC
        for key in sorted(set(before_map) & set(after_map)):
            b_row, b_qty, b_mv = before_map[key]
            a_row, a_qty, a_mv = after_map[key]
            delta_qty = a_qty - b_qty
            delta_mv = (a_mv - b_mv) if (a_mv is not None and b_mv is not None) else None
            if delta_qty == 0 and (delta_mv is None or delta_mv == 0):
                if b_mv is None or a_mv is None:
                    unmatched.append({
                        "reason": "missing_market_value",
                        "broker": key[1],
                        "asset_id": key[2],
                        "before": _serialize_side(b_row, b_qty, b_mv),
                        "after": _serialize_side(a_row, a_qty, a_mv),
                    })
                else:
                    unchanged_count += 1
                continue
            changed.append({
                "account_id": key[0],
                "broker": key[1],
                "asset_id": key[2],
                "asset_name": a_row.get("asset_name") or b_row.get("asset_name"),
                "currency": a_row.get("currency") or b_row.get("currency"),
                "before_qty": _fmt_qty(b_qty),
                "after_qty": _fmt_qty(a_qty),
                "delta_qty": _fmt_qty(delta_qty),
                "before_value": _fmt_money(b_mv),
                "after_value": _fmt_money(a_mv),
                "delta_value": _fmt_money(delta_mv),
            })

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged_count": unchanged_count,
        "unmatched": unmatched,
    }
