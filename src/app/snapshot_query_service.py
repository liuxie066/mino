"""Read-only application service for persisted historical holdings_snapshot queries."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Any, Optional

from src.app.nav_finality import evaluate_nav_finality
from src.asset_utils import normalize_holding_asset_id
from src.domain.holding_values import canonical_holding_number
from src.domain.snapshot_compare import compare_holding_snapshots
from src.storage.sqlite.connection import NumericDomainError, parse_strict_decimal


_SNAPSHOT_PREC = 80
_MONEY_QUANT = Decimal("0.01")
_FX_QUANT = Decimal("0.000001")


class SnapshotQueryError(ValueError):
    """Structured error for historical snapshot queries."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int = 400,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.status_code = int(status_code)
        self.details = dict(details or {})
        super().__init__(f"{code}: {message}")


def make_snapshot_id(account_id: str, as_of: str) -> str:
    return f"snap:{account_id}:{as_of}"


def parse_snapshot_ref(account_id: str, ref: str) -> str:
    """Resolve either `YYYY-MM-DD` or `snap:<account_id>:<YYYY-MM-DD>` strictly within account_id."""
    cleaned = str(ref or "").strip()
    if not cleaned:
        raise SnapshotQueryError(
            "snapshot identifier or date is required",
            code="INVALID_SNAPSHOT_REF",
            status_code=422,
        )
    if cleaned.startswith("snap:"):
        parts = cleaned.split(":", 2)
        if len(parts) != 3:
            raise SnapshotQueryError(
                f"invalid snapshot_id format: {ref!r}",
                code="INVALID_SNAPSHOT_REF",
                status_code=422,
            )
        ref_account, as_of_text = parts[1].strip(), parts[2].strip()
        if ref_account != account_id:
            raise SnapshotQueryError(
                f"snapshot_id {ref!r} does not belong to account {account_id!r}",
                code="SNAPSHOT_NOT_FOUND",
                status_code=404,
                details={"account_id": account_id, "snapshot_id": ref},
            )
    else:
        as_of_text = cleaned

    if len(as_of_text) != 10:
        raise SnapshotQueryError(
            f"snapshot date must be YYYY-MM-DD or snap:<account>:YYYY-MM-DD, got {ref!r}",
            code="INVALID_SNAPSHOT_REF",
            status_code=422,
        )
    try:
        return date.fromisoformat(as_of_text).isoformat()
    except ValueError as exc:
        raise SnapshotQueryError(
            f"invalid snapshot date in {ref!r}",
            code="INVALID_SNAPSHOT_REF",
            status_code=422,
        ) from exc


def _fmt_money(val: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = _SNAPSHOT_PREC
        q = val.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)
        if q == 0:
            q = Decimal("0.00")
        return format(q, "f")


def _derive_fx_rate(currency: str, price: Optional[Decimal], cny_price: Optional[Decimal]) -> Optional[str]:
    ccy = str(currency or "").strip().upper()
    if ccy == "CNY":
        return "1"
    if price is None or cny_price is None or price <= 0:
        return None
    with localcontext() as ctx:
        ctx.prec = _SNAPSHOT_PREC
        rate = (cny_price / price).quantize(_FX_QUANT, rounding=ROUND_HALF_UP)
        return canonical_holding_number(rate)


class SnapshotQueryService:
    """Strictly read-only query service over `holdings_snapshot` (never `batch_snapshot_operations`)."""

    def __init__(self, *, storage: Any) -> None:
        self.storage = storage

    def _require_sqlite_and_account(self, account_id: str) -> str:
        if getattr(self.storage, "backend_name", None) != "sqlite":
            raise SnapshotQueryError(
                "snapshot queries require the SQLite primary storage backend",
                code="UNSUPPORTED_STORAGE_BACKEND",
                status_code=501,
            )
        cleaned = str(account_id or "").strip()
        if not cleaned:
            raise SnapshotQueryError(
                "account_id is required",
                code="INVALID_ACCOUNT_ID",
                status_code=422,
            )
        if self.storage.accounts.get_account(cleaned) is None:
            raise SnapshotQueryError(
                f"account not found: {cleaned}",
                code="ACCOUNT_NOT_FOUND",
                status_code=404,
                details={"account_id": cleaned},
            )
        return cleaned

    def _nav_by_date(self, account_id: str) -> dict[str, Any]:
        navs = self.storage.get_nav_history(account_id, days=10000, fresh=True)
        return {
            nav.date.isoformat(): nav
            for nav in navs
            if getattr(nav, "date", None) is not None
        }

    def list_snapshots(
        self,
        account_id: str,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> dict[str, Any]:
        cleaned = self._require_sqlite_and_account(account_id)
        sql = (
            "SELECT as_of, COUNT(*) AS holding_count, MAX(created_at_utc) AS captured_at "
            "FROM holdings_snapshot WHERE account = ?"
        )
        params: list[Any] = [cleaned]
        if start_date is not None:
            sql += " AND as_of >= ?"
            params.append(start_date.isoformat())
        if end_date is not None:
            sql += " AND as_of <= ?"
            params.append(end_date.isoformat())
        sql += " GROUP BY as_of ORDER BY as_of DESC"

        with self.storage.connection_manager.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()

        nav_map = self._nav_by_date(cleaned)
        snapshots: list[dict[str, Any]] = []
        for row in rows:
            as_of = str(row["as_of"])
            nav = nav_map.get(as_of)
            if nav is not None:
                decision = evaluate_nav_finality(
                    dict(getattr(nav, "details", None) or {}),
                    target_date=nav.date,
                )
                if decision.eligible:
                    finality = "final"
                elif isinstance(decision.finality, dict) and decision.finality.get("status"):
                    finality = str(decision.finality["status"])
                else:
                    finality = str(decision.reason or "unknown")
            else:
                finality = "unlinked"
            coverage = "complete" if nav is not None else "snapshot_only"
            snapshots.append({
                "snapshot_id": make_snapshot_id(cleaned, as_of),
                "account_id": cleaned,
                "date": as_of,
                "captured_at": row["captured_at"],
                "finality": finality,
                "holding_count": int(row["holding_count"]),
                "coverage": coverage,
            })

        return {
            "account_id": cleaned,
            "count": len(snapshots),
            "snapshots": snapshots,
        }

    def _read_snapshot_rows(
        self,
        account_id: str,
        as_of: str,
        *,
        broker: Optional[str] = None,
        asset_id: Optional[str] = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Optional[str]]:
        with self.storage.connection_manager.read_connection() as conn:
            raw_rows = conn.execute(
                """
                SELECT record_id, as_of, account, asset_id, broker, quantity, currency,
                       price, cny_price, market_value_cny, asset_name, avg_cost,
                       contract_multiplier, source, remark, created_at_utc
                FROM holdings_snapshot
                WHERE account = ? AND as_of = ?
                ORDER BY broker ASC, asset_id ASC, record_id ASC
                """,
                (account_id, as_of),
            ).fetchall()

        if not raw_rows:
            raise SnapshotQueryError(
                f"holding snapshot not found for ({account_id}, {as_of})",
                code="SNAPSHOT_NOT_FOUND",
                status_code=404,
                details={"account_id": account_id, "date": as_of},
            )

        broker_filter = str(broker).strip() if broker is not None else None
        asset_filter = str(asset_id).strip() if asset_id is not None else None

        holdings: list[dict[str, Any]] = []
        missing_fields: list[dict[str, Any]] = []
        total_mv = Decimal("0")
        has_missing_mv = False

        for row in raw_rows:
            row_broker = str(row["broker"] or "")
            row_aid = str(row["asset_id"] or "")
            if broker_filter is not None and row_broker.strip() != broker_filter:
                continue
            if asset_filter is not None:
                matched = row_aid.upper() == asset_filter.upper()
                if not matched:
                    for cand_type in ("hk_stock", "a_stock", "us_stock", "fund"):
                        if normalize_holding_asset_id(asset_filter, cand_type).upper() == row_aid.upper():
                            matched = True
                            break
                if not matched:
                    continue

            qty_dec: Optional[Decimal] = None
            price_dec: Optional[Decimal] = None
            cny_price_dec: Optional[Decimal] = None
            mv_dec: Optional[Decimal] = None

            for field_key, col_name in (
                ("quantity", "quantity"),
                ("price", "price"),
                ("cny_price", "cny_price"),
                ("market_value_cny", "market_value_cny"),
            ):
                raw_val = row[col_name]
                if raw_val in (None, ""):
                    missing_fields.append({
                        "broker": row_broker,
                        "asset_id": row_aid,
                        "field": field_key,
                    })
                    if field_key == "market_value_cny":
                        has_missing_mv = True
                    continue
                try:
                    parsed = parse_strict_decimal(raw_val, field_name=field_key)
                except NumericDomainError:
                    missing_fields.append({
                        "broker": row_broker,
                        "asset_id": row_aid,
                        "field": field_key,
                        "reason": "invalid_decimal",
                    })
                    if field_key == "market_value_cny":
                        has_missing_mv = True
                    continue
                if field_key == "quantity":
                    qty_dec = parsed
                elif field_key == "price":
                    price_dec = parsed
                elif field_key == "cny_price":
                    cny_price_dec = parsed
                elif field_key == "market_value_cny":
                    mv_dec = parsed

            fx_rate = _derive_fx_rate(str(row["currency"] or ""), price_dec, cny_price_dec)
            if fx_rate is None and str(row["currency"] or "").upper() != "CNY":
                missing_fields.append({
                    "broker": row_broker,
                    "asset_id": row_aid,
                    "field": "fx_rate",
                })

            if mv_dec is not None:
                total_mv += mv_dec

            holdings.append({
                "account_id": str(row["account"]),
                "record_id": str(row["record_id"]),
                "broker": row_broker,
                "asset_id": row_aid,
                "asset_name": row["asset_name"],
                "currency": str(row["currency"] or ""),
                "quantity": canonical_holding_number(qty_dec) if qty_dec is not None else None,
                "price": canonical_holding_number(price_dec) if price_dec is not None else None,
                "cny_price": canonical_holding_number(cny_price_dec) if cny_price_dec is not None else None,
                "fx_rate": fx_rate,
                "market_value": _fmt_money(mv_dec) if mv_dec is not None else None,
                "contract_multiplier": (
                    int(row["contract_multiplier"]) if row["contract_multiplier"] is not None else None
                ),
                "source": row["source"],
                "captured_at": row["created_at_utc"],
            })

        total_assets_str: Optional[str] = None if (has_missing_mv or not holdings) else _fmt_money(total_mv)
        return holdings, missing_fields, total_assets_str

    def get_snapshot(
        self,
        account_id: str,
        snapshot_ref: str,
        *,
        broker: Optional[str] = None,
        asset_id: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned = self._require_sqlite_and_account(account_id)
        as_of = parse_snapshot_ref(cleaned, snapshot_ref)
        holdings, missing_fields, sum_mv = self._read_snapshot_rows(
            cleaned,
            as_of,
            broker=broker,
            asset_id=asset_id,
        )
        nav = self._nav_by_date(cleaned).get(as_of)
        # Prefer persisted NAV total_value for unfiltered snapshot total; fall back to sum of persisted snapshot values.
        total_assets: Optional[str] = sum_mv
        if broker is None and asset_id is None and nav is not None:
            nav_tv = nav.exact_decimal("total_value") if hasattr(nav, "exact_decimal") else None
            if nav_tv is not None:
                total_assets = _fmt_money(nav_tv)
        return {
            "snapshot_id": make_snapshot_id(cleaned, as_of),
            "account_id": cleaned,
            "date": as_of,
            "total_assets": total_assets,
            "currency": "CNY",
            "count": len(holdings),
            "holdings": holdings,
            "missing_fields": missing_fields,
        }

    def compare_snapshots(
        self,
        account_id: str,
        *,
        before_ref: str,
        after_ref: str,
        broker: Optional[str] = None,
        asset_id: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned = self._require_sqlite_and_account(account_id)
        before_as_of = parse_snapshot_ref(cleaned, before_ref)
        after_as_of = parse_snapshot_ref(cleaned, after_ref)

        before_rows, _, _ = self._read_snapshot_rows(
            cleaned,
            before_as_of,
            broker=broker,
            asset_id=asset_id,
        )
        after_rows, _, _ = self._read_snapshot_rows(
            cleaned,
            after_as_of,
            broker=broker,
            asset_id=asset_id,
        )
        diff = compare_holding_snapshots(before_rows, after_rows)
        return {
            "account_id": cleaned,
            "before_snapshot_id": make_snapshot_id(cleaned, before_as_of),
            "before_date": before_as_of,
            "after_snapshot_id": make_snapshot_id(cleaned, after_as_of),
            "after_date": after_as_of,
            **diff,
        }
