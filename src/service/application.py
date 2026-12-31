"""Service facade for portfolio-management use cases.

This layer gives HTTP, CLI, and future workers one application boundary.
`skill_api.py` remains a caller-facing adapter and is not a service dependency.
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Mapping, Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

from src.pricing.payload import quantize_money
from src.time_utils import remaining_timeout


LOGGER = logging.getLogger(__name__)


def _positive_amount(value: Any) -> bool:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return False
    return amount.is_finite() and amount > 0


def _finite_amount(value: Any) -> bool:
    try:
        return Decimal(str(value)).is_finite()
    except (InvalidOperation, TypeError, ValueError):
        return False


def _utc_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def _pricing_time(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value).strip()
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
            for pattern in ("%Y%m%d%H%M%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    parsed = datetime.strptime(raw, pattern)
                    break
                except ValueError:
                    continue
            if parsed is None:
                return None
    return parsed.replace(tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _non_futu_raw_sort_key(record: Any) -> tuple[str, str, str]:
    fields = getattr(record, "raw_fields", None)
    if not isinstance(fields, Mapping):
        fields = {}
    return (str(fields.get("broker") or "").strip(),
            str(fields.get("asset_id") or "").strip(),
            str(getattr(record, "record_id", "") or "").strip())


class PortfolioService:
    """Application service boundary used by HTTP and other adapters."""

    def __init__(
        self,
        *,
        storage: Optional[Any] = None,
        portfolio: Optional[Any] = None,
        price_fetcher: Optional[Any] = None,
        storage_factory: Optional[Any] = None,
        portfolio_factory: Optional[Any] = None,
        read_service_factory: Optional[Any] = None,
        futu_receipt_service: Optional[Any] = None,
        nav_receipt_service: Optional[Any] = None,
        operation_state_store: Optional[Any] = None,
        quality_service: Optional[Any] = None,
        default_account: Optional[str] = None,
        now_utc_factory: Optional[Any] = None,
        run_date_factory: Optional[Any] = None,
    ):
        self._storage = storage
        self._portfolio = portfolio
        self._price_fetcher = price_fetcher
        self._storage_factory = storage_factory
        self._portfolio_factory = portfolio_factory
        self._read_service_factory = read_service_factory
        self._futu_receipt_service = futu_receipt_service
        self._nav_receipt_service = nav_receipt_service
        self._operation_state_store = operation_state_store
        self._quality_service = quality_service
        self._default_account = default_account
        self._now_utc_factory = now_utc_factory
        self._run_date_factory = run_date_factory

    @property
    def storage(self) -> Any:
        if self._storage is None:
            if self._storage_factory is not None:
                try:
                    self._storage = self._storage_factory(healthcheck=False)
                except TypeError:
                    self._storage = self._storage_factory()
            else:
                from src.storage import create_storage

                self._storage = create_storage()
        return self._storage

    @property
    def portfolio(self) -> Any:
        if self._portfolio is None:
            if self._portfolio_factory is not None:
                self._portfolio = self._portfolio_factory(self.storage)
            else:
                from src.portfolio import PortfolioManager

                if self._price_fetcher is None:
                    self._portfolio = PortfolioManager(self.storage)
                else:
                    self._portfolio = PortfolioManager(self.storage, price_fetcher=self._price_fetcher)
        return self._portfolio

    def _resolve_account(self, account: Optional[str]) -> str:
        if account:
            return account
        if self._default_account:
            return self._default_account
        from src import config

        return config.get_account()

    def _read_service(self, account: str) -> Any:
        portfolio = self.portfolio
        if self._read_service_factory is not None:
            return self._read_service_factory(
                account=account,
                storage=self.storage,
                portfolio=portfolio,
                reporting_service=portfolio.reporting_service,
            )

        from src.app import PortfolioReadService

        return PortfolioReadService(
            account=account,
            storage=self.storage,
            portfolio=portfolio,
            reporting_service=portfolio.reporting_service,
        )

    def health(self) -> Dict[str, Any]:
        return {
            "success": True,
            "status": "ok",
            "service": "portfolio-management",
        }

    def quality_status(self) -> Optional[Dict[str, Any]]:
        if self._quality_service is not None:
            return self._quality_service.read_published()
        from src.app.quality.artifact import QualityArtifactStore

        return QualityArtifactStore().read()

    def refresh_quality_status(self, *, accounts: Any = None) -> Dict[str, Any]:
        from src import config
        from src.app.quality.service import PMQualityService

        normalized = list(accounts or config.get_quality_accounts())
        service = self._quality_service or PMQualityService(self.storage)
        return service.refresh(accounts=normalized)

    def list_accounts(self, *, include_default: bool = True, deadline: float | None = None) -> Dict[str, Any]:
        from src.app import AccountService

        return AccountService(
            storage=self.storage,
            default_account=self._resolve_account(None),
        ).list_accounts(include_default=include_default, **(
            {'deadline': deadline} if deadline is not None else {}
        ))

    def list_nav_accounts(self, *, include_default: bool = False) -> Dict[str, Any]:
        from src.app import AccountService

        return AccountService(
            storage=self.storage,
            default_account=self._resolve_account(None),
        ).list_nav_accounts(include_default=include_default)

    def audit_nav_history_duplicates(self, *, account: Optional[str] = None) -> Dict[str, Any]:
        audit = getattr(self.storage, "audit_nav_history_duplicates", None)
        if not callable(audit):
            return {"success": False, "error": "storage does not support nav_history duplicate audit"}
        return audit(account=account)

    def multi_account_overview(
        self,
        *,
        accounts: Any = None,
        price_timeout: int = 30,
        include_details: bool = False,
    ) -> Dict[str, Any]:
        from src.app import AccountService

        return AccountService(
            storage=self.storage,
            default_account=self._resolve_account(None),
            full_report_func=self.full_report,
        ).multi_account_overview(
            accounts=accounts,
            price_timeout=price_timeout,
            include_details=include_details,
        )

    def get_holdings(
        self,
        *,
        account: Optional[str] = None,
        include_cash: bool = True,
        group_by_market: bool = False,
        include_price: bool = False,
    ) -> Dict[str, Any]:
        try:
            return self._read_service(self._resolve_account(account)).get_holdings(
                include_cash=include_cash,
                group_by_market=group_by_market,
                include_price=include_price,
            )
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_valuation_evidence(
        self,
        *,
        accounts: Any,
        supplemental_codes: Any = None,
        price_timeout: int = 30,
        holdings_scope: str = "all",
    ) -> Dict[str, Any]:
        request_deadline = time.monotonic() + max(0.0, float(price_timeout))
        normalized_accounts = list(
            dict.fromkeys(
                str(item or "").strip().lower()
                for item in (accounts or [])
                if str(item or "").strip()
            )
        )
        normalized_codes = list(
            dict.fromkeys(
                str(item or "").strip()
                for item in (supplemental_codes or [])
                if str(item or "").strip()
            )
        )
        if not normalized_accounts:
            return {
                "success": False,
                "error_code": "INPUT_ERROR",
                "error": "accounts must contain at least one account",
            }
        if len(normalized_accounts) > 20:
            return {
                "success": False,
                "error_code": "INPUT_ERROR",
                "error": "accounts must contain at most 20 accounts",
            }
        if len(normalized_codes) > 500:
            return {
                "success": False,
                "error_code": "INPUT_ERROR",
                "error": "supplemental_codes must contain at most 500 codes",
            }
        if holdings_scope not in {"all", "non_futu"}:
            return {"success": False, "error_code": "INPUT_ERROR", "error": "holdings_scope must be all or non_futu"}
        if holdings_scope == "non_futu" and normalized_codes:
            return {"success": False, "error_code": "INPUT_ERROR", "error": "non_futu scope does not accept supplemental_codes"}

        if holdings_scope == "all":
            try:
                account_result = self.list_accounts(include_default=True, deadline=request_deadline)
                remaining_timeout(request_deadline, float('inf'))
            except Exception as exc:
                return {
                    "success": False, "error_code": "PM_SERVICE_UNAVAILABLE",
                    "error": f"account discovery unavailable: {exc}",
                }
            if account_result.get("success") is False:
                return {
                    "success": False,
                    "error_code": "PM_SERVICE_UNAVAILABLE",
                    "error": (
                        account_result.get("error")
                        or f"account discovery unavailable: {account_result.get('warnings')}"
                    ),
                }
            available_accounts = {
                str(item or "").strip().lower()
                for item in (account_result.get("accounts") or [])
                if str(item or "").strip()
            }
            unknown = [account for account in normalized_accounts if account not in available_accounts]
            if unknown:
                if account_result.get('warnings'):
                    return {
                        "success": False, "error_code": "PM_SERVICE_UNAVAILABLE",
                        "error": f"account discovery incomplete: {account_result['warnings']}",
                    }
                return {
                    "success": False,
                    "error_code": "INPUT_ERROR",
                    "error": f"unknown accounts: {', '.join(unknown)}",
                }

        from src.app.run_quote_pool import RunQuotePool

        pool = RunQuotePool()
        account_items: list[Dict[str, Any]] = []
        holdings: list[Dict[str, Any]] = []
        quotes_by_identity: Dict[tuple[str, str], Dict[str, Any]] = {}
        warnings: list[str] = []
        holdings_by_account: Dict[str, list[Any]] = {}
        source_read_times: Dict[str, datetime] = {}
        filter_counts: Dict[str, Dict[str, int]] = {}
        broker_inventory: Dict[str, Dict[str, Any]] = {}
        source_rows: Dict[str, list[Dict[str, Any]]] = {}
        included_source: Dict[str, Dict[tuple[str, str], Dict[str, Any]]] = {}
        filter_warnings: Dict[str, list[str]] = {}
        pending_accounts: list[str] = []
        for account in normalized_accounts:
            if time.monotonic() >= request_deadline:
                account_items.append(
                    {
                        "account": account,
                        "status": "deadline_exceeded",
                        "holdings": [],
                        "quotes": [],
                        "warnings": [
                            f"{account}: 全局 deadline 前未读取账户持仓"
                        ],
                    }
                )
                continue
            try:
                if holdings_scope == "non_futu":
                    from src.app.holdings_validation import holding_broker_scope

                    raw_records = list(self.storage.get_raw_holdings(account=account, deadline=request_deadline))
                    remaining_timeout(request_deadline, float('inf'))
                    expected_source = str(getattr(self.storage, "backend_name", "feishu") or "feishu").strip()
                    read_at = raw_records[0].fetched_at if raw_records else datetime.now(timezone.utc)
                    if _utc_time(read_at) is None or any(
                        record.fetched_at != read_at or record.source != expected_source
                        for record in raw_records
                    ):
                        raise ValueError("holdings source read provenance is incomplete")
                    source_read_times[account] = read_at
                    counts = {
                        "source_rows": len(raw_records), "included": 0,
                        "zero_quantity": 0, "excluded_futu": 0,
                        "excluded_unknown_broker": 0, "unsupported": 0,
                    }
                    broker_rows: Dict[tuple[str, str], int] = {}
                    selected = []
                    source_rows[account] = []
                    raw_records = sorted(raw_records, key=_non_futu_raw_sort_key)
                    for record in raw_records:
                        fields = getattr(record, "raw_fields", None)
                        if (
                            not str(getattr(record, "record_id", "") or "").strip()
                            or not isinstance(fields, dict)
                            or str(fields.get("account") or "").strip() != account
                        ):
                            raise ValueError("holdings source returned an incomplete or cross-account row")
                        broker = fields.get("broker") if isinstance(fields.get("broker"), str) else ""
                        classification = holding_broker_scope(broker)
                        broker_rows[(broker, classification)] = broker_rows.get((broker, classification), 0) + 1
                        source_rows[account].append({
                            "record_id": record.record_id,
                            "broker": broker,
                            "classification": classification,
                            "source_read_at_utc": read_at.isoformat(),
                            "record_updated_at": str(fields.get("updated_at")) if fields.get("updated_at") not in (None, "") else "unknown",
                        })
                        if classification == "futu":
                            counts["excluded_futu"] += 1
                        elif classification == "unknown":
                            counts["excluded_unknown_broker"] += 1
                        else:
                            selected.append(record)
                    account_holdings = list(self.storage.convert_raw_holdings(selected))
                    if len(account_holdings) != len(selected):
                        raise ValueError("holdings conversion lost source rows")
                    included_source[account] = {}
                    for record, holding in zip(selected, account_holdings):
                        if (
                            holding.record_id != record.record_id
                            or holding.account != account
                            or holding.broker != str(record.raw_fields.get("broker") or "").strip()
                            or holding.asset_id != str(record.raw_fields.get("asset_id") or "").strip()
                        ):
                            raise ValueError("holdings conversion changed source identity")
                        included_source[account][(holding.broker, holding.asset_id)] = {
                            "source_read_at_utc": read_at.isoformat(),
                            "record_updated_at": str(record.raw_fields.get("updated_at")) if record.raw_fields.get("updated_at") not in (None, "") else "unknown",
                            "record_id": record.record_id,
                        }
                    nonzero_holdings = []
                    for holding in account_holdings:
                        if holding.quantity == 0:
                            counts["zero_quantity"] += 1
                        elif getattr(holding.asset_type, "value", holding.asset_type) == "option":
                            counts["unsupported"] += 1
                        else:
                            nonzero_holdings.append(holding)
                    account_holdings = nonzero_holdings
                    counts["included"] = len(account_holdings)
                    filter_counts[account] = counts
                    broker_inventory[account] = {
                        "source": expected_source,
                        "source_rows": len(raw_records),
                        "read_at_utc": read_at.isoformat(),
                        "brokers": [
                            {"broker": broker, "classification": classification, "row_count": count}
                            for (broker, classification), count in sorted(broker_rows.items())
                        ],
                    }
                    filter_warnings[account] = []
                    if counts["excluded_unknown_broker"]:
                        filter_warnings[account].append(
                            f"{account}: unknown broker on {counts['excluded_unknown_broker']} Holdings row(s)"
                        )
                else:
                    account_holdings = [
                        holding for holding in self.storage.get_holdings(account=account, deadline=request_deadline)
                        if getattr(holding.asset_type, "value", holding.asset_type) != "option"
                    ]
                remaining_timeout(request_deadline, float('inf'))
            except Exception as exc:
                account_items.append(
                    {
                        "account": account,
                        "status": "deadline_exceeded" if isinstance(exc, TimeoutError) and time.monotonic() >= request_deadline else "unavailable",
                        "holdings": [],
                        "quotes": [],
                        "warnings": [f"{account}: holdings read unavailable: {exc}"],
                        "diagnostics": [{"stage": getattr(exc, 'stage', 'holdings_read'), "error": str(exc)}],
                    }
                )
                source_rows.pop(account, None)
                source_read_times.pop(account, None)
                filter_counts.pop(account, None)
                broker_inventory.pop(account, None)
                continue
            holdings_by_account[account] = account_holdings
            pending_accounts.append(account)

        shared_prices: Dict[str, Any] = {}
        shared_price_warnings: list[str] = []
        scoped_fetcher = None
        if holdings_scope == "non_futu" and pending_accounts and any(holdings_by_account.values()):
            from src.price_fetcher import PriceFetcher

            scoped_fetcher = PriceFetcher(storage=self.storage, cache_writes=False)
        if pending_accounts and time.monotonic() < request_deadline and (
            holdings_scope == "all" or normalized_codes or any(holdings_by_account.values())
        ):
            all_holdings = [
                holding
                for account in pending_accounts
                for holding in holdings_by_account[account]
            ]
            price_holdings = all_holdings
            if holdings_scope == "non_futu":
                price_holdings = []
                for holding in all_holdings:
                    asset_type = getattr(holding.asset_type, "value", holding.asset_type)
                    if asset_type in {"cash", "mmf"} and str(holding.currency).upper() == "CNY":
                        shared_prices[holding.asset_id] = {
                            "code": holding.asset_id, "price": 1.0, "cny_price": 1.0,
                            "exchange_rate": 1.0, "currency": "CNY",
                            "source": "fixed_identity",
                        }
                    else:
                        price_holdings.append(holding)
            if price_holdings or holdings_scope == "all":
                fetch_kwargs = {}
                if scoped_fetcher is not None:
                    fetch_kwargs["price_fetcher"] = scoped_fetcher
                fetched_prices, shared_price_warnings = self.portfolio.fetch_price_snapshot(
                    holdings=price_holdings,
                    supplemental_codes=normalized_codes,
                    price_timeout_seconds=price_timeout,
                    run_quote_pool=pool,
                    deadline=request_deadline,
                    **fetch_kwargs,
                )
                shared_prices.update(fetched_prices)
        elif pending_accounts and time.monotonic() >= request_deadline:
            shared_price_warnings = [
                f"持仓读取后总预算耗尽（{price_timeout}秒）；未启动报价获取"
            ]

        if holdings_scope == "non_futu":
            foreign_currencies = {
                str(holding.currency or "").upper()
                for account in pending_accounts
                for holding in holdings_by_account[account]
                if str(holding.currency or "").upper() != "CNY"
            }
            rates: Dict[str, float] = {}
            fx_evidence: Dict[str, Any] = {}
            if foreign_currencies and time.monotonic() >= request_deadline:
                shared_price_warnings.append("FX evidence unavailable: request deadline exceeded before FX")
            elif foreign_currencies:
                try:
                    fx_service = scoped_fetcher.fx_service
                    rates, fx_evidence = fx_service.fetch_exchange_rates_with_evidence(
                        deadline=request_deadline
                    )
                except Exception as exc:
                    shared_price_warnings.append(f"scoped FX evidence unavailable: {exc}")
            for payload in shared_prices.values():
                if not isinstance(payload, dict):
                    continue
                currency = str(payload.get("currency") or "CNY").upper()
                if currency == "CNY":
                    continue
                rate_key = f"{currency}CNY"
                moment = _utc_time(fx_evidence.get("observed_at_utc"))
                source = (fx_evidence.get("sources") or {}).get(rate_key)
                fx_valid = (
                    _positive_amount(rates.get(rate_key))
                    and isinstance(source, str) and bool(source.strip())
                    and fx_evidence.get("is_stale") is False
                    and moment is not None
                    and 0 <= (datetime.now(timezone.utc) - moment).total_seconds() < 86400
                )
                payload["fx_evidence"] = {
                    "source": source or "unknown",
                    "observed_at_utc": fx_evidence.get("observed_at_utc"),
                    "cache_status": fx_evidence.get("cache_status") or "unavailable",
                    "is_stale": bool(fx_evidence.get("is_stale", True)),
                }
                if fx_valid and _positive_amount(payload.get("price")):
                    payload["exchange_rate"] = rates[rate_key]
                    payload["cny_price"] = quantize_money(
                        Decimal(str(payload["price"])) * Decimal(str(rates[rate_key]))
                    )
                else:
                    payload["exchange_rate"] = None
                    payload["cny_price"] = None

        for account in pending_accounts:
            try:
                item = self._read_service(account).build_valuation_evidence(
                    supplemental_codes=normalized_codes,
                    price_timeout_seconds=price_timeout,
                    deadline=request_deadline,
                    holdings=holdings_by_account[account],
                    price_snapshot=shared_prices,
                    price_warnings=shared_price_warnings,
                )
            except Exception as exc:
                item = {
                    "account": account,
                    "status": "unavailable",
                    "holdings": [],
                    "quotes": [],
                    "warnings": [f"{account}: {exc}"],
                }
            if holdings_scope == "non_futu":
                item["holding_counts"] = filter_counts[account]
                item["warnings"] = list(item.get("warnings") or []) + filter_warnings[account]
                if item.get("account") != account:
                    item = {
                        "account": account, "status": "unavailable", "holdings": [],
                        "quotes": [], "holding_counts": filter_counts[account],
                        "warnings": [f"{account}: valuation returned a different account"],
                    }
                for quote in item.get("quotes") or []:
                    code = str(quote.get("code") or "").strip()
                    payload = shared_prices.get(code) or shared_prices.get(code.upper())
                    if not isinstance(payload, dict):
                        payload = {}
                    quote["fetched_at_utc"] = (
                        moment.isoformat() if (moment := _pricing_time(payload.get("fetched_at"))) else None
                    )
                    quote["cache_expires_at_utc"] = (
                        moment.isoformat() if (moment := _pricing_time(payload.get("expires_at"))) else None
                    )
                    quote["fx_evidence"] = payload.get("fx_evidence")
                    source = str(payload.get("source") or "")
                    market_raw = (
                        payload.get("time") if source in {"tencent", "tencent_batch"}
                        else payload.get("nav_date") if source in {"tencent_jj", "eastmoney"}
                        else None
                    )
                    quote["market_as_of"] = (
                        (moment.isoformat() if (moment := _pricing_time(market_raw)) else "invalid")
                        if market_raw not in (None, "") else "unknown"
                    )
                expected = {
                    (account, holding.broker, holding.asset_id)
                    for holding in holdings_by_account[account]
                }
                actual = set()
                for row in item.get("holdings") or []:
                    identity = (row.get("account"), row.get("broker"), row.get("code"))
                    actual.add(identity)
                    row.update(included_source[account].get((row.get("broker"), row.get("code")), {}))
                if actual != expected or len(item.get("holdings") or []) != len(expected):
                    item["warnings"].append(f"{account}: valuation holdings differ from raw source slice")
                    if item.get("status") == "complete":
                        item["status"] = "partial"
                filter_counts[account]["unsupported"] += sum(
                    1 for row in item.get("holdings") or []
                    if not _finite_amount(row.get("market_value_cny"))
                ) + len(expected - actual)
                if filter_warnings[account] and item.get("status") == "complete":
                    item["status"] = "partial"
            account_items.append(item)

        account_order = {
            account: index
            for index, account in enumerate(normalized_accounts)
        }
        account_items.sort(
            key=lambda item: account_order.get(str(item.get("account") or ""), len(account_order))
        )
        for item in account_items:
            holdings.extend(
                dict(row)
                for row in (item.get("holdings") or [])
                if isinstance(row, dict)
            )
            for quote in item.get("quotes") or []:
                if not isinstance(quote, dict):
                    continue
                identity = (
                    str(quote.get("code") or "").strip().upper(),
                    str(quote.get("currency") or "").strip().upper(),
                )
                if identity[0]:
                    quotes_by_identity.setdefault(identity, dict(quote))
            warnings.extend(str(value) for value in (item.get("warnings") or []) if str(value).strip())

        statuses = {str(item.get("status") or "") for item in account_items}
        status = (
            "unavailable"
            if statuses == {"unavailable"}
            else ("complete" if statuses <= {"complete"} else "partial")
        )
        observed_at = datetime.now(timezone.utc).isoformat()
        result = {
            "schema_version": "portfolio.valuation_evidence.v1",
            "success": True,
            "status": status,
            "scope": {
                "accounts": normalized_accounts,
                "supplemental_codes": normalized_codes,
                "reporting_currency": "CNY",
                **({
                    "holdings_scope": "non_futu",
                    "holding_counts": filter_counts,
                    "broker_inventory": broker_inventory,
                } if holdings_scope == "non_futu" else {}),
            },
            "snapshot": {
                "snapshot_id": f"valuation-{uuid4().hex}",
                "observed_at": observed_at,
                "quote_pool": pool.summary(),
                "deadline_seconds": price_timeout,
                "deadline_exceeded": time.monotonic() >= request_deadline,
            },
            "holdings": holdings,
            "quotes": list(quotes_by_identity.values()),
            "account_status": [
                {
                    "account": item.get("account"),
                    "status": item.get("status"),
                    "warnings": list(item.get("warnings") or []),
                    "diagnostics": list(item.get("diagnostics") or []),
                    **({"holding_counts": item.get("holding_counts")} if holdings_scope == "non_futu" else {}),
                    **({"source_rows": source_rows.get(str(item.get("account")), [])} if holdings_scope == "non_futu" else {}),
                }
                for item in account_items
            ],
            "warnings": list(dict.fromkeys(warnings)),
        }
        if holdings_scope == "non_futu":
            result["quotes"].sort(key=lambda q: (str(q.get("code") or "").upper(), str(q.get("currency") or "").upper()))
            freshness = self._non_futu_valuation_freshness(result, source_read_times)
            result["quality_issues"] = freshness.pop("row_issues")
            result["freshness"] = freshness
            result["retrieved_at_utc"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            if result["status"] == "complete" and freshness["trust_status"] != "trusted":
                result["status"] = "partial"
            if result["status"] == "complete" and freshness["status"] != "fresh":
                result["status"] = "partial"
        return result

    def _non_futu_valuation_freshness(
        self, result: Dict[str, Any], source_read_times: Dict[str, datetime]
    ) -> Dict[str, Any]:
        accounts = result["scope"]["accounts"]
        holdings = result["holdings"]
        quotes = {(str(row.get("code") or "").upper(), str(row.get("currency") or "").upper()): row for row in result["quotes"]}
        required = ["pm.holdings_feishu"]
        if any(str(row.get("asset_type") or "").lower() not in {"cash", "mmf"} for row in holdings):
            required.append("pm.prices")
        if any(str(row.get("currency") or "").upper() != "CNY" for row in holdings):
            required.append("pm.fx")
        reasons: set[str] = set()
        observed: list[datetime] = []
        row_issues: list[Dict[str, str]] = []
        now = datetime.now(timezone.utc)
        for account in accounts:
            moment = source_read_times.get(account)
            if moment is None or not 0 <= (now - moment).total_seconds() <= 300:
                reasons.add("HOLDINGS_FRESH_READ_UNAVAILABLE")
            else:
                observed.append(moment)
        for row in holdings:
            if row.get("quantity") in (None, 0, "0"):
                continue
            row_reasons: set[str] = set()
            try:
                market_value = Decimal(str(row.get("market_value_cny")))
            except (InvalidOperation, TypeError, ValueError):
                market_value = Decimal("NaN")
            if not market_value.is_finite():
                row_reasons.add("INCLUDED_VALUE_MISSING")
            currency = str(row.get("currency") or "").upper()
            asset_type = str(row.get("asset_type") or "").lower()
            quote = quotes.get((str(row.get("code") or "").upper(), currency))
            fixed_cny = currency == "CNY" and asset_type in {"cash", "mmf"}
            if fixed_cny:
                try:
                    fixed_valid = bool(quote) and Decimal(str(quote.get("price_native"))) == 1 and Decimal(str(quote.get("price_cny"))) == 1
                except (InvalidOperation, TypeError, ValueError):
                    fixed_valid = False
                if not fixed_valid:
                    row_reasons.add("INCLUDED_FIXED_IDENTITY_INVALID")
            else:
                if (
                    not quote
                    or not _positive_amount(quote.get("price_native"))
                    or not _positive_amount(quote.get("price_cny"))
                    or str(quote.get("source") or "").strip().lower()
                    in {"", "unknown", "unavailable", "cache_fallback"}
                    or quote.get("is_stale")
                ):
                    row_reasons.add("INCLUDED_QUOTE_INVALID")
                if quote:
                    if quote.get("is_from_cache"):
                        expiry = _utc_time(quote.get("cache_expires_at_utc"))
                        if expiry is None or expiry <= now:
                            row_reasons.add("INCLUDED_QUOTE_CACHE_INVALID")
                    else:
                        fetched = _utc_time(quote.get("fetched_at_utc"))
                        if fetched is None or not 0 <= (now - fetched).total_seconds() <= 300:
                            row_reasons.add("INCLUDED_QUOTE_TIME_INVALID")
                        else:
                            observed.append(fetched)
                    market_as_of = quote.get("market_as_of")
                    if market_as_of not in (None, "unknown"):
                        market_time = _utc_time(market_as_of)
                        if market_time is None or not 0 <= (now - market_time).total_seconds() <= 7 * 86400:
                            row_reasons.add("INCLUDED_MARKET_TIME_INVALID")
                    if currency != "CNY":
                        fx = quote.get("fx_evidence") or {}
                        fx_time = _utc_time(fx.get("observed_at_utc"))
                        if (
                            not _positive_amount(quote.get("exchange_rate_to_cny"))
                            or not str(fx.get("source") or "").strip()
                            or fx.get("source") == "unknown"
                            or fx.get("is_stale") is not False
                            or fx.get("cache_status") == "stale_fallback"
                            or fx_time is None
                            or not 0 <= (now - fx_time).total_seconds() < 86400
                        ):
                            row_reasons.add("INCLUDED_FX_MISSING")
                        else:
                            observed.append(fx_time)
            for reason in sorted(row_reasons):
                row_issues.append({
                    "account": str(row.get("account") or ""),
                    "broker": str(row.get("broker") or ""),
                    "code": str(row.get("code") or ""),
                    "reason_code": reason,
                })
            reasons.update(row_reasons)
        if any(item.get("status") != "complete" for item in result["account_status"]):
            reasons.add("SCOPED_ACCOUNT_PARTIAL")
        if result["snapshot"]["deadline_exceeded"]:
            reasons.add("SCOPED_DEADLINE_EXCEEDED")
        return {
            "status": "fresh" if not reasons else "unknown",
            "trust_status": "trusted" if not reasons else "partial",
            "observed_at_utc": min(observed).isoformat().replace("+00:00", "Z") if observed else None,
            "dataset_ids": required,
            "reason_codes": sorted(reasons),
            "row_issues": row_issues,
        }

    def get_cash(self, *, account: Optional[str] = None) -> Dict[str, Any]:
        from src.app import CashService

        return CashService(self.storage).get_cash(self._resolve_account(account))

    def get_cash_flows(self, *, account: str) -> Dict[str, Any]:
        from src.app.cash_flow_read import read_cash_flows

        resolved = self._resolve_account(account)
        try:
            return read_cash_flows(self.storage, resolved)
        except Exception:
            LOGGER.exception("pm_cash_flow_read_failed")
            return {"success": False, "error_code": "PM_SERVICE_UNAVAILABLE",
                    "error": "cash flow source unavailable"}

    def _run_futu_holdings_sync(
        self,
        *,
        account: Optional[str] = None,
        dry_run: bool = True,
        confirm: bool = False,
        allow_empty_stock_snapshot: bool = False,
    ) -> Dict[str, Any]:
        from src import config
        from src.app import FutuBalanceSyncService
        from src.process_lock import futu_full_sync_lock_key, process_lock

        resolved_account = self._resolve_account(account)
        if allow_empty_stock_snapshot and (dry_run or not confirm):
            return {
                "success": False,
                "status": "failed",
                "error_code": "EMPTY_SNAPSHOT_OVERWRITE_FORBIDDEN",
                "account": resolved_account,
                "broker": "富途",
                "dry_run": dry_run,
                "error": "allow-empty-stock-snapshot is only permitted on confirmed write (dry_run=False, confirm=True)",
            }
        raw_profiles = config.get("futu.profiles")
        if isinstance(raw_profiles, dict) and raw_profiles:
            try:
                config.validate_unique_futu_profile(resolved_account, require_real_env=False)
            except config.FutuProfileConflictError as exc:
                return {
                    "success": False,
                    "status": "failed",
                    "error_code": "FUTU_PROFILE_CONFLICT",
                    "account": resolved_account,
                    "broker": "富途",
                    "dry_run": dry_run,
                    "error": str(exc),
                }
            except (ValueError, TypeError) as exc:
                return {
                    "success": False,
                    "status": "failed",
                    "error_code": "FUTU_PROFILE_NOT_CONFIGURED",
                    "account": resolved_account,
                    "broker": "富途",
                    "dry_run": dry_run,
                    "error": str(exc),
                }
        try:
            with process_lock(futu_full_sync_lock_key(resolved_account)):
                result = FutuBalanceSyncService(self.storage).sync_portfolio(
                    account=resolved_account,
                    dry_run=dry_run,
                    confirm=confirm,
                    allow_empty_stock_snapshot=allow_empty_stock_snapshot,
                )
        except Exception as exc:
            return {
                "success": False,
                "status": "failed",
                "account": resolved_account,
                "broker": "富途",
                "dry_run": dry_run,
                "error": str(exc),
            }
        return dict(result)

    def _attach_futu_sync_receipt(
        self,
        result: Dict[str, Any],
    ) -> Dict[str, Any]:
        from src import config
        from src.app.futu_sync_receipt_service import FutuSyncReceiptService

        if bool(result.get("dry_run", True)):
            result["receipt"] = {
                "success": True,
                "status": "skipped",
                "channel": "feishu",
                "bot": "mino",
                "reason": "dry_run",
            }
            return result
        try:
            notifications_enabled = config.feishu_notifications_enabled()
        except ValueError as exc:
            result["receipt"] = {
                "success": False,
                "status": "failed",
                "delivery_state": "failed",
                "channel": "feishu",
                "error": str(exc),
            }
            return result
        if not notifications_enabled:
            result["receipt"] = {
                "success": True,
                "status": "skipped",
                "channel": "feishu",
                "reason": "notifications_disabled",
            }
            return result
        receipt_service = self._futu_receipt_service or FutuSyncReceiptService()
        result["receipt"] = receipt_service.send(result)
        return result

    def _run_futu_cash_mmf_sync(
        self,
        *,
        account: Optional[str] = None,
        dry_run: bool = True,
        confirm: bool = False,
    ) -> Dict[str, Any]:
        from src import config
        from src.app import FutuBalanceSyncService
        from src.process_lock import futu_full_sync_lock_key, process_lock

        resolved_account = self._resolve_account(account)
        if not dry_run and not confirm:
            return {
                "success": False,
                "status": "failed",
                "account": resolved_account,
                "broker": "富途",
                "scope": "cash-mmf",
                "dry_run": dry_run,
                "error": "Futu cash/MMF write requires confirm=True",
            }
        raw_profiles = config.get("futu.profiles")
        if isinstance(raw_profiles, dict) and raw_profiles:
            try:
                config.validate_unique_futu_profile(resolved_account, require_real_env=False)
            except config.FutuProfileConflictError as exc:
                return {
                    "success": False,
                    "status": "failed",
                    "error_code": "FUTU_PROFILE_CONFLICT",
                    "account": resolved_account,
                    "broker": "富途",
                    "scope": "cash-mmf",
                    "dry_run": dry_run,
                    "error": str(exc),
                }
            except (ValueError, TypeError) as exc:
                return {
                    "success": False,
                    "status": "failed",
                    "error_code": "FUTU_PROFILE_NOT_CONFIGURED",
                    "account": resolved_account,
                    "broker": "富途",
                    "scope": "cash-mmf",
                    "dry_run": dry_run,
                    "error": str(exc),
                }
        try:
            with process_lock(futu_full_sync_lock_key(resolved_account)):
                result = FutuBalanceSyncService(self.storage).sync_cash_and_mmf(
                    account=resolved_account,
                    dry_run=dry_run,
                )
        except Exception as exc:
            return {
                "success": False,
                "status": "failed",
                "account": resolved_account,
                "broker": "富途",
                "scope": "cash-mmf",
                "dry_run": dry_run,
                "error": str(exc),
            }
        payload = dict(result)
        payload["scope"] = "cash-mmf"
        payload.setdefault(
            "status",
            "dry_run" if dry_run else ("written" if payload.get("success") else "failed"),
        )
        return payload

    def sync_futu_cash_mmf(
        self,
        *,
        account: Optional[str] = None,
        dry_run: bool = True,
        confirm: bool = False,
    ) -> Dict[str, Any]:
        if not dry_run and not confirm:
            resolved_account = self._resolve_account(account)
            return {
                "success": False,
                "status": "failed",
                "account": resolved_account,
                "broker": "富途",
                "scope": "cash-mmf",
                "dry_run": dry_run,
                "error": "Futu cash/MMF write requires confirm=True",
                "receipt": {
                    "success": True,
                    "status": "skipped",
                    "channel": "feishu",
                    "bot": "mino",
                    "reason": "confirmation_required",
                },
            }
        result = self._run_futu_cash_mmf_sync(
            account=account,
            dry_run=dry_run,
            confirm=confirm,
        )
        return self._attach_futu_sync_receipt(result)

    def sync_futu_holdings(
        self,
        *,
        account: Optional[str] = None,
        dry_run: bool = True,
        confirm: bool = False,
        allow_empty_stock_snapshot: bool = False,
    ) -> Dict[str, Any]:
        result = self._run_futu_holdings_sync(
            account=account,
            dry_run=dry_run,
            confirm=confirm,
            allow_empty_stock_snapshot=allow_empty_stock_snapshot,
        )
        return self._attach_futu_sync_receipt(result)

    @property
    def operation_state_store(self):
        if self._operation_state_store is None:
            from src.app.operation_state import OperationStateStore

            self._operation_state_store = OperationStateStore()
        return self._operation_state_store

    def accept_futu_holdings_refresh(self, *, account: str, request_id: str, source: str = "om_durable") -> dict[str, Any]:
        from src import config
        from src.app.operation_state._futu_refresh_mixin import FutuRefreshInflightConflictError

        try:
            config.validate_unique_futu_profile(account, require_real_env=(source == "manual_cli"))
        except config.FutuProfileConflictError as exc:
            return {"success": False, "error_code": "FUTU_PROFILE_CONFLICT", "error": str(exc)}
        except (ValueError, TypeError) as exc:
            return {"success": False, "error_code": "INPUT_ERROR", "error": str(exc)}
        try:
            self.operation_state_store.accept_futu_refresh(account=account, request_id=request_id, source=source)
        except FutuRefreshInflightConflictError as exc:
            return {
                "success": False,
                "error_code": "SYNC_INFLIGHT_CONFLICT",
                "error": str(exc),
                "inflight_request_id": exc.inflight_request_id,
                "inflight_status": exc.inflight_state,
            }
        except Exception:
            LOGGER.exception("pm_futu_refresh_admission_failed")
            return {"success": False, "error_code": "PM_SERVICE_UNAVAILABLE",
                    "error": "durable refresh admission unavailable"}
        return {"success": True, "status": "accepted", "account": account, "request_id": request_id}

    def refresh_futu_holdings(self, *, account: str, request_id: str) -> Dict[str, Any]:
        """Run a fresh-state full sync; the durable worker settles change receipts."""
        try:
            result = self._run_futu_holdings_sync(
                account=account,
                dry_run=False,
                confirm=True,
                allow_empty_stock_snapshot=False,
            )
        except Exception:
            LOGGER.exception(
                "pm_futu_refresh_failed account=%s request_id=%s",
                account,
                request_id,
            )
            return {"success": False, "status": "failed", "account": account}
        LOGGER.info(
            "pm_futu_refresh_completed account=%s request_id=%s success=%s status=%s",
            account,
            request_id,
            bool(result.get("success")),
            str(result.get("status") or "unknown"),
        )
        return result

    def get_nav(self, *, account: Optional[str] = None, days: int = 30) -> Dict[str, Any]:
        from src.app.nav_payload import format_nav_history_item, format_nav_payload

        try:
            navs = self.storage.get_nav_history(
                self._resolve_account(account), days=days, fresh=True
            )
            if not navs:
                return {"success": False, "message": "无净值记录"}
            return {
                "success": True,
                "latest": format_nav_payload(navs[-1]),
                "history": [format_nav_history_item(nav) for nav in navs],
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_capital_facts(
        self,
        *,
        account: Optional[str] = None,
        period: str,
        as_of_month: str,
    ) -> Dict[str, Any]:
        from src.app import CapitalFactsService

        try:
            return CapitalFactsService(storage=self.storage).get(
                account=self._resolve_account(account),
                period=period,
                as_of_month=as_of_month,
            )
        except Exception as exc:
            return {"success": False, "status": "failed", "error": str(exc)}

    def record_nav(
        self,
        *,
        account: Optional[str] = None,
        price_timeout: int = 30,
        dry_run: bool = True,
        confirm: bool = False,
        overwrite_existing: bool = False,
        use_bulk_persist: bool = False,
        run_id: Optional[str] = None,
        nav_date: Optional[Any] = None,
        snapshot: Optional[Dict[str, Any]] = None,
        reason: Optional[str] = None,
        expected_plan_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        from src.app import AccountNavRecorderService
        from src.run_id import new_run_id

        if overwrite_existing:
            raw_acct = str(account or "").strip()
            raw_date = str(nav_date or "").strip() if nav_date is not None else ""
            if not raw_acct or "," in raw_acct or not raw_date or raw_date == "auto":
                return {
                    "success": False,
                    "status": "failed",
                    "error_code": "NAV_OVERWRITE_SCOPE_INVALID",
                    "error": "NAV overwrite requires one explicit account and one explicit nav_date",
                    "dry_run": dry_run,
                    "confirm": confirm,
                }

        resolved_account = self._resolve_account(account)
        resolved_run_id = run_id or new_run_id("nav", resolved_account)
        extra: dict[str, Any] = {}
        if reason is not None:
            extra["reason"] = reason
        if expected_plan_sha256 is not None:
            extra["expected_plan_sha256"] = expected_plan_sha256
        result = AccountNavRecorderService(
            account=resolved_account,
            storage=self.storage,
            portfolio=self.portfolio,
            read_service=self._read_service(resolved_account),
            now_utc_factory=self._now_utc_factory,
        ).record(
            nav_date=nav_date,
            price_timeout=price_timeout,
            snapshot=snapshot,
            dry_run=dry_run,
            confirm=confirm,
            overwrite_existing=overwrite_existing,
            use_bulk_persist=use_bulk_persist,
            run_id=resolved_run_id,
            **extra,
        )
        nav_result = result.get("nav_result")
        if isinstance(nav_result, dict):
            return nav_result
        return result

    def init_nav_history(
        self,
        *,
        account: Optional[str] = None,
        date_str: Optional[str] = None,
        price_timeout: int = 30,
        dry_run: bool = True,
        confirm: bool = False,
        use_bulk_persist: bool = False,
    ) -> Dict[str, Any]:
        from src.app import NavInitializationService

        resolved_account = self._resolve_account(account)
        return NavInitializationService(
            account=resolved_account,
            storage=self.storage,
            portfolio=self.portfolio,
            read_service=self._read_service(resolved_account),
        ).init_nav_history(
            date_str=date_str,
            price_timeout=price_timeout,
            dry_run=dry_run,
            confirm=confirm,
            use_bulk_persist=use_bulk_persist,
        )

    def get_distribution(
        self,
        *,
        account: Optional[str] = None,
        accounts: Any = None,
        by_asset: bool = False,
        include_value: bool = True,
        group_cash: bool = False,
    ) -> Dict[str, Any]:
        try:
            from src.app.account_service import normalize_accounts

            by_asset = bool(by_asset or group_cash)
            target_accounts = normalize_accounts(accounts)
            if target_accounts is None:
                if account is not None:
                    target_accounts = [account]
                else:
                    target_accounts = [self._resolve_account(None)]

            if len(target_accounts) == 1 and not by_asset:
                return self._read_service(target_accounts[0]).get_distribution()

            snapshots = []
            errors = []
            for acc in target_accounts:
                try:
                    snapshot = self._read_service(acc).build_snapshot()
                    snapshots.append(snapshot)
                except Exception as e:
                    errors.append({"account": acc, "error": str(e)})

            if not snapshots:
                return {"success": False, "error": errors[0]["error"] if errors else "no holdings data"}

            from src.app.portfolio_read_service import PortfolioReadService

            merged_holdings_data = PortfolioReadService.merge_holdings_data(
                [(s.get("holdings_data") or {}) for s in snapshots]
            )
            read_service = self._read_service(target_accounts[0])
            if by_asset:
                result = read_service.get_asset_distribution(
                    merged_holdings_data,
                    include_value=include_value,
                    group_cash=group_cash,
                )
            else:
                result = read_service.get_distribution(merged_holdings_data)

            result["accounts"] = target_accounts
            if errors:
                result["errors"] = errors
            return result
        except Exception as e:
            return {"success": False, "error": str(e)}

    def full_report(self, *, account: Optional[str] = None, price_timeout: int = 30) -> Dict[str, Any]:
        from src.app import ReportQueryService

        resolved_account = self._resolve_account(account)
        read_service = self._read_service(resolved_account)
        return ReportQueryService(
            account=resolved_account,
            storage=self.storage,
            portfolio=self.portfolio,
            read_service=read_service,
        ).full_report(price_timeout=price_timeout)

    def generate_report(
        self,
        *,
        account: Optional[str] = None,
        report_type: str = "daily",
        price_timeout: int = 30,
    ) -> Dict[str, Any]:
        from src.app import ReportGenerationService, ReportQueryService

        resolved_account = self._resolve_account(account)
        read_service = self._read_service(resolved_account)
        report_query_service = ReportQueryService(
            account=resolved_account,
            storage=self.storage,
            portfolio=self.portfolio,
            read_service=read_service,
        )
        return ReportGenerationService(
            build_snapshot_func=read_service.build_snapshot,
            full_report_func=report_query_service.full_report,
        ).generate_report(
            report_type=report_type,
            price_timeout=price_timeout,
        )

    def daily_report_bundle(
        self,
        *,
        account: Optional[str] = None,
        price_timeout: int = 30,
        dry_run: bool = True,
        confirm: bool = False,
        overwrite_existing: bool = False,
        use_bulk_persist: bool = False,
        sync_futu_cash_mmf: bool = False,
        sync_futu_dry_run: Optional[bool] = None,
        run_id: Optional[str] = None,
        nav_date: Optional[Any] = None,
        reason: Optional[str] = None,
        expected_plan_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        if overwrite_existing:
            raw_acct = str(account or "").strip()
            raw_date = str(nav_date or "").strip() if nav_date is not None else ""
            if not raw_acct or "," in raw_acct or not raw_date or raw_date == "auto":
                return {
                    "success": False,
                    "status": "failed",
                    "error_code": "NAV_OVERWRITE_SCOPE_INVALID",
                    "error": "NAV overwrite requires one explicit account and one explicit nav_date",
                    "dry_run": dry_run,
                    "confirm": confirm,
                }
        resolved_account = self._resolve_account(account)
        from src.app import DailyAccountNavService

        extra: dict[str, Any] = {}
        if reason is not None:
            extra["reason"] = reason
        if expected_plan_sha256 is not None:
            extra["expected_plan_sha256"] = expected_plan_sha256
        return DailyAccountNavService(
            account=resolved_account,
            storage=self.storage,
            portfolio=self.portfolio,
            read_service=self._read_service(resolved_account),
            now_utc_factory=self._now_utc_factory,
        ).run(
            nav_date=nav_date,
            price_timeout=price_timeout,
            dry_run=dry_run,
            confirm=confirm,
            overwrite_existing=overwrite_existing,
            use_bulk_persist=use_bulk_persist,
            sync_futu_cash_mmf=sync_futu_cash_mmf,
            sync_futu_dry_run=sync_futu_dry_run,
            run_id=run_id,
            **extra,
        )

    def prepare_historical_nav_valuation_evidence(
        self,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        from src.app.nav_valuation_evidence_service import (
            HistoricalNavValuationEvidenceService,
        )

        try:
            is_write = bool(kwargs.get("write", False))
            if (
                not is_write
                and self._storage is None
                and self._storage_factory is None
                and self._portfolio is None
                and self._portfolio_factory is None
                and self._price_fetcher is None
            ):
                from src import config

                if config.get_storage_backend() == "sqlite":
                    return HistoricalNavValuationEvidenceService(
                        storage=None,
                        portfolio=None,
                        operation_state_store=self._operation_state_store,
                    ).prepare(**kwargs)
            return HistoricalNavValuationEvidenceService(
                storage=self.storage,
                portfolio=self.portfolio,
                operation_state_store=self._operation_state_store,
            ).prepare(**kwargs)
        except Exception as exc:
            return {
                "success": False,
                "status": "failed",
                "stage": "historical_valuation_evidence",
                "error": str(exc) or exc.__class__.__name__,
            }

    def run_daily_nav_job(self, **kwargs: Any) -> Dict[str, Any]:
        """Execute the NAV task without the HTTP/CLI receipt workflow."""
        from src.app import DailyNavJobService
        from src.app.nav_account_scope import resolve_nav_accounts

        resolve_nav_accounts(kwargs.get("accounts"), account=kwargs.get("account"))
        calendar = kwargs.pop("calendar", None)
        # Finding 10: Always ensure operation_state_store BEFORE constructing DailyNavJobService
        # so Phase 1 captures persist to nav_run_ledger even on fresh CLI invocations.
        op_store = kwargs.pop("operation_state_store", None) or self._ensure_operation_state_store()
        gap_svc = kwargs.pop("gap_recovery_service", None)
        futu_runner = kwargs.pop("futu_sync_runner", None)
        if kwargs.get("scheduled_morning") and gap_svc is None:
            gap_svc = self.nav_gap_recovery_service(calendar=calendar)
        if kwargs.get("scheduled_morning") and futu_runner is None:
            confirm_flag = bool(kwargs.get("confirm", False))

            def _default_futu_runner(acct: str, is_dry: bool) -> Dict[str, Any]:
                return self.sync_futu_holdings(
                    account=acct,
                    dry_run=is_dry,
                    confirm=confirm_flag,
                )

            futu_runner = _default_futu_runner
        return DailyNavJobService(
            storage=self.storage,
            portfolio=self.portfolio,
            default_account=self._resolve_account(None),
            read_service_factory=self._read_service_factory,
            calendar=calendar,
            operation_state_store=op_store,
            gap_recovery_service=gap_svc,
            futu_sync_runner=futu_runner,
            now_utc_factory=kwargs.pop("now_utc_factory", self._now_utc_factory),
        ).run(**kwargs)

    def daily_nav_job(
        self,
        *,
        nav_date: Optional[Any] = None,
        run_date: Optional[Any] = None,
        accounts: Any = None,
        account: Optional[str] = None,
        price_timeout: int = 30,
        dry_run: bool = True,
        confirm: bool = False,
        overwrite_existing: bool = False,
        use_bulk_persist: bool = False,
        sync_futu_cash_mmf: bool = False,
        sync_futu_dry_run: Optional[bool] = None,
        force_non_business_day: bool = False,
        include_disabled_accounts: bool = False,
        run_id: Optional[str] = None,
        valuation_ref: Optional[str] = None,
        scheduled_morning: bool = False,
        futu_sync_accounts: Any = None,
        pre_failed_futu_accounts: Any = None,
        now_utc: Optional[Any] = None,
        reason: Optional[str] = None,
        expected_plan_sha256: Optional[str] = None,
        allow_named_nav_disabled: bool = False,
    ) -> Dict[str, Any]:
        from src.app.nav_account_scope import resolve_nav_accounts

        try:
            resolve_nav_accounts(accounts, account=account)
        except ValueError as exc:
            return {"success": False, "status": "invalid_account_scope",
                    "error_code": "NAV_ACCOUNT_SCOPE_REJECTED", "error": str(exc), "items": []}
        from src.app.business_calendar_service import (
            BusinessCalendarService,
            TradingCalendarUnavailableError,
        )
        from src.app.nav_history_receipt_service import NavHistoryReceiptService
        from src.app.nav_receipt_outbox_service import (
            NavReceiptOutboxService,
            ReceiptDispatchStateUnknown,
        )
        from src.run_id import new_run_id

        resolved_run_id = run_id or new_run_id("daily-nav-job", account or "multi")
        from src import config as _cal_cfg

        raw_cal = str(_cal_cfg.get("nav.calendar_source") or "").strip().lower()
        futu_profiles = dict(_cal_cfg.get("futu.profiles") or {})
        if raw_cal in {"static", "exchange_static", "static_exchange_calendar"} or (
            not raw_cal
            and getattr(self.storage, "backend_name", None) == "sqlite"
            and not futu_profiles
        ):
            job_calendar = BusinessCalendarService.from_static_exchange_calendar()
        else:
            job_calendar = BusinessCalendarService.from_config()
        extra_job_kwargs: dict[str, Any] = {}
        if reason is not None:
            extra_job_kwargs["reason"] = reason
        if expected_plan_sha256 is not None:
            extra_job_kwargs["expected_plan_sha256"] = expected_plan_sha256
        if allow_named_nav_disabled:
            extra_job_kwargs["allow_named_nav_disabled"] = True
        try:
            result = self.run_daily_nav_job(
                nav_date=nav_date,
                run_date=run_date,
                accounts=accounts,
                account=account,
                price_timeout=price_timeout,
                dry_run=dry_run,
                confirm=confirm,
                overwrite_existing=overwrite_existing,
                use_bulk_persist=use_bulk_persist,
                sync_futu_cash_mmf=sync_futu_cash_mmf,
                sync_futu_dry_run=sync_futu_dry_run,
                force_non_business_day=force_non_business_day,
                include_disabled_accounts=include_disabled_accounts,
                run_id=resolved_run_id,
                valuation_ref=valuation_ref,
                scheduled_morning=scheduled_morning,
                futu_sync_accounts=futu_sync_accounts,
                pre_failed_futu_accounts=pre_failed_futu_accounts,
                now_utc=now_utc,
                calendar=job_calendar,
                **extra_job_kwargs,
            )
        except Exception as exc:
            error = str(exc) or exc.__class__.__name__
            candidate_date: Optional[str] = None
            captured_date = getattr(exc, "resolved_nav_date", None)
            if nav_date is not None and str(nav_date) != "auto":
                resolved_date = str(nav_date)[:10]
            elif isinstance(captured_date, date):
                resolved_date = (
                    captured_date.date().isoformat()
                    if isinstance(captured_date, datetime)
                    else captured_date.isoformat()
                )
            elif isinstance(exc, TradingCalendarUnavailableError):
                candidate_date = exc.candidate_date.isoformat()
                resolved_date = "unknown"
            elif "trading calendar unavailable" in error:
                import re

                match = re.search(r"trading calendar unavailable for (\d{4}-\d{2}-\d{2})\b", error)
                candidate_date = match.group(1) if match else None
                resolved_date = "unknown"
            else:
                resolved_date = "unknown"
            failure_payload: Dict[str, Any] = {
                "stage": "daily_nav_job",
                "exception_type": exc.__class__.__name__,
                "message": error,
            }
            if candidate_date is not None:
                failure_payload["candidate_date"] = candidate_date
            result = {
                "success": False,
                "status": "failed",
                "date": resolved_date,
                **({"candidate_date": candidate_date} if candidate_date is not None else {}),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "confirm": confirm,
                "items": [],
                "summary": {"failed": 1},
                "error": error,
                "failure": failure_payload,
            }
        result = dict(result)
        result.setdefault("dry_run", dry_run)
        result.setdefault("confirm", confirm)
        result.setdefault("run_id", resolved_run_id)
        if not bool(result.get("dry_run", True)):
            self._record_daily_nav_run_ledger(result)
        if bool(result.get("dry_run", True)):
            result["receipt"] = {
                "success": True,
                "status": "skipped",
                "channel": "feishu",
                "bot": "mino",
                "reason": "dry_run",
            }
            return result
        from src import config

        try:
            notifications_enabled = config.feishu_notifications_enabled()
        except ValueError as exc:
            result["receipt"] = {
                "success": False,
                "status": "failed",
                "delivery_state": "failed",
                "channel": "feishu",
                "error": str(exc),
            }
            return result
        if not notifications_enabled:
            result["receipt"] = {
                "success": True,
                "status": "skipped",
                "channel": "feishu",
                "reason": "notifications_disabled",
            }
            return result
        receipt_sender = self._nav_receipt_service or NavHistoryReceiptService()
        try:
            result["receipt"] = NavReceiptOutboxService(
                store=self._operation_state_store,
                sender=receipt_sender,
            ).enqueue_and_dispatch(result)
        except ReceiptDispatchStateUnknown as exc:
            result["receipt"] = {
                **exc.delivery,
                "success": False,
                "status": "unknown",
                "receipt_key": exc.receipt_key,
                "outbox_error": str(exc),
                "immediate_retry_suppressed": True,
            }
        except Exception as exc:
            result["receipt"] = {
                "success": False,
                "status": "unknown",
                "receipt_key": f"nav:{resolved_run_id}",
                "outbox_error": str(exc) or exc.__class__.__name__,
                "immediate_retry_suppressed": True,
            }
        return result

    def _record_daily_nav_run_ledger(self, result: Mapping[str, Any]) -> None:
        """Persist local NAV run ledger unconditionally BEFORE Feishu notification gating."""
        store = self._operation_state_store
        if store is None:
            try:
                from src.app.operation_state import OperationStateStore

                store = OperationStateStore()
            except Exception:
                return
        if not callable(getattr(store, "record_nav_run_ledger_entry", None)):
            return
        run_id = str(result.get("run_id") or "daily-nav-job")
        trigger_source = str(result.get("trigger_source") or "daily_nav_job")
        items = result.get("items") or []
        if items:
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                acct = str(item.get("account") or "").strip()
                day_str = str(item.get("date") or result.get("date") or "unknown")
                if not acct:
                    continue
                status = str(item.get("status") or ("written" if item.get("success") else "failed"))
                err_code = None
                if status not in {"written", "recorded", "skipped_existing_nav", "skipped_account_disabled", "dry_run"}:
                    err_code = str(
                        item.get("reason_code")
                        or (item.get("failure") or {}).get("first_error_category")
                        or status
                    )
                try:
                    store.record_nav_run_ledger_entry(
                        run_id=run_id,
                        account=acct,
                        nav_date=day_str,
                        trigger_source=trigger_source,
                        status=status,
                        error_code=err_code,
                        error_message=str(item.get("error")) if item.get("error") else None,
                        valuation_ref=str(item.get("valuation_ref")) if item.get("valuation_ref") else None,
                        upstream_gap_date=str(item.get("upstream_gap_date")) if item.get("upstream_gap_date") else None,
                    )
                except Exception:
                    pass
        else:
            # Top-level failure (e.g., calendar unavailable before per-account items)
            target_date = str(result.get("candidate_date") or result.get("date") or "unknown")
            accounts = list(result.get("accounts") or result.get("configured_accounts") or [])
            if not accounts:
                try:
                    from src.app.nav_account_scope import nav_accounts

                    accounts = list(nav_accounts())
                except Exception:
                    accounts = ["*"]
            for acct in accounts:
                try:
                    store.record_nav_run_ledger_entry(
                        run_id=run_id,
                        account=str(acct),
                        nav_date=target_date,
                        trigger_source=trigger_source,
                        status=str(result.get("status") or "failed"),
                        error_code=str(result.get("status") or "failed"),
                        error_message=str(result.get("error")) if result.get("error") else None,
                    )
                except Exception:
                    pass

    # ========== PR-4 Service Boundaries (Accounts/Groups, Manual Holdings, Cash Flow API, Sync Gaps) ==========

    def account_group_service(self, **kwargs: Any):
        from src import config as _cfg
        from src.app.account_group_service import AccountGroupService
        from src.price_fetcher import PriceFetcher

        if "price_fetcher" in kwargs:
            fetcher = kwargs.pop("price_fetcher")
        elif self._price_fetcher is not None:
            fetcher = self._price_fetcher
        else:
            fetcher = PriceFetcher(storage=self.storage, cache_writes=False)
        if "schedule_manager" not in kwargs and "schedule_manager_factory" not in kwargs:
            kwargs["schedule_manager_factory"] = self.schedule_manager
        if "config_file" not in kwargs:
            kwargs["config_file"] = _cfg.get_config_file()
        return AccountGroupService(
            storage=self.storage,
            price_fetcher=fetcher,
            **kwargs,
        )

    def manual_holding_service(self, **kwargs: Any):
        from src.app.manual_holding_service import ManualHoldingService

        return ManualHoldingService(storage=self.storage, **kwargs)

    def cash_flow_api_service(self, **kwargs: Any):
        from src.app.cash_flow_api_service import CashFlowApiService

        return CashFlowApiService(
            storage=self.storage,
            operation_store=kwargs.pop("operation_store", self._operation_state_store),
            **kwargs,
        )

    def reconcile_pending_cash_flow_fx(
        self,
        *,
        account: Optional[str] = None,
        actor: str = "fx_backfill",
        run_scan: bool = True,
        deadline_monotonic: Optional[float] = None,
    ) -> Dict[str, Any]:
        return self.cash_flow_api_service().reconcile_pending_fx(
            account=account,
            actor=actor,
            run_scan=run_scan,
            deadline_monotonic=deadline_monotonic,
        )

    def sync_status_service(self, **kwargs: Any):
        from src import config as _cfg
        from src.app.business_calendar_service import BusinessCalendarService
        from src.app.sync_status_service import SyncStatusService

        calendar = kwargs.pop("calendar", None)
        if calendar is None:
            raw_cal = str(_cfg.get("nav.calendar_source") or "").strip().lower()
            futu_profiles = dict(_cfg.get("futu.profiles") or {})
            if raw_cal in {"static", "exchange_static", "static_exchange_calendar"} or (
                not raw_cal
                and getattr(self.storage, "backend_name", None) == "sqlite"
                and not futu_profiles
            ):
                calendar = BusinessCalendarService.from_static_exchange_calendar()
        now_utc_factory = kwargs.pop("now_utc_factory", self._now_utc_factory)
        if now_utc_factory is not None:
            kwargs["now_utc_factory"] = now_utc_factory
        return SyncStatusService(
            storage=self.storage,
            operation_store=kwargs.pop("operation_store", self._operation_state_store),
            calendar=calendar,
            **kwargs,
        )

    def get_sync_and_gaps(
        self,
        *,
        accounts: Optional[list[str]] = None,
        run_date: Optional[Any] = None,
    ) -> Dict[str, Any]:
        return self.sync_status_service().get_status(
            accounts=accounts,
            run_date=run_date,
        )

    def incident_service(self, **kwargs: Any):
        from src.app.incident_service import IncidentService

        return IncidentService(**kwargs)

    def list_incidents(
        self,
        *,
        since: Optional[str] = None,
        limit: int = 100,
        include_resolved: bool = False,
    ) -> Dict[str, Any]:
        return self.incident_service().list_incidents(
            since=since,
            limit=limit,
            include_resolved=include_resolved,
        )

    # ========== #197 NAV Coverage, Holdings Evidence, Policy & Gap Recovery ==========

    def _ensure_operation_state_store(self):
        if self._operation_state_store is not None:
            return self._operation_state_store
        from src.app.operation_state import OperationStateStore

        self._operation_state_store = OperationStateStore()
        return self._operation_state_store

    def nav_coverage_audit_service(self, *, calendar: Any = None, **kwargs: Any):
        from src.app.nav_coverage_audit_service import NavCoverageAuditService

        return NavCoverageAuditService(
            storage=self.storage,
            operation_state_store=self._operation_state_store,
            calendar=calendar,
            **kwargs,
        )

    def get_nav_coverage(
        self,
        *,
        account: Optional[str] = None,
        accounts: Any = None,
        run_date: Optional[Any] = None,
        now_utc: Optional[Any] = None,
    ) -> Dict[str, Any]:
        from src.app.account_service import normalize_accounts
        from src.app.nav_account_scope import nav_accounts

        parsed_run_date = (
            date.fromisoformat(str(run_date)[:10])
            if run_date is not None and not isinstance(run_date, date)
            else run_date
        )
        parsed_now = (
            datetime.fromisoformat(str(now_utc).replace("Z", "+00:00"))
            if isinstance(now_utc, str)
            else now_utc
        )
        target_list = normalize_accounts(accounts if accounts is not None else account)
        if not target_list:
            target_list = list(nav_accounts())
            if not target_list and getattr(self.storage, "accounts", None) is not None:
                target_list = [
                    str(a["account_id"])
                    for a in self.storage.accounts.list_accounts()
                ]
        svc = self.nav_coverage_audit_service()
        items = [
            svc.get_fresh_account_coverage_readonly(
                acct,
                run_date=parsed_run_date,
                now_utc=parsed_now,
            )
            for acct in target_list
        ]
        if account and len(items) == 1:
            return {"success": True, **items[0]}
        return {"success": True, "accounts": target_list, "items": items}

    def submit_historical_holdings_evidence(
        self,
        *,
        account: str,
        payload: Mapping[str, Any],
        dry_run: bool = True,
        confirm: bool = False,
    ) -> Dict[str, Any]:
        from src.app.historical_holdings_evidence_store import HistoricalHoldingsEvidenceStore
        from src.domain.nav.holdings_evidence import HoldingsEvidenceError

        if not dry_run and not confirm:
            return {
                "success": False,
                "status": "confirmation_required",
                "error_code": "CONFIRMATION_REQUIRED",
                "error": "submitting historical holdings evidence requires --apply --confirm",
            }
        store = HistoricalHoldingsEvidenceStore()
        try:
            prepared = store.prepare(payload, expected_account=account)
            if dry_run:
                return {
                    "success": True,
                    "status": "dry_run",
                    "dry_run": True,
                    "account": prepared["account"],
                    "mode": prepared["mode"],
                    "artifact_digest": prepared["artifact_digest"],
                    "path": prepared["path"],
                }
            saved = store.save(prepared)
            return {
                "success": True,
                "status": "saved",
                "dry_run": False,
                **saved,
            }
        except HoldingsEvidenceError as exc:
            return {
                "success": False,
                "status": exc.code,
                "error_code": exc.code,
                "error": str(exc),
                "details": exc.details,
            }

    def list_historical_holdings_evidence(self, *, account: str) -> Dict[str, Any]:
        from src.app.historical_holdings_evidence_store import HistoricalHoldingsEvidenceStore

        store = HistoricalHoldingsEvidenceStore()
        items = store.list_for_account(account)
        return {
            "success": True,
            "account": account,
            "count": len(items),
            "items": [
                {
                    "artifact_digest": item["artifact_digest"],
                    "mode": item["mode"],
                    "as_of": item.get("as_of"),
                    "base_snapshot_date": item.get("base_snapshot_date"),
                    "end_date": item.get("end_date"),
                    "covered_brokers": item.get("covered_brokers"),
                    "no_position_changes": item.get("no_position_changes"),
                    "event_count": len(item.get("events") or ()),
                    "source": item.get("source"),
                    "evidence_ref": item.get("evidence_ref"),
                    "attested_at": item.get("attested_at"),
                }
                for item in items
            ],
        }

    def inspect_historical_holdings_evidence(
        self,
        *,
        account: str,
        digest: str,
    ) -> Dict[str, Any]:
        from src.app.historical_holdings_evidence_store import HistoricalHoldingsEvidenceStore
        from src.domain.nav.holdings_evidence import HoldingsEvidenceError

        store = HistoricalHoldingsEvidenceStore()
        try:
            path = store._path(account=account, digest=digest)
            if not path.exists():
                return {
                    "success": False,
                    "status": "not_found",
                    "error_code": "NOT_FOUND",
                    "error": f"historical holdings evidence not found: {account}/{digest}",
                }
            artifact = store.validate_file(path, expected_account=account, expected_digest=digest)
            return {"success": True, "artifact": artifact}
        except HoldingsEvidenceError as exc:
            return {
                "success": False,
                "status": exc.code,
                "error_code": exc.code,
                "error": str(exc),
            }

    def _account_exists_for_policy(self, account: str) -> bool:
        acct = str(account or "").strip()
        if not acct:
            return False
        accounts_repo = getattr(self.storage, "accounts", None)
        if getattr(self.storage, "backend_name", None) == "sqlite" and accounts_repo is not None:
            getter = getattr(accounts_repo, "get_account", None)
            if callable(getter):
                return getter(acct) is not None
        from src import config as _cfg
        from src.app.nav_account_scope import nav_accounts

        known = set(nav_accounts())
        raw_accts = _cfg.get("accounts")
        if isinstance(raw_accts, Mapping):
            known.update(str(k).strip() for k in raw_accts if str(k).strip())
        raw_futu = _cfg.get("futu.profiles")
        if isinstance(raw_futu, Mapping):
            known.update(str(k).strip() for k in raw_futu if str(k).strip())
        if acct in known:
            return True
        get_nav = getattr(self.storage, "get_nav_history", None)
        if callable(get_nav):
            try:
                if get_nav(acct, days=1):
                    return True
            except Exception:
                pass
        return False

    def _today_bj_for_policy(self) -> date:
        if callable(self._run_date_factory):
            return self._run_date_factory()
        if callable(self._now_utc_factory):
            from zoneinfo import ZoneInfo

            now_val = self._now_utc_factory()
            if isinstance(now_val, datetime):
                if now_val.tzinfo is None:
                    return now_val.date()
                return now_val.astimezone(ZoneInfo("Asia/Shanghai")).date()
        from src.time_utils import bj_today

        return bj_today()

    def get_account_recovery_policy(self, *, account: str) -> Dict[str, Any]:
        from src import config as _cfg
        from src.app.nav_coverage_audit_service import _resolve_operation_state_path
        from src.app.operation_state._nav_coverage_mixin import read_nav_coverage_state_readonly

        op_db_path = _resolve_operation_state_path(self._operation_state_store)
        ro_state = read_nav_coverage_state_readonly(op_db_path, account)
        row = ro_state.get("recovery_policy")
        if row is not None and row.get("explicit_override"):
            enabled = bool(row.get("auto_recovery_enabled", False))
        else:
            raw = _cfg.get("nav.auto_recovery.accounts") or {}
            enabled = False
            if isinstance(raw, Mapping):
                entry = raw.get(account)
                if isinstance(entry, Mapping):
                    enabled = entry.get("enabled") is True
                elif isinstance(entry, bool):
                    enabled = entry is True
        return {
            "success": True,
            "account": account,
            "auto_recovery_enabled": enabled,
            "explicit_override": bool((row or {}).get("explicit_override", False)),
            "coverage_start_date": (row or {}).get("coverage_start_date"),
            "policy": row,
        }

    def set_account_recovery_policy(
        self,
        *,
        account: str,
        enabled: bool,
        actor: str = "mino_cli",
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        store = self._ensure_operation_state_store()
        policy = store.set_account_recovery_policy(
            account,
            enabled=enabled,
            actor=actor,
            reason=reason,
        )
        return {"success": True, **policy}

    def set_account_coverage_start_date(
        self,
        *,
        account: str,
        coverage_start_date: Optional[str] = None,
        clear: bool = False,
        dry_run: bool = True,
        confirm: bool = False,
        actor: str = "mino_cli",
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        from src.app.operation_state._nav_coverage_mixin import validate_strict_iso_date

        acct = str(account or "").strip()
        if not acct:
            return {
                "success": False,
                "status": "invalid_arguments",
                "error_code": "INVALID_ARGUMENTS",
                "error": "account is required",
            }
        if not self._account_exists_for_policy(acct):
            return {
                "success": False,
                "status": "account_not_found",
                "error_code": "ACCOUNT_NOT_FOUND",
                "account": acct,
                "error": f"account {acct!r} does not exist or is not configured",
            }
        if clear and coverage_start_date is not None:
            return {
                "success": False,
                "status": "invalid_arguments",
                "error_code": "INVALID_ARGUMENTS",
                "account": acct,
                "error": "cannot specify both coverage_start_date and clear=True",
            }
        if not clear and coverage_start_date is None:
            return {
                "success": False,
                "status": "invalid_arguments",
                "error_code": "INVALID_ARGUMENTS",
                "account": acct,
                "error": "must specify either coverage_start_date (YYYY-MM-DD) or clear=True",
            }

        target_date_str: Optional[str] = None
        if not clear:
            try:
                target_date_str = validate_strict_iso_date(
                    coverage_start_date, field_name="coverage_start_date"
                )
            except ValueError as exc:
                return {
                    "success": False,
                    "status": "invalid_coverage_start_date",
                    "error_code": "INVALID_COVERAGE_START_DATE",
                    "account": acct,
                    "error": str(exc),
                }
            today_bj = self._today_bj_for_policy()
            if date.fromisoformat(target_date_str) > today_bj:
                return {
                    "success": False,
                    "status": "invalid_coverage_start_date",
                    "error_code": "INVALID_COVERAGE_START_DATE",
                    "account": acct,
                    "coverage_start_date": target_date_str,
                    "today_bj": today_bj.isoformat(),
                    "error": (
                        f"coverage_start_date {target_date_str} cannot be later than "
                        f"Beijing today ({today_bj.isoformat()})"
                    ),
                }

        from src.app.operation_state._nav_coverage_mixin import read_nav_coverage_state_readonly
        from src.app.nav_coverage_audit_service import _resolve_operation_state_path

        op_db_path = _resolve_operation_state_path(self._operation_state_store)
        ro_state = read_nav_coverage_state_readonly(op_db_path, acct)
        current_policy = ro_state.get("recovery_policy")
        current_cov_start = (
            current_policy.get("coverage_start_date")
            if isinstance(current_policy, Mapping)
            else None
        )
        cov_svc = self.nav_coverage_audit_service(
            now_utc_factory=self._now_utc_factory,
            run_date_factory=self._run_date_factory,
        )
        before_cov = cov_svc.audit_account_readonly(acct)
        after_cov = cov_svc.audit_account_readonly(
            acct,
            coverage_start_date_override=target_date_str,
        )
        preview_summary = {
            "account": acct,
            "current_coverage_start_date": current_cov_start,
            "proposed_coverage_start_date": target_date_str,
            "clear": bool(clear),
            "before_overall_status": before_cov.get("overall_status"),
            "after_overall_status": after_cov.get("overall_status"),
            "before_issue_count": len(before_cov.get("issues") or ()),
            "after_issue_count": len(after_cov.get("issues") or ()),
            "pre_coverage_history_count": int(after_cov.get("pre_coverage_history_count") or 0),
            "open_intent_count": int(after_cov.get("open_intent_count") or 0),
            "snapshot_cache_present": ro_state.get("cached_snapshot") is not None,
            "snapshot_will_invalidate": True,
        }

        if dry_run:
            return {
                "success": True,
                "status": "dry_run",
                "dry_run": True,
                "applied": False,
                **preview_summary,
            }
        if not confirm:
            return {
                "success": False,
                "status": "confirmation_required",
                "error_code": "CONFIRMATION_REQUIRED",
                "dry_run": False,
                "applied": False,
                "error": "setting coverage_start_date requires --apply --confirm",
                **preview_summary,
            }

        store = self._ensure_operation_state_store()
        policy = store.set_account_coverage_start_date(
            acct,
            target_date_str,
            actor=actor,
            reason=reason,
        )
        effective_auto_enabled = store.is_account_auto_recovery_enabled(acct)
        return {
            "success": True,
            "status": "updated",
            "dry_run": False,
            "applied": True,
            "snapshot_invalidated": True,
            **preview_summary,
            **policy,
            "auto_recovery_enabled": effective_auto_enabled,
            "policy": policy,
        }

    def nav_gap_recovery_service(
        self,
        *,
        calendar: Any = None,
        quote_resolver: Any = None,
        max_days_per_batch: Optional[int] = None,
    ):
        from src import config as _cfg
        from src.app.agent_quote_supplement_service import AgentQuoteSupplementService
        from src.app.historical_nav_evidence_builder import HistoricalNavEvidenceBuilder
        from src.app.nav_gap_recovery_service import NavGapRecoveryService
        from src.pricing.historical.opend_provider import OpenDHistoricalQuoteProvider
        from src.pricing.historical.resolver import HistoricalQuoteResolver
        from src.pricing.historical.tencent_fqkline import TencentFqKlineHistoricalProvider

        op_store = self._ensure_operation_state_store()
        if quote_resolver is None:
            fx_service = getattr(getattr(self.portfolio, "price_fetcher", None), "fx_service", None)
            if fx_service is None:
                import requests
                from src.pricing.fx import FxRateService

                fx_service = FxRateService(requests.Session())
            futu_profiles = dict(_cfg.get("futu.profiles") or {})
            opend_provider = OpenDHistoricalQuoteProvider(enabled=bool(futu_profiles))
            agent_svc = AgentQuoteSupplementService.from_config()
            quote_resolver = HistoricalQuoteResolver(
                tencent_provider=TencentFqKlineHistoricalProvider(live_network_authorized=False),
                opend_provider=opend_provider,
                fx_service=fx_service,
                agent_supplement_service=agent_svc,
            )
        builder = HistoricalNavEvidenceBuilder(
            storage=self.storage,
            portfolio=self.portfolio,
            quote_resolver=quote_resolver,
            operation_state_store=op_store,
        )
        from src.app.business_calendar_service import resolve_coverage_calendar

        calendar = resolve_coverage_calendar(calendar, storage=self.storage)
        batch_size = max_days_per_batch or int(_cfg.get("nav.auto_recovery.max_days_per_batch", 30) or 30)
        return NavGapRecoveryService(
            storage=self.storage,
            portfolio=self.portfolio,
            operation_state_store=op_store,
            evidence_builder=builder,
            calendar=calendar,
            max_days_per_batch=batch_size,
            now_utc_factory=self._now_utc_factory,
            run_date_factory=self._run_date_factory,
        )

    def schedule_manager(
        self,
        *,
        backend: Any = None,
        readonly: bool = False,
        launch_agents_dir: Any = None,
        systemd_dir: Any = None,
        command_runner: Any = None,
        platform_override: Optional[str] = None,
        **kwargs: Any,
    ):
        import json as _json
        import os as _os
        from pathlib import Path as _Path
        import sqlite3 as _sqlite3
        import sys as _sys

        from src import config as _cfg
        from src.maintenance.schedule_manager import (
            LaunchdBackend,
            MockSchedulerBackend,
            ScheduleManager,
            SystemdSystemReadOnlyBackend,
            SystemdUserBackend,
            render_linux_user_nav_daily_units,
            render_macos_nav_morning_plist,
        )

        class _ReadOnlyNavScheduleStateReader:
            def __init__(self, db_path: _Path) -> None:
                self._db_path = db_path

            def get_nav_schedule_state(self) -> Optional[dict[str, Any]]:
                if not self._db_path.is_file():
                    return None
                try:
                    conn = _sqlite3.connect(
                        f"file:{self._db_path}?mode=ro",
                        uri=True,
                        timeout=2.0,
                    )
                except _sqlite3.Error:
                    return None
                try:
                    conn.row_factory = _sqlite3.Row
                    row = conn.execute(
                        "SELECT * FROM nav_schedule_state WHERE singleton_id = 1"
                    ).fetchone()
                    if row is None:
                        return None
                    d = dict(row)
                    d["user_disabled"] = bool(d.get("user_disabled"))
                    try:
                        d["details"] = _json.loads(d.pop("details_json", "{}") or "{}")
                    except (ValueError, TypeError):
                        d["details"] = {}
                    return d
                except _sqlite3.Error:
                    return None
                finally:
                    conn.close()

        data_dir = _cfg.peek_data_dir()
        if readonly:
            if self._operation_state_store is not None:
                op_store: Any = self._operation_state_store
            else:
                op_store = _ReadOnlyNavScheduleStateReader(data_dir / "mino_operation_state.sqlite3")
        else:
            op_store = self._ensure_operation_state_store()

        app_dir = _Path(__file__).resolve().parents[2]
        config_file = _cfg.get_config_file()
        reports_dir = _Path(str(_cfg.get("reports.dir") or (data_dir.parent / "reports"))).expanduser()
        log_dir = _Path.home() / "Library" / "Logs" / "mino"
        keychain_file = _Path.home() / "Library" / "Keychains" / "login.keychain-db"
        storage_backend = str(getattr(self.storage, "backend_name", None) or _cfg.get("storage.backend") or "sqlite")
        feishu_notif = bool(_cfg.get("notifications.feishu.enabled") is True)
        lynx_enabled = bool(_cfg.get("service.lynx_api.enabled") is True)
        requires_keychain = storage_backend == "feishu" or feishu_notif or lynx_enabled

        if backend is None:
            has_isolated_target = (
                launch_agents_dir is not None
                or systemd_dir is not None
                or (command_runner is not None and platform_override is not None)
            )
            target_platform = platform_override or _sys.platform
            if _os.environ.get("MINO_DISABLE_HOST_SCHEDULER") == "1" and not has_isolated_target:
                backend = MockSchedulerBackend(state="unconfigured")
            elif target_platform == "darwin" or launch_agents_dir is not None:
                backend = LaunchdBackend(
                    launch_agents_dir=_Path(launch_agents_dir)
                    if launch_agents_dir is not None
                    else (_Path.home() / "Library" / "LaunchAgents"),
                    plist_renderer=lambda: render_macos_nav_morning_plist(
                        app_dir=app_dir,
                        config_file=config_file,
                        data_dir=data_dir,
                        reports_dir=reports_dir,
                        log_dir=log_dir,
                        keychain_file=keychain_file,
                        storage_backend=storage_backend,
                        feishu_notifications_enabled=feishu_notif,
                        requires_keychain=requires_keychain,
                    ),
                    command_runner=command_runner,
                    expected_app_dir=app_dir,
                    expected_config_file=config_file,
                    expected_data_dir=data_dir,
                )
            elif systemd_dir is None and _Path("/etc/systemd/system/mino-nav-daily.timer").exists():
                backend = SystemdSystemReadOnlyBackend(
                    command_runner=command_runner,
                    expected_app_dir=app_dir,
                    expected_config_file=config_file,
                    expected_data_dir=data_dir,
                )
            else:
                backend = SystemdUserBackend(
                    systemd_dir=_Path(systemd_dir)
                    if systemd_dir is not None
                    else (_Path.home() / ".config" / "systemd" / "user"),
                    unit_renderer=lambda: render_linux_user_nav_daily_units(
                        app_dir=app_dir,
                        config_file=config_file,
                        data_dir=data_dir,
                        reports_dir=reports_dir,
                    ),
                    command_runner=command_runner,
                    expected_app_dir=app_dir,
                    expected_config_file=config_file,
                    expected_data_dir=data_dir,
                )
        return ScheduleManager(
            backend=backend,
            operation_state_store=op_store,
            **kwargs,
        )

    def get_schedule_status(self, *, backend: Any = None, persist_state: bool = False) -> Dict[str, Any]:
        mgr = self.schedule_manager(backend=backend, readonly=(not persist_state))
        return {"success": True, "schedule": mgr.get_status(persist_state=persist_state)}

    def enable_daily_nav_schedule(self, *, backend: Any = None) -> Dict[str, Any]:
        mgr = self.schedule_manager(backend=backend)
        return mgr.enable_daily_nav()

    def disable_daily_nav_schedule(self, *, backend: Any = None) -> Dict[str, Any]:
        mgr = self.schedule_manager(backend=backend)
        return mgr.disable_daily_nav()

    def recover_nav_gaps(
        self,
        *,
        account: str,
        dry_run: bool = True,
        confirm: bool = False,
        automatic: bool = False,
        target_dates: Optional[list[Any]] = None,
        max_days_per_batch: Optional[int] = None,
        allow_agent_supplement: bool = True,
        run_date: Optional[Any] = None,
        now_utc: Optional[Any] = None,
    ) -> Dict[str, Any]:
        if not dry_run and not confirm:
            return {
                "success": False,
                "status": "confirmation_required",
                "error_code": "CONFIRMATION_REQUIRED",
                "error": "nav-recover write requires confirm=True",
            }
        parsed_targets = (
            [
                d if isinstance(d, date) else date.fromisoformat(str(d)[:10])
                for d in target_dates
            ]
            if target_dates
            else None
        )
        parsed_run_date = (
            date.fromisoformat(str(run_date)[:10])
            if run_date is not None and not isinstance(run_date, date)
            else run_date
        )
        parsed_now = (
            datetime.fromisoformat(str(now_utc).replace("Z", "+00:00"))
            if isinstance(now_utc, str)
            else now_utc
        )
        svc = self.nav_gap_recovery_service(max_days_per_batch=max_days_per_batch)
        real_now = self._now_utc_factory() if callable(self._now_utc_factory) else datetime.now(timezone.utc)
        return svc.recover_account(
            account=account,
            dry_run=dry_run,
            confirm=confirm,
            automatic=automatic,
            allow_agent_supplement=allow_agent_supplement,
            target_dates=parsed_targets,
            max_days_per_batch=max_days_per_batch,
            run_date=parsed_run_date,
            now_utc=parsed_now,
            outbound_now_utc=real_now,
        )
