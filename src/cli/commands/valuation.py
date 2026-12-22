"""`mino valuation` resource commands (overview, allocation, detail)."""
from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
import hashlib
import json
from typing import Any, Mapping, Optional, Sequence

from src.app.snapshot_query_service import SnapshotQueryService
from src.domain.holding_values import canonical_holding_number
from src.models import AssetType, FUTU_PENDING_ASSET_ID
from src.storage.sqlite.connection import (
    NumericDomainError,
    parse_strict_decimal,
    validate_contract_multiplier,
)

from ..formatting import render_csv, render_key_values, render_table
from ..runtime import CliError
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import add_read_account_scope_args, parse_iso_date, resolve_read_account_scope
from . import CommandResult


_PREC = 80
_MONEY_QUANT = Decimal("0.01")
_WEIGHT_QUANT = Decimal("0.000001")
_RATE_QUANT = Decimal("0.000001")
_GROUP_BY_CHOICES: tuple[str, ...] = (
    "asset",
    "asset_type",
    "region",
    "broker",
    "currency",
    "account",
)


def _fmt_money(val: Optional[Decimal]) -> Optional[str]:
    if val is None:
        return None
    with localcontext() as ctx:
        ctx.prec = _PREC
        q = val.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)
        if q == 0:
            q = Decimal("0.00")
        return format(q, "f")


def _fmt_weight(numerator: Decimal, denominator: Decimal) -> Optional[str]:
    if denominator == 0:
        return None
    with localcontext() as ctx:
        ctx.prec = _PREC
        q = (numerator / denominator).quantize(_WEIGHT_QUANT, rounding=ROUND_HALF_UP)
        if q == 0:
            q = Decimal("0.000000")
        return format(q, "f")


def _fmt_rate(val: Optional[Decimal]) -> Optional[str]:
    if val is None:
        return None
    with localcontext() as ctx:
        ctx.prec = _PREC
        q = val.quantize(_RATE_QUANT, rounding=ROUND_HALF_UP)
        if q == 0:
            q = Decimal("0.000000")
        return format(q, "f")


def _make_valuation_id(as_of_tag: str, accounts: Sequence[str], lines: Sequence[Mapping[str, Any]]) -> str:
    digest_input = {
        "as_of": as_of_tag,
        "accounts": list(accounts),
        "lines": [
            (
                ln.get("account_id"),
                ln.get("broker"),
                ln.get("asset_id"),
                ln.get("quantity"),
                ln.get("market_value"),
            )
            for ln in lines
        ],
    }
    h = hashlib.sha256(
        json.dumps(digest_input, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    return f"val:{as_of_tag}:{h}"


def _resolve_as_of_from_args(args: Any) -> Optional[date]:
    raw_as_of = getattr(args, "as_of", None)
    if raw_as_of is not None:
        return parse_iso_date(raw_as_of, flag_name="--as-of")
    val_id = getattr(args, "valuation_id", None)
    if val_id:
        parts = str(val_id).strip().split(":")
        if len(parts) >= 2 and len(parts[1]) == 10:
            try:
                return date.fromisoformat(parts[1])
            except ValueError:
                pass
    return None


_OFFLINE_STALE_MAX_SEC = 10 * 365 * 24 * 3600  # 10 years for explicit offline/fallback cache reads


def _read_cached_quote_allow_expired(storage: Any, key: str) -> Any:
    """Read local price/FX cache allowing expired entries during offline/fallback valuation."""
    try:
        return storage.get_price(
            key,
            allow_expired=True,
            max_stale_after_expiry_sec=_OFFLINE_STALE_MAX_SEC,
        )
    except TypeError:
        return storage.get_price(key, allow_expired=True)


def _is_expired_timestamp(raw_expires_at: Any) -> bool:
    if raw_expires_at in (None, ""):
        return False
    from datetime import datetime, timezone

    parsed: Optional[datetime] = None
    if isinstance(raw_expires_at, datetime):
        parsed = raw_expires_at
    elif isinstance(raw_expires_at, str):
        text = raw_expires_at.strip()
        if text:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return False
    if parsed is None:
        return False
    if parsed.tzinfo is not None:
        return parsed < datetime.now(timezone.utc)
    return parsed < datetime.now()


def _extract_quote_meta(quote: Any) -> tuple[Optional[Decimal], Optional[Decimal], Optional[str], Optional[str], bool]:
    if quote is None:
        return None, None, None, None, False
    if isinstance(quote, Mapping):
        raw_p = quote.get("price")
        raw_cny = quote.get("cny_price")
        expires_at = quote.get("expires_at")
        price_at = quote.get("fetched_at") or quote.get("timestamp") or quote.get("updated_at") or expires_at
        source = quote.get("data_source") or quote.get("source")
        is_stale = bool(
            quote.get("is_stale")
            or quote.get("stale")
            or quote.get("cache_status") == "stale_fallback"
            or _is_expired_timestamp(expires_at)
        )
    else:
        raw_p = getattr(quote, "price", None)
        raw_cny = getattr(quote, "cny_price", None)
        expires_at = getattr(quote, "expires_at", None)
        price_at = (
            getattr(quote, "fetched_at", None)
            or getattr(quote, "timestamp", None)
            or getattr(quote, "updated_at", None)
            or expires_at
        )
        source = getattr(quote, "data_source", None) or getattr(quote, "source", None)
        is_stale = bool(
            getattr(quote, "is_stale", False)
            or getattr(quote, "stale", False)
            or _is_expired_timestamp(expires_at)
        )

    unit_price: Optional[Decimal] = None
    cny_price: Optional[Decimal] = None
    if raw_p not in (None, ""):
        try:
            parsed = parse_strict_decimal(raw_p, field_name="price")
            if parsed > 0:
                unit_price = parsed
        except NumericDomainError:
            unit_price = None
    if raw_cny not in (None, ""):
        try:
            parsed_cny = parse_strict_decimal(raw_cny, field_name="cny_price")
            if parsed_cny > 0:
                cny_price = parsed_cny
        except NumericDomainError:
            cny_price = None
    if hasattr(price_at, "isoformat"):
        price_at_str: Optional[str] = price_at.isoformat()
    elif price_at is not None:
        price_at_str = str(price_at)
    else:
        price_at_str = None
    return (
        unit_price,
        cny_price,
        price_at_str,
        str(source) if source is not None else None,
        is_stale,
    )


def _infer_asset_type_from_snapshot(row: Mapping[str, Any]) -> str:
    aid = str(row.get("asset_id") or "").strip().upper()
    ccy = str(row.get("currency") or "").strip().upper()
    if aid == FUTU_PENDING_ASSET_ID:
        return AssetType.OTHER.value
    if aid.endswith("-CASH"):
        return AssetType.CASH.value
    if aid.endswith("-MMF"):
        return AssetType.MMF.value
    if row.get("contract_multiplier") not in (None, "", 1):
        return AssetType.OPTION.value
    if ccy == "USD":
        return AssetType.US_STOCK.value
    if ccy == "HKD":
        return AssetType.HK_STOCK.value
    return AssetType.A_STOCK.value


def _infer_region(row: Mapping[str, Any]) -> str:
    ac = row.get("asset_class")
    if ac:
        return str(ac)
    at = str(row.get("asset_type") or "").lower()
    if at in {"a_stock", "cn_fund"}:
        return "CN"
    if at in {"hk_stock", "hk_fund"}:
        return "HK"
    if at in {"us_stock", "us_fund"}:
        return "US"
    if at in {"cash", "mmf"}:
        return "CASH"
    return "OTHER"


def _evaluate_historical_as_of(
    service: Any,
    accounts: Sequence[str],
    as_of: date,
) -> dict[str, Any]:
    """Reconstruct valuation strictly from persisted historical nav_history + holdings_snapshot (NEVER today's prices)."""
    snap_svc = SnapshotQueryService(storage=service.storage)
    as_of_iso = as_of.isoformat()
    lines: list[dict[str, Any]] = []
    missing_assets: list[dict[str, Any]] = []
    nav_by_account: dict[str, Any] = {}

    for acc in accounts:
        navs = service.storage.get_nav_history(acc, days=10000, fresh=True)
        matched_nav = next((n for n in navs if getattr(n, "date", None) == as_of), None)
        nav_by_account[acc] = matched_nav
        try:
            snap = snap_svc.get_snapshot(acc, as_of_iso)
        except Exception:
            missing_assets.append({
                "account_id": acc,
                "broker": None,
                "asset_id": None,
                "reason": "historical_snapshot_missing",
            })
            continue

        # Look up current metadata (asset_type/asset_class) only for classification labels, never prices!
        meta_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        if hasattr(service.storage, "holdings"):
            for hr in service.storage.holdings.list_holding_decimal_rows(account=acc):
                meta_by_key[(str(hr["broker"]), str(hr["asset_id"]))] = hr

        for h in snap["holdings"]:
            meta = meta_by_key.get((h["broker"], h["asset_id"]), {})
            asset_type = str(meta.get("asset_type") or _infer_asset_type_from_snapshot(h))
            asset_class = meta.get("asset_class")
            status = "ok" if h["market_value"] is not None else "missing_historical_value"
            if status != "ok":
                missing_assets.append({
                    "account_id": acc,
                    "broker": h["broker"],
                    "asset_id": h["asset_id"],
                    "reason": status,
                })
            lines.append({
                "account_id": acc,
                "broker": h["broker"],
                "asset_id": h["asset_id"],
                "asset_name": h.get("asset_name") or h["asset_id"],
                "asset_type": asset_type,
                "asset_class": asset_class,
                "quantity": h["quantity"],
                "multiplier": h.get("contract_multiplier") or 1,
                "price": h["price"],
                "currency": h["currency"],
                "price_at": h.get("captured_at") or as_of_iso,
                "price_source": h.get("source") or "holdings_snapshot",
                "fx_rate": h["fx_rate"],
                "fx_at": as_of_iso if h["fx_rate"] is not None else None,
                "fx_source": "holdings_snapshot" if h["fx_rate"] is not None else None,
                "market_value": h["market_value"],
                "status": status,
            })

    nav_per_unit: Optional[str] = None
    daily_pnl: Optional[str] = None
    nav_total_override: Optional[Decimal] = None
    if len(accounts) == 1:
        nav = nav_by_account.get(accounts[0])
        if nav is not None and hasattr(nav, "exact_decimal"):
            npu = nav.exact_decimal("nav")
            dpnl = nav.exact_decimal("pnl")
            tv = nav.exact_decimal("total_value")
            nav_per_unit = _fmt_rate(npu) if npu is not None else None
            daily_pnl = _fmt_money(dpnl) if dpnl is not None else None
            nav_total_override = tv

    return _summarize_valuation(
        accounts=accounts,
        as_of_tag=as_of_iso,
        valuation_date=as_of_iso,
        lines=lines,
        missing_assets=missing_assets,
        nav_per_unit=nav_per_unit,
        daily_pnl=daily_pnl,
        nav_total_override=nav_total_override,
    )


def _evaluate_current(
    service: Any,
    accounts: Sequence[str],
    *,
    offline_only: bool = False,
    timeout: int = 30,
) -> dict[str, Any]:
    """Evaluate current holdings strictly read-only (offline cache only when --offline-only)."""
    ag_svc = service.account_group_service(price_fetcher=None) if offline_only else service.account_group_service()
    ro_fetcher = None if offline_only else ag_svc._resolve_readonly_price_fetcher()

    fx_rates: dict[str, tuple[Decimal, Optional[str], Optional[str]]] = {
        "CNY": (Decimal("1"), None, "base_currency"),
    }

    # Collect holdings across requested accounts
    per_account_rows: list[tuple[str, list[dict[str, Any]]]] = []
    foreign_currencies: set[str] = set()
    for acc in accounts:
        ag_svc.get_account(acc)  # validates account existence
        rows = [
            r
            for r in service.storage.holdings.list_holding_decimal_rows(account=acc)
            if parse_strict_decimal(r["quantity"], field_name="quantity") != 0
        ]
        per_account_rows.append((acc, rows))
        for r in rows:
            ccy = str(r.get("currency") or "").strip().upper()
            if ccy and ccy != "CNY":
                foreign_currencies.add(ccy)

    # Resolve FX rates (read-only)
    if foreign_currencies:
        if not offline_only and ro_fetcher is not None:
            try:
                import time

                raw_rates = ag_svc._fetch_readonly_fx_rates(
                    deadline=time.monotonic() + max(1, int(timeout)),
                    fetcher=ro_fetcher,
                )
                if raw_rates:
                    for ccy in foreign_currencies:
                        val = raw_rates.get(f"{ccy}CNY") or raw_rates.get(ccy)
                        if val is not None:
                            parsed = parse_strict_decimal(val, field_name=f"{ccy}CNY")
                            if parsed > 0:
                                fx_rates[ccy] = (parsed, None, "fx_service")
            except Exception:
                pass
        for ccy in foreign_currencies:
            if ccy not in fx_rates:
                cached = _read_cached_quote_allow_expired(service.storage, f"{ccy}CNY")
                p, _, p_at, p_src, _ = _extract_quote_meta(cached)
                if p is not None:
                    fx_rates[ccy] = (p, p_at, p_src or "local_cache")

    lines: list[dict[str, Any]] = []
    missing_assets: list[dict[str, Any]] = []

    for acc, rows in per_account_rows:
        asset_type_map: dict[str, AssetType] = {}
        for r in rows:
            try:
                asset_type_map[str(r["asset_id"])] = AssetType(str(r["asset_type"]).lower())
            except ValueError:
                pass

        for r in rows:
            qty = parse_strict_decimal(r["quantity"], field_name="quantity")
            broker = str(r["broker"])
            aid = str(r["asset_id"])
            aname = str(r["asset_name"])
            atype = str(r["asset_type"]).lower()
            ccy = str(r["currency"]).strip().upper()

            mult_int = 1
            invalid_contract = False
            if atype == AssetType.OPTION.value:
                try:
                    mult_int = validate_contract_multiplier(
                        r.get("contract_multiplier"),
                        field_name="contract_multiplier",
                    )
                    if qty != qty.to_integral_value():
                        invalid_contract = True
                except NumericDomainError:
                    invalid_contract = True

            is_cash_unit = (
                not invalid_contract
                and (atype in {AssetType.CASH.value, AssetType.MMF.value} or aid == FUTU_PENDING_ASSET_ID)
            )
            price_dec: Optional[Decimal] = None
            price_at: Optional[str] = None
            price_source: Optional[str] = None
            fx_dec: Optional[Decimal] = None
            fx_at: Optional[str] = None
            fx_source: Optional[str] = None
            mv_dec: Optional[Decimal] = None
            status = "ok"

            if invalid_contract:
                status = "invalid_contract"
                missing_assets.append({"account_id": acc, "broker": broker, "asset_id": aid, "reason": status})
            elif is_cash_unit:
                price_dec = Decimal("1")
                price_source = "par_value"
                price_at = r.get("online_sync_at_utc") or r.get("manual_snapshot_at_utc") or r.get("updated_at_utc")
                if ccy in fx_rates:
                    fx_dec, fx_at, fx_source = fx_rates[ccy]
                    with localcontext() as ctx:
                        ctx.prec = _PREC
                        mv_dec = qty * fx_dec
                else:
                    status = "missing_fx"
                    missing_assets.append({"account_id": acc, "broker": broker, "asset_id": aid, "currency": ccy, "reason": status})
            else:
                quote = None
                if not offline_only and ro_fetcher is not None:
                    try:
                        import time

                        quote = ag_svc._fetch_readonly_price(
                            asset_id=aid,
                            asset_name=aname,
                            asset_type_map=asset_type_map,
                            deadline=time.monotonic() + max(1, int(timeout)),
                            fetcher=ro_fetcher,
                        )
                    except Exception:
                        quote = None
                if quote is None:
                    quote = _read_cached_quote_allow_expired(service.storage, aid)
                p_unit, p_cny, p_at, p_src, is_stale = _extract_quote_meta(quote)
                price_at = p_at
                price_source = p_src or ("local_cache" if quote is not None else None)
                if p_unit is None:
                    status = "missing_price"
                    missing_assets.append({"account_id": acc, "broker": broker, "asset_id": aid, "currency": ccy, "reason": status})
                else:
                    price_dec = p_unit
                    if ccy in fx_rates:
                        fx_dec, fx_at, fx_source = fx_rates[ccy]
                        with localcontext() as ctx:
                            ctx.prec = _PREC
                            mv_dec = qty * price_dec * fx_dec * Decimal(mult_int)
                    elif p_cny is not None:
                        with localcontext() as ctx:
                            ctx.prec = _PREC
                            fx_dec = (p_cny / price_dec).quantize(_RATE_QUANT, rounding=ROUND_HALF_UP)
                            fx_source = price_source
                            fx_at = price_at
                            mv_dec = qty * p_cny * Decimal(mult_int)
                    else:
                        status = "missing_fx"
                        missing_assets.append({"account_id": acc, "broker": broker, "asset_id": aid, "currency": ccy, "reason": status})
                    if is_stale and status == "ok":
                        status = "stale"

            lines.append({
                "account_id": acc,
                "broker": broker,
                "asset_id": aid,
                "asset_name": aname,
                "asset_type": atype,
                "asset_class": r.get("asset_class"),
                "quantity": canonical_holding_number(qty),
                "multiplier": mult_int,
                "price": canonical_holding_number(price_dec) if price_dec is not None else None,
                "currency": ccy,
                "price_at": price_at,
                "price_source": price_source,
                "fx_rate": canonical_holding_number(fx_dec) if fx_dec is not None else None,
                "fx_at": fx_at,
                "fx_source": fx_source,
                "market_value": _fmt_money(mv_dec),
                "status": status,
            })

    nav_per_unit: Optional[str] = None
    daily_pnl: Optional[str] = None
    latest_nav_date: Optional[str] = None
    if len(accounts) == 1:
        latest = service.storage.get_latest_nav(accounts[0])
        if latest is not None and hasattr(latest, "exact_decimal"):
            npu = latest.exact_decimal("nav")
            dpnl = latest.exact_decimal("pnl")
            nav_per_unit = _fmt_rate(npu) if npu is not None else None
            daily_pnl = _fmt_money(dpnl) if dpnl is not None else None
            raw_d = getattr(latest, "date", None)
            if raw_d is not None:
                latest_nav_date = raw_d.isoformat() if hasattr(raw_d, "isoformat") else str(raw_d)

    today_iso = date.today().isoformat()
    return _summarize_valuation(
        accounts=accounts,
        as_of_tag=today_iso,
        valuation_date=today_iso,
        lines=lines,
        missing_assets=missing_assets,
        nav_per_unit=nav_per_unit,
        daily_pnl=daily_pnl,
        latest_nav_date=latest_nav_date,
        nav_total_override=None,
    )


def _summarize_valuation(
    *,
    accounts: Sequence[str],
    as_of_tag: str,
    valuation_date: str,
    lines: list[dict[str, Any]],
    missing_assets: list[dict[str, Any]],
    nav_per_unit: Optional[str],
    daily_pnl: Optional[str],
    nav_total_override: Optional[Decimal],
    latest_nav_date: Optional[str] = None,
) -> dict[str, Any]:
    lines.sort(key=lambda item: (item["account_id"], item["broker"], item["asset_id"]))
    valuation_id = _make_valuation_id(as_of_tag, accounts, lines)

    with localcontext() as ctx:
        ctx.prec = _PREC
        total_dec = Decimal("0")
        cash_dec: Optional[Decimal] = None
        mmf_dec: Optional[Decimal] = None
        pending_dec: Optional[Decimal] = None
        cash_unpriced = False
        mmf_unpriced = False
        pending_unpriced = False

        for ln in lines:
            mv = parse_strict_decimal(ln["market_value"], field_name="market_value") if ln["market_value"] is not None else None
            atype = ln["asset_type"]
            aid = str(ln["asset_id"]).upper()
            if mv is not None:
                total_dec += mv
            if atype == AssetType.CASH.value:
                if mv is None:
                    cash_unpriced = True
                else:
                    cash_dec = mv if cash_dec is None else (cash_dec + mv)
            elif atype == AssetType.MMF.value:
                if mv is None:
                    mmf_unpriced = True
                else:
                    mmf_dec = mv if mmf_dec is None else (mmf_dec + mv)
            elif aid == FUTU_PENDING_ASSET_ID:
                if mv is None:
                    pending_unpriced = True
                else:
                    pending_dec = mv if pending_dec is None else (pending_dec + mv)

    if missing_assets:
        total_assets_dec: Optional[Decimal] = None
        status = "partial"
    elif nav_total_override is not None:
        total_assets_dec = nav_total_override
        status = "ok"
    else:
        total_assets_dec = total_dec
        status = "ok"

    return {
        "status": status,
        "valuation_id": valuation_id,
        "valuation_date": valuation_date,
        "accounts": list(accounts),
        "total_assets": _fmt_money(total_assets_dec),
        "currency": "CNY",
        "cash": None if cash_unpriced else _fmt_money(cash_dec),
        "mmf": None if mmf_unpriced else _fmt_money(mmf_dec),
        "pending": None if pending_unpriced else _fmt_money(pending_dec),
        "nav_per_unit": nav_per_unit if len(accounts) == 1 else None,
        "daily_pnl": daily_pnl if len(accounts) == 1 else None,
        "latest_nav_date": latest_nav_date if len(accounts) == 1 else None,
        "missing_assets": missing_assets,
        "composite_nav_supported": False,
        "lines": lines,
    }


# ========== Renderers ==========


def _render_overview_table(envelope: Mapping[str, Any]) -> str:
    d = envelope.get("data") or {}
    return render_key_values([
        ("valuation_id", d.get("valuation_id")),
        ("valuation_date", d.get("valuation_date")),
        ("accounts", d.get("accounts")),
        ("total_assets", d.get("total_assets")),
        ("currency", d.get("currency")),
        ("cash", d.get("cash")),
        ("mmf", d.get("mmf")),
        ("pending", d.get("pending")),
        ("nav_per_unit", d.get("nav_per_unit")),
        ("daily_pnl", d.get("daily_pnl")),
        ("latest_nav_date", d.get("latest_nav_date")),
        ("composite_nav_supported", d.get("composite_nav_supported")),
        ("missing_assets_count", len(d.get("missing_assets") or [])),
    ])


def _render_allocation_table(envelope: Mapping[str, Any]) -> str:
    d = envelope.get("data") or {}
    rows = [
        [r["key"], r.get("label"), r["market_value"], r["weight"]]
        for r in d.get("rows") or []
    ]
    rem = d.get("remainder")
    if isinstance(rem, Mapping) and rem.get("count", 0) > 0:
        rows.append(["<remainder>", f"{rem['count']} other(s)", rem.get("market_value"), rem.get("weight")])
    return render_table(
        ("KEY", "LABEL", "MARKET_VALUE", "WEIGHT"),
        rows,
        right_align_columns=(2, 3),
        empty_message="(no allocation rows)",
    )


def _render_allocation_csv(envelope: Mapping[str, Any]) -> str:
    rows = [
        [r["key"], r.get("label"), r["market_value"], r["weight"]]
        for r in (envelope.get("data") or {}).get("rows") or []
    ]
    return render_csv(("key", "label", "market_value", "weight"), rows)


def _render_detail_table(envelope: Mapping[str, Any]) -> str:
    rows = (envelope.get("data") or {}).get("rows") or []
    headers = ("ACCOUNT", "BROKER", "ASSET_ID", "QTY", "MULT", "PRICE", "CCY", "FX", "VALUE_CNY", "STATUS")
    body = [
        [
            r["account_id"],
            r["broker"],
            r["asset_id"],
            r["quantity"],
            r["multiplier"],
            r["price"],
            r["currency"],
            r["fx_rate"],
            r["market_value"],
            r["status"],
        ]
        for r in rows
    ]
    return render_table(headers, body, right_align_columns=(3, 4, 5, 7, 8), empty_message="(no valuation lines)")


def _render_detail_csv(envelope: Mapping[str, Any]) -> str:
    rows = (envelope.get("data") or {}).get("rows") or []
    headers = (
        "account_id",
        "broker",
        "asset_id",
        "quantity",
        "multiplier",
        "price",
        "currency",
        "price_at",
        "price_source",
        "fx_rate",
        "fx_at",
        "fx_source",
        "market_value",
        "status",
    )
    return render_csv(headers, [[r.get(h) for h in headers] for r in rows])


# ========== Command Handlers ==========


def _cmd_valuation_overview(args: argparse.Namespace, service: Any) -> CommandResult:
    scope = resolve_read_account_scope(args, service)
    as_of = _resolve_as_of_from_args(args)
    if as_of is not None:
        val = _evaluate_historical_as_of(service, scope.accounts, as_of)
    else:
        val = _evaluate_current(
            service,
            scope.accounts,
            offline_only=bool(args.offline_only),
            timeout=int(args.timeout),
        )

    data = {k: v for k, v in val.items() if k not in {"lines", "status"}}
    return CommandResult(
        data=data,
        meta={
            "command": "mino valuation overview",
            "scope_mode": scope.mode,
            "as_of": as_of.isoformat() if as_of else None,
            "offline_only": bool(args.offline_only),
        },
        status=val["status"],
        table_renderer=_render_overview_table,
    )


def _cmd_valuation_allocation(args: argparse.Namespace, service: Any) -> CommandResult:
    scope = resolve_read_account_scope(args, service)
    as_of = _resolve_as_of_from_args(args)
    group_by = str(args.group_by or "").strip().lower()
    if group_by not in _GROUP_BY_CHOICES:
        raise CliError(
            "INVALID_ARGUMENTS",
            f"invalid --group-by {args.group_by!r}; expected one of {', '.join(_GROUP_BY_CHOICES)}",
            exit_code=2,
        )
    top_n = args.top_n
    if top_n is not None and top_n < 1:
        raise CliError("INVALID_ARGUMENTS", "--top-n must be >= 1", exit_code=2)

    if as_of is not None:
        val = _evaluate_historical_as_of(service, scope.accounts, as_of)
    else:
        val = _evaluate_current(
            service,
            scope.accounts,
            offline_only=bool(args.offline_only),
            timeout=int(args.timeout),
        )

    denominator_str = val["total_assets"]
    denominator_dec = (
        parse_strict_decimal(denominator_str, field_name="denominator")
        if denominator_str is not None
        else None
    )

    include_cash = bool(args.include_cash)
    include_pending = bool(args.include_pending)
    buckets: dict[str, dict[str, Any]] = {}
    unpriced: list[dict[str, Any]] = []

    with localcontext() as ctx:
        ctx.prec = _PREC
        for ln in val["lines"]:
            atype = ln["asset_type"]
            aid = str(ln["asset_id"]).upper()
            if not include_cash and atype in {AssetType.CASH.value, AssetType.MMF.value}:
                continue
            if not include_pending and aid == FUTU_PENDING_ASSET_ID:
                continue
            if ln["market_value"] is None:
                unpriced.append({
                    "account_id": ln["account_id"],
                    "broker": ln["broker"],
                    "asset_id": ln["asset_id"],
                    "status": ln["status"],
                })
                continue

            mv = parse_strict_decimal(ln["market_value"], field_name="market_value")
            if group_by == "asset":
                key = str(ln["asset_id"])
                label = str(ln.get("asset_name") or key)
            elif group_by == "asset_type":
                key = atype
                label = atype
            elif group_by == "region":
                key = _infer_region(ln)
                label = key
            elif group_by == "broker":
                key = str(ln["broker"])
                label = key
            elif group_by == "currency":
                key = str(ln["currency"])
                label = key
            else:  # account
                key = str(ln["account_id"])
                label = key

            entry = buckets.get(key)
            if entry is None:
                buckets[key] = {"key": key, "label": label, "mv": mv}
            else:
                entry["mv"] = entry["mv"] + mv

        sorted_buckets = sorted(
            buckets.values(),
            key=lambda b: (-abs(b["mv"]), b["key"]),
        )
        remainder_obj: Optional[dict[str, Any]] = None
        if top_n is not None and len(sorted_buckets) > top_n:
            kept = sorted_buckets[:top_n]
            dropped = sorted_buckets[top_n:]
            rem_mv = sum((b["mv"] for b in dropped), Decimal("0"))
            remainder_obj = {
                "count": len(dropped),
                "market_value": _fmt_money(rem_mv),
                "weight": (
                    _fmt_weight(rem_mv, denominator_dec)
                    if denominator_dec is not None
                    else None
                ),
            }
        else:
            kept = sorted_buckets

        rows_out = [
            {
                "key": b["key"],
                "label": b["label"],
                "market_value": _fmt_money(b["mv"]),
                "weight": (
                    _fmt_weight(b["mv"], denominator_dec)
                    if denominator_dec is not None
                    else None
                ),
            }
            for b in kept
        ]

    return CommandResult(
        data={
            "valuation_id": val["valuation_id"],
            "valuation_date": val["valuation_date"],
            "group_by": group_by,
            "denominator": denominator_str,
            "currency": "CNY",
            "include_cash": include_cash,
            "include_pending": include_pending,
            "rows": rows_out,
            "remainder": remainder_obj,
            "unpriced": unpriced,
        },
        meta={
            "command": "mino valuation allocation",
            "scope_mode": scope.mode,
            "as_of": as_of.isoformat() if as_of else None,
        },
        status=val["status"],
        table_renderer=_render_allocation_table,
        csv_renderer=_render_allocation_csv,
    )


def _cmd_valuation_detail(args: argparse.Namespace, service: Any) -> CommandResult:
    scope = resolve_read_account_scope(args, service)
    as_of = _resolve_as_of_from_args(args)
    if as_of is not None:
        val = _evaluate_historical_as_of(service, scope.accounts, as_of)
    else:
        val = _evaluate_current(
            service,
            scope.accounts,
            offline_only=bool(args.offline_only),
            timeout=int(args.timeout),
        )

    broker_filter = str(args.broker).strip() if args.broker is not None else None
    asset_filter = str(args.asset_id).strip() if args.asset_id is not None else None

    rows = [
        {
            "account_id": ln["account_id"],
            "broker": ln["broker"],
            "asset_id": ln["asset_id"],
            "asset_name": ln["asset_name"],
            "asset_type": ln["asset_type"],
            "quantity": ln["quantity"],
            "multiplier": ln["multiplier"],
            "price": ln["price"],
            "currency": ln["currency"],
            "price_at": ln["price_at"],
            "price_source": ln["price_source"],
            "fx_rate": ln["fx_rate"],
            "fx_at": ln["fx_at"],
            "fx_source": ln["fx_source"],
            "market_value": ln["market_value"],
            "status": ln["status"],
        }
        for ln in val["lines"]
        if (broker_filter is None or ln["broker"].strip() == broker_filter)
        and (asset_filter is None or ln["asset_id"].upper() == asset_filter.upper())
    ]

    return CommandResult(
        data={
            "valuation_id": val["valuation_id"],
            "valuation_date": val["valuation_date"],
            "currency": "CNY",
            "count": len(rows),
            "rows": rows,
        },
        meta={
            "command": "mino valuation detail",
            "scope_mode": scope.mode,
            "as_of": as_of.isoformat() if as_of else None,
        },
        status=val["status"],
        table_renderer=_render_detail_table,
        csv_renderer=_render_detail_csv,
    )


# ========== Schemas & Registration ==========


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource("valuation", "Read-only portfolio valuation overview, allocation weights, and line-item evidence.")
    registry.register_command(
        CommandSchema(
            resource="valuation",
            action="overview",
            description="Portfolio valuation overview (current or historical --as-of). Never sums or averages composite NAV across accounts.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", description="Single account ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("accounts", ("--accounts",), "string", description="Comma-separated account IDs.", mutually_exclusive_group="account_scope"),
                ParameterSpec("group", ("--group",), "string", description="Account group ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("all", ("--all",), "boolean", default=False, description="Include all active accounts.", mutually_exclusive_group="account_scope"),
                ParameterSpec("as_of", ("--as-of",), "date", description="Historical valuation date (YYYY-MM-DD); reads persisted snapshots only."),
                ParameterSpec("offline_only", ("--offline-only",), "boolean", default=False, description="Use local cached prices/FX only (zero network calls)."),
                ParameterSpec("timeout", ("--timeout",), "integer", default=30, description="Network pricing timeout in seconds."),
            ),
            response_schema={
                "type": "object",
                "required": [
                    "valuation_id",
                    "valuation_date",
                    "total_assets",
                    "currency",
                    "cash",
                    "mmf",
                    "pending",
                    "nav_per_unit",
                    "daily_pnl",
                    "missing_assets",
                    "composite_nav_supported",
                ],
            },
            examples=(
                "mino valuation overview --account demo --offline-only --json",
                "mino valuation overview --group grp-core --as-of 2026-08-01 --json",
            ),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="valuation",
            action="allocation",
            description="Portfolio allocation breakdown with net total assets denominator and preserved negative exposures.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", description="Single account ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("accounts", ("--accounts",), "string", description="Comma-separated account IDs.", mutually_exclusive_group="account_scope"),
                ParameterSpec("group", ("--group",), "string", description="Account group ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("all", ("--all",), "boolean", default=False, description="Include all active accounts.", mutually_exclusive_group="account_scope"),
                ParameterSpec("group_by", ("--group-by",), "string", required=True, enum=_GROUP_BY_CHOICES, description="Grouping dimension."),
                ParameterSpec("valuation_id", ("--valuation-id",), "string", description="Optional valuation ID reference."),
                ParameterSpec("as_of", ("--as-of",), "date", description="Historical valuation date (YYYY-MM-DD)."),
                ParameterSpec("top_n", ("--top-n",), "integer", description="Keep top N buckets and fold rest into remainder."),
                ParameterSpec("include_cash", ("--include-cash", "--no-include-cash"), "boolean", default=True, description="Include cash and MMF buckets in displayed rows."),
                ParameterSpec("include_pending", ("--include-pending", "--no-include-pending"), "boolean", default=True, description="Include pending transit rows in displayed rows."),
                ParameterSpec("offline_only", ("--offline-only",), "boolean", default=False, description="Use local cache only."),
                ParameterSpec("timeout", ("--timeout",), "integer", default=30, description="Network timeout in seconds."),
            ),
            response_schema={"type": "object", "required": ["valuation_id", "denominator", "currency", "rows", "remainder", "unpriced"]},
            examples=("mino valuation allocation --account demo --group-by asset --top-n 5 --offline-only --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="valuation",
            action="detail",
            description="Line-by-line valuation evidence including price, FX, multiplier, timestamps, sources, and status.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", description="Single account ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("accounts", ("--accounts",), "string", description="Comma-separated account IDs.", mutually_exclusive_group="account_scope"),
                ParameterSpec("group", ("--group",), "string", description="Account group ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("all", ("--all",), "boolean", default=False, description="Include all active accounts.", mutually_exclusive_group="account_scope"),
                ParameterSpec("valuation_id", ("--valuation-id",), "string", description="Optional valuation ID reference."),
                ParameterSpec("as_of", ("--as-of",), "date", description="Historical valuation date (YYYY-MM-DD)."),
                ParameterSpec("asset_id", ("--asset-id",), "string", description="Filter by asset ID."),
                ParameterSpec("broker", ("--broker",), "string", description="Filter by broker name."),
                ParameterSpec("offline_only", ("--offline-only",), "boolean", default=False, description="Use local cache only."),
                ParameterSpec("timeout", ("--timeout",), "integer", default=30, description="Network timeout in seconds."),
            ),
            response_schema={"type": "object", "required": ["valuation_id", "currency", "count", "rows"]},
            examples=("mino valuation detail --account demo --offline-only --json",),
        )
    )


def register_valuation_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)
    parser = subparsers.add_parser(
        "valuation",
        parents=[shared_parent],
        help="Read-only portfolio valuation overview, allocation, and evidence detail.",
    )
    sub = parser.add_subparsers(dest="action", title="actions", metavar="<action>")

    p_ov = sub.add_parser("overview", parents=[shared_parent], help="Valuation overview.")
    add_read_account_scope_args(p_ov)
    p_ov.add_argument("--as-of", default=None, help="Historical date (YYYY-MM-DD).")
    p_ov.add_argument("--offline-only", action="store_true", default=False, help="Local cache only; zero network calls.")
    p_ov.add_argument("--timeout", type=int, default=30, help="Pricing timeout seconds.")
    p_ov.set_defaults(handler=_cmd_valuation_overview)

    p_al = sub.add_parser("allocation", parents=[shared_parent], help="Allocation weights breakdown.")
    add_read_account_scope_args(p_al)
    p_al.add_argument("--group-by", required=True, choices=_GROUP_BY_CHOICES, help="Grouping dimension.")
    p_al.add_argument("--valuation-id", default=None, help="Optional valuation ID.")
    p_al.add_argument("--as-of", default=None, help="Historical date (YYYY-MM-DD).")
    p_al.add_argument("--top-n", type=int, default=None, help="Keep top N buckets and fold rest into remainder.")
    p_al.add_argument(
        "--include-cash",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include cash and MMF buckets in displayed rows (default: true).",
    )
    p_al.add_argument(
        "--include-pending",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include pending transit rows in displayed rows (default: true).",
    )
    p_al.add_argument("--offline-only", action="store_true", default=False, help="Local cache only.")
    p_al.add_argument("--timeout", type=int, default=30, help="Pricing timeout seconds.")
    p_al.set_defaults(handler=_cmd_valuation_allocation)

    p_dt = sub.add_parser("detail", parents=[shared_parent], help="Line-by-line valuation evidence.")
    add_read_account_scope_args(p_dt)
    p_dt.add_argument("--valuation-id", default=None, help="Optional valuation ID.")
    p_dt.add_argument("--as-of", default=None, help="Historical date (YYYY-MM-DD).")
    p_dt.add_argument("--asset-id", default=None, help="Filter by asset ID.")
    p_dt.add_argument("--broker", default=None, help="Filter by broker name.")
    p_dt.add_argument("--offline-only", action="store_true", default=False, help="Local cache only.")
    p_dt.add_argument("--timeout", type=int, default=30, help="Pricing timeout seconds.")
    p_dt.set_defaults(handler=_cmd_valuation_detail)
