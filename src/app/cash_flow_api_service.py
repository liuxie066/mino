"""Application service for external cash-flow creation, FX confirmation, discovery & recovery.

Implements v7 §4.3, §4.4, & §5.3:
- Step A: Single-transaction SQLite commit with wide-scope
  ``idx_cash_flow_manual_scope(account, flow_date, currency)`` Python
  ``ManualCashFlowFacts.validate()`` duplicate check (closing F06 & G02),
  exact ``client_request_id`` + ``request_digest`` idempotency.
- Step B: Foreign-currency FX confirmation under shared
  ``cash_flow_record_lock_key(record_id)`` with live main-DB re-read drift
  interception (``409 CASH_FLOW_ROW_DRIFTED``, zero op-DB writes, closing G03)
  and single-tx ``record_fx_confirmation_if_absent_or_matching`` (``409 FX_CONFIRMATION_CONFLICT``).
- Step C: Post-unlock targeted discovery via ``CashFlowEffectService.scan()``
  (returning ``202 pending_scan`` on transient scan failure).
- Unified ``preview -> confirm -> recover`` delegation without shortcut ``record-only``.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, date, datetime
from decimal import Decimal, ROUND_HALF_UP, localcontext
import hashlib
import json
import sqlite3
import time
from typing import Any, Callable, Dict, Optional
import uuid

from src.app.cash_flow_effect_service import (
    _PROTECTED_INFLIGHT_STATES,
    CashFlowEffectConflictError,
    CashFlowEffectService,
)
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.cash_flow_fx_confirmation import (
    ALLOWED_FX_EVIDENCE_TYPES,
    evaluate_cash_flow_fx_confirmation,
)
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.operation_state._fx_confirmation_mixin import FXConfirmationConflictError
from src.app.operation_state import OperationStateStore
from src.domain.broker_policy import (
    BrokerPolicyError,
    evaluate_cash_flow_broker_policy,
)
from src.domain.cash_flow_contracts import (
    CASH_FLOW_MONEY_QUANT,
    CompletedCashFlowFacts,
    ManualCashFlowFacts,
    RawCashFlowRecord,
    cash_flow_generated_fingerprint,
    normalize_cash_flow_rate_source,
)
from src.domain.cash_flow_effect_inputs import (
    cash_flow_operations,
    deletion_reversal_baseline,
)
from src.domain.holding_values import canonical_holding_number, holding_broker_scope
from src.pricing.fx import FxHistoricalRateUnavailableError, FxRateService
from src.process_lock import (
    account_lock_key,
    cash_flow_record_lock_key,
    host_quiesce_shared,
    process_lock,
)
from src.storage.sqlite.connection import (
    NumericDomainError,
    canonical_decimal_text,
    parse_strict_decimal,
    utc_now_iso,
    validate_cash_amount,
)
from src.storage.sqlite.migrations import bump_write_seq
from src.storage.sqlite.repositories.accounts import record_audit_log_in_tx
from src.storage.sqlite.repositories.cash_flow import _row_to_raw_cash_flow_record


_SUPPORTED_CURRENCIES = frozenset({"CNY", "USD", "HKD"})


class CashFlowApiError(ValueError):
    """Structured error for cash-flow API operations."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.status_code = int(status_code)
        self.details = dict(details or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "status_code": self.status_code,
            "error": str(self),
            **({"details": dict(self.details)} if self.details else {}),
        }


def _sha256_canonical(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_strict_date(value: Any, *, field_name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if len(text) != 10:
        raise CashFlowApiError(
            f"{field_name} must be YYYY-MM-DD, got {value!r}",
            code="INVALID_CASH_FLOW_PAYLOAD",
            status_code=422,
            details={"field": field_name},
        )
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise CashFlowApiError(
            f"{field_name} is not a valid date: {value!r}",
            code="INVALID_CASH_FLOW_PAYLOAD",
            status_code=422,
            details={"field": field_name},
        ) from exc


def _parse_positive_rate(value: Any) -> Decimal:
    try:
        rate = parse_strict_decimal(value, field_name="exchange_rate")
    except NumericDomainError as exc:
        raise CashFlowApiError(
            str(exc),
            code="INVALID_FX_EVIDENCE",
            status_code=422,
            details={"field": "exchange_rate"},
        ) from exc
    if rate <= 0:
        raise CashFlowApiError(
            "exchange_rate must be positive",
            code="INVALID_FX_EVIDENCE",
            status_code=422,
            details={"field": "exchange_rate"},
        )
    return rate


def _compute_cny_amount_80(amount: Decimal, rate: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 80
        cny = (amount * rate).quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP)
    return validate_cash_amount(cny, field_name="cny_amount")


def _facts_tuple(facts: CompletedCashFlowFacts) -> tuple[Any, ...]:
    return (
        facts.account,
        facts.broker,
        facts.flow_date.isoformat(),
        facts.amount.quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP),
        facts.currency,
        facts.flow_type,
        facts.exchange_rate,
        facts.cny_amount.quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP),
        facts.dedup_key,
    )


class CashFlowApiService:
    """Application boundary for Lynx / service external cash-flow operations."""

    def __init__(
        self,
        *,
        storage: Any,
        operation_store: Optional[OperationStateStore] = None,
        effect_store: Optional[CashFlowEffectStore] = None,
        effect_service: Optional[CashFlowEffectService] = None,
        evidence_store: Optional[FutuSyncEvidenceStore] = None,
        fx_service: Optional[Any] = None,
        after_step_a_hook: Optional[Callable[[str, bool], None]] = None,
    ) -> None:
        self.storage = storage
        self._operation_store = operation_store
        self._effect_store = effect_store
        self._effect_service = effect_service
        self.evidence_store = evidence_store or FutuSyncEvidenceStore()
        self._fx_service = fx_service
        self._after_step_a_hook = after_step_a_hook

    def _get_fx_service(self) -> Any:
        if self._fx_service is None:
            import requests

            self._fx_service = FxRateService(requests.Session(), cache_writes=False)
        return self._fx_service

    def _read_existing_fx_confirmation(self, record_id: str) -> Optional[dict[str, Any]]:
        if self._operation_store is not None:
            return self._operation_store.latest_fx_confirmation(record_id)
        db_path = self._resolve_operation_state_db_path()
        OperationStateStore.assert_no_unmigrated_legacy_db(db_path)
        if not db_path.exists():
            return None
        return OperationStateStore(db_path=db_path, read_only=True).latest_fx_confirmation(record_id)

    def _resolve_reusable_fx_evidence(
        self,
        *,
        record_id: str,
        flow_date: date,
        before_row: dict[str, Any],
    ) -> Optional[tuple[Decimal, dict[str, Any]]]:
        existing = self._read_existing_fx_confirmation(record_id)
        if not existing:
            return None
        raw_rate = existing.get("exchange_rate")
        raw_date = str(existing.get("exchange_rate_date") or "").strip()
        raw_source = existing.get("exchange_rate_source")
        raw_ev_type = str(existing.get("exchange_rate_evidence_type") or "").strip()
        if not raw_rate or not raw_date or raw_ev_type not in ALLOWED_FX_EVIDENCE_TYPES:
            return None
        try:
            rate_dec = _parse_positive_rate(raw_rate)
            normalized_source = normalize_cash_flow_rate_source(raw_source)
        except (CashFlowApiError, ValueError):
            return None
        before_rate_raw = before_row.get("exchange_rate")
        if before_rate_raw not in (None, ""):
            try:
                if _parse_positive_rate(before_rate_raw) != rate_dec:
                    return None
            except CashFlowApiError:
                return None
        flow_iso = flow_date.isoformat()
        meta = existing.get("confirmation") if isinstance(existing.get("confirmation"), dict) else {}
        if raw_date == flow_iso:
            return rate_dec, {
                "exchange_rate_date": raw_date,
                "exchange_rate_source": normalized_source,
                "exchange_rate_evidence_type": raw_ev_type,
                "flow_date": flow_iso,
                "quote_date": raw_date,
                **({"fetched_at": meta["fetched_at"]} if meta.get("fetched_at") else {}),
                "used_prior_quote_date": False,
            }
        # Prior quote date evidence bound to the same flow_date
        if (
            raw_ev_type == "provider"
            and meta.get("used_prior_quote_date") is True
            and str(meta.get("flow_date") or "") == flow_iso
            and str(meta.get("quote_date") or "") == raw_date
            and str(meta.get("fetched_at") or "").strip()
        ):
            probe = {
                "record_id": record_id,
                "flow_date": flow_iso,
                "generated_fingerprint": str(existing.get("source_hash") or ""),
                "exchange_rate": canonical_holding_number(rate_dec),
                "cny_amount": str(existing.get("cny_amount") or ""),
            }
            if evaluate_cash_flow_fx_confirmation(probe, existing).get("valid"):
                return rate_dec, {
                    "exchange_rate_date": raw_date,
                    "exchange_rate_source": normalized_source,
                    "exchange_rate_evidence_type": raw_ev_type,
                    "flow_date": flow_iso,
                    "quote_date": raw_date,
                    "fetched_at": str(meta["fetched_at"]),
                    "used_prior_quote_date": True,
                }
        return None

    def _require_sqlite_storage(self) -> None:
        if (
            getattr(self.storage, "backend_name", None) != "sqlite"
            or not hasattr(self.storage, "cash_flow")
            or not hasattr(self.storage, "accounts")
        ):
            raise CashFlowApiError(
                "cash-flow API writes require the SQLite primary storage backend",
                code="UNSUPPORTED_STORAGE_BACKEND",
                status_code=501,
                details={"backend": getattr(self.storage, "backend_name", None)},
            )

    def _quiesce_data_dir(self):
        return self.storage.connection_manager.quiesce_data_dir

    def _resolve_operation_state_db_path(self):
        if self._operation_store is not None:
            return self._operation_store.db_path
        return OperationStateStore.resolve_db_path_read_only(
            data_dir=self.storage.connection_manager.explicit_data_dir,
        )

    def _preflight_operation_store_ready(self):
        if self._operation_store is None:
            OperationStateStore.assert_no_unmigrated_legacy_db(
                self._resolve_operation_state_db_path(),
            )

    def _get_operation_store(self) -> OperationStateStore:
        if self._operation_store is None:
            self._operation_store = OperationStateStore(db_path=self._resolve_operation_state_db_path(), data_dir=self._quiesce_data_dir())
        return self._operation_store

    def _get_effect_store(self) -> CashFlowEffectStore:
        if self._effect_store is None:
            self._effect_store = CashFlowEffectStore()
        return self._effect_store

    def _get_effect_service(self) -> CashFlowEffectService:
        if self._effect_service is None:
            self._effect_service = CashFlowEffectService(
                storage=self.storage,
                store=self._get_effect_store(),
            )
        return self._effect_service

    def _get_readonly_effect_service(self) -> CashFlowEffectService:
        if self._effect_service is not None:
            return self._effect_service
        store = (
            self._effect_store
            if self._effect_store is not None
            else CashFlowEffectStore(read_only=True)
        )
        return CashFlowEffectService(storage=self.storage, store=store)

    def _account_brokers_in_conn(self, conn: sqlite3.Connection, account_id: str) -> list[str]:
        h_rows = conn.execute(
            "SELECT DISTINCT broker FROM holdings WHERE account = ?",
            (account_id,),
        ).fetchall()
        cf_rows = conn.execute(
            "SELECT DISTINCT broker FROM cash_flow WHERE account = ?",
            (account_id,),
        ).fetchall()
        brokers: set[str] = set()
        for r in h_rows:
            if r["broker"] and str(r["broker"]).strip():
                # Preserve exact physical holdings broker string so whitespace collisions are caught.
                brokers.add(str(r["broker"]))
        for r in cf_rows:
            if r["broker"] and str(r["broker"]).strip():
                # Strip historical cash_flow brokers so Step A dedup handles whitespace pending rows.
                brokers.add(str(r["broker"]).strip())
        store = self._effect_store
        if store is None:
            db_path = CashFlowEffectStore.resolve_db_path()
            if db_path.exists():
                store = CashFlowEffectStore(db_path=db_path, read_only=True)
        if store is not None:
            from src.app.manual_holding_service import _extract_effect_brokers_for_account

            brokers.update(_extract_effect_brokers_for_account(store, account_id))
        return sorted(brokers)

    def _account_brokers(self, account_id: str) -> list[str]:
        with self.storage.connection_manager.read_connection() as conn:
            return self._account_brokers_in_conn(conn, account_id)

    def _require_active_account(self, account_id: str, *, conn=None) -> dict[str, Any]:
        cleaned = str(account_id or "").strip()
        if not cleaned or cleaned != str(account_id):
            raise CashFlowApiError(
                f"account must be a trimmed non-empty slug: {account_id!r}",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
                details={"field": "account"},
            )
        row = (conn.execute("SELECT * FROM accounts WHERE account_id=?", (cleaned,)).fetchone()
               if conn is not None else self.storage.accounts.get_account(cleaned))
        if row is None:
            raise CashFlowApiError(
                f"account not found: {cleaned}",
                code="ACCOUNT_NOT_FOUND",
                status_code=404,
                details={"account": cleaned},
            )
        if row["status"] != "active":
            raise CashFlowApiError(
                f"archived account cannot accept cash-flow writes: {cleaned}",
                code="ACCOUNT_ARCHIVED",
                status_code=409,
                details={"account": cleaned},
            )
        return row

    def _prepare_create_request(
        self,
        *,
        account: str,
        broker: str,
        flow_date: str | date,
        amount: Decimal | str | int,
        currency: str,
        remark: Optional[str],
        exchange_rate: Optional[Decimal | str | int],
        rate_date: Optional[str | date],
        rate_source: Optional[str],
        exchange_rate_evidence_type: Optional[str],
        source: str = "manual",
        conn=None,
        auto_fx: bool = False,
        existing_record_id: Optional[str] = None,
        before_row: Optional[dict[str, Any]] = None,
        prefetched_fx: Optional[tuple[Optional[Decimal], Optional[dict[str, Any]], Optional[str]]] = None,
    ) -> dict[str, Any]:
        self._require_active_account(account, conn=conn)
        parsed_date = _parse_strict_date(flow_date, field_name="flow_date")
        resolved_currency = str(currency or "").strip().upper()
        if resolved_currency not in _SUPPORTED_CURRENCIES:
            raise CashFlowApiError(
                f"unsupported currency: {currency!r}; expected one of {sorted(_SUPPORTED_CURRENCIES)}",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
                details={"field": "currency"},
            )
        amount_dec = validate_cash_amount(amount, field_name="amount")
        if amount_dec == 0:
            raise CashFlowApiError(
                "cash_flow amount must be nonzero",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
                details={"field": "amount"},
            )
        amount_q = amount_dec.quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP)
        if amount_q == 0:
            raise CashFlowApiError(
                "cash_flow amount must remain nonzero at 0.01 precision",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
                details={"field": "amount"},
            )

        manages_cash = bool(self.evidence_store.manages_cash(account))
        existing_brokers = self._account_brokers_in_conn(conn, account) if conn is not None else self._account_brokers(account)
        broker_decision = evaluate_cash_flow_broker_policy(
            raw_broker=broker,
            manages_cash=manages_cash,
            existing_brokers=existing_brokers,
        )
        canonical_broker = broker_decision.canonical_broker
        cleaned_remark = str(remark).strip() if remark is not None and str(remark).strip() else None

        fx_evidence: Optional[dict[str, Any]] = None
        fx_pending = False
        fx_pending_reason: Optional[str] = None
        resolved_rate: Optional[Decimal]
        resolved_cny: Optional[Decimal]
        if resolved_currency == "CNY":
            if exchange_rate not in (None, ""):
                provided_rate = _parse_positive_rate(exchange_rate)
                if provided_rate != Decimal("1"):
                    raise CashFlowApiError(
                        "CNY cash_flow must have exchange_rate=1",
                        code="INVALID_FX_EVIDENCE",
                        status_code=422,
                    )
            resolved_rate = Decimal("1")
            resolved_cny = amount_q
        elif auto_fx and exchange_rate in (None, "") and rate_source in (None, "") and exchange_rate_evidence_type in (None, ""):
            reused: Optional[tuple[Decimal, dict[str, Any]]] = None
            if (
                existing_record_id
                and before_row is not None
                and str(before_row.get("flow_date") or "") == parsed_date.isoformat()
                and str(before_row.get("currency") or "").upper() == resolved_currency
            ):
                reused = self._resolve_reusable_fx_evidence(
                    record_id=existing_record_id,
                    flow_date=parsed_date,
                    before_row=before_row,
                )
            if reused is not None:
                resolved_rate, fx_evidence = reused
                resolved_cny = _compute_cny_amount_80(amount_q, resolved_rate)
            elif prefetched_fx is not None:
                p_rate, p_ev, p_reason = prefetched_fx
                if p_rate is not None and p_ev is not None:
                    resolved_rate = p_rate
                    fx_evidence = p_ev
                    resolved_cny = _compute_cny_amount_80(amount_q, resolved_rate)
                else:
                    fx_pending = True
                    fx_pending_reason = p_reason or "provider_error"
                    resolved_rate = None
                    resolved_cny = None
            else:
                try:
                    fetched = self._get_fx_service().fetch_historical_rate_with_evidence(
                        resolved_currency,
                        parsed_date,
                    )
                    resolved_rate = _parse_positive_rate(fetched["rate"])
                    normalized_source = normalize_cash_flow_rate_source(fetched["source"])
                    resolved_cny = _compute_cny_amount_80(amount_q, resolved_rate)
                    fx_evidence = {
                        "exchange_rate_date": str(fetched["quote_date"]),
                        "exchange_rate_source": normalized_source,
                        "exchange_rate_evidence_type": "provider",
                        "flow_date": str(fetched["flow_date"]),
                        "quote_date": str(fetched["quote_date"]),
                        "fetched_at": str(fetched["fetched_at"]),
                        "used_prior_quote_date": bool(fetched.get("used_prior_quote_date", False)),
                    }
                except FxHistoricalRateUnavailableError as exc:
                    fx_pending = True
                    fx_pending_reason = exc.reason
                    resolved_rate = None
                    resolved_cny = None
                except Exception:
                    fx_pending = True
                    fx_pending_reason = "provider_error"
                    resolved_rate = None
                    resolved_cny = None
        else:
            if exchange_rate in (None, "") or rate_date in (None, "") or not rate_source or not exchange_rate_evidence_type:
                raise CashFlowApiError(
                    "foreign-currency cash_flow requires exchange_rate, rate_date, "
                    "rate_source, and exchange_rate_evidence_type",
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                )
            resolved_rate = _parse_positive_rate(exchange_rate)
            parsed_rate_date = _parse_strict_date(rate_date, field_name="rate_date")
            if parsed_rate_date != parsed_date:
                raise CashFlowApiError(
                    f"rate_date ({parsed_rate_date.isoformat()}) must equal flow_date ({parsed_date.isoformat()})",
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                    details={
                        "rate_date": parsed_rate_date.isoformat(),
                        "flow_date": parsed_date.isoformat(),
                    },
                )
            try:
                normalized_source = normalize_cash_flow_rate_source(rate_source)
            except ValueError as exc:
                raise CashFlowApiError(
                    str(exc),
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                    details={"field": "rate_source"},
                ) from exc
            resolved_ev_type = str(exchange_rate_evidence_type).strip()
            if resolved_ev_type not in ALLOWED_FX_EVIDENCE_TYPES:
                raise CashFlowApiError(
                    f"exchange_rate_evidence_type must be one of {sorted(ALLOWED_FX_EVIDENCE_TYPES)}",
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                    details={"field": "exchange_rate_evidence_type"},
                )
            resolved_cny = _compute_cny_amount_80(amount_q, resolved_rate)
            fx_evidence = {
                "exchange_rate_date": parsed_rate_date.isoformat(),
                "exchange_rate_source": normalized_source,
                "exchange_rate_evidence_type": resolved_ev_type,
            }

        manual_raw = RawCashFlowRecord(
            record_id="",
            raw_fields={
                "flow_date": parsed_date,
                "account": account,
                "broker": canonical_broker,
                "amount": amount_q,
                "currency": resolved_currency,
                "remark": cleaned_remark,
            },
            source="application-write",
        )
        manual_facts = ManualCashFlowFacts.require(manual_raw)
        expected_flow_type = manual_facts.expected_flow_type
        expected_dedup_key = manual_facts.expected_dedup_key

        using_auto_fx = bool(
            auto_fx
            and resolved_currency != "CNY"
            and exchange_rate in (None, "")
            and rate_source in (None, "")
            and exchange_rate_evidence_type in (None, "")
        )
        if fx_pending:
            completed_facts = None
            request_fingerprint = None
            request_digest = _sha256_canonical({
                "contract": "pm.cash_flow_create_request.v1",
                "account": account,
                "broker": canonical_broker,
                "flow_date": parsed_date.isoformat(),
                "amount": canonical_holding_number(amount_q),
                "currency": resolved_currency,
                "flow_type": expected_flow_type,
                "auto_fx": True,
                "dedup_key": expected_dedup_key,
                "remark": cleaned_remark,
                **({"source": source} if source != "manual" else {}),
            })
        else:
            assert resolved_rate is not None and resolved_cny is not None
            completed_facts = CompletedCashFlowFacts.require(
                RawCashFlowRecord(
                    record_id="",
                    raw_fields={
                        "flow_date": parsed_date,
                        "account": account,
                        "broker": canonical_broker,
                        "amount": amount_q,
                        "currency": resolved_currency,
                        "flow_type": expected_flow_type,
                        "exchange_rate": resolved_rate,
                        "cny_amount": resolved_cny,
                        "dedup_key": expected_dedup_key,
                        "source": source,
                        "remark": cleaned_remark,
                    },
                    source="application-write",
                )
            )
            request_fingerprint = cash_flow_generated_fingerprint(completed_facts)
            if using_auto_fx:
                request_digest = _sha256_canonical({
                    "contract": "pm.cash_flow_create_request.v1",
                    "account": account,
                    "broker": canonical_broker,
                    "flow_date": parsed_date.isoformat(),
                    "amount": canonical_holding_number(amount_q),
                    "currency": resolved_currency,
                    "flow_type": expected_flow_type,
                    "auto_fx": True,
                    "dedup_key": expected_dedup_key,
                    "remark": cleaned_remark,
                    **({"source": source} if source != "manual" else {}),
                })
            else:
                digest_fx_ev = (
                    {
                        "exchange_rate_date": fx_evidence["exchange_rate_date"],
                        "exchange_rate_source": fx_evidence["exchange_rate_source"],
                        "exchange_rate_evidence_type": fx_evidence["exchange_rate_evidence_type"],
                    }
                    if fx_evidence is not None
                    else None
                )
                request_digest = _sha256_canonical({
                    "contract": "pm.cash_flow_create_request.v1",
                    "account": account,
                    "broker": canonical_broker,
                    "flow_date": parsed_date.isoformat(),
                    "amount": canonical_holding_number(amount_q),
                    "currency": resolved_currency,
                    "flow_type": expected_flow_type,
                    "exchange_rate": canonical_holding_number(resolved_rate),
                    "cny_amount": canonical_holding_number(resolved_cny),
                    "dedup_key": expected_dedup_key,
                    "remark": cleaned_remark,
                    "fx_evidence": digest_fx_ev,
                    **({"source": source} if source != "manual" else {}),
                })
        return {
            "account": account,
            "canonical_broker": canonical_broker,
            "managed_futu": broker_decision.managed_futu,
            "flow_date": parsed_date,
            "amount": amount_q,
            "currency": resolved_currency,
            "flow_type": expected_flow_type,
            "exchange_rate": resolved_rate,
            "cny_amount": resolved_cny,
            "expected_dedup_key": expected_dedup_key,
            "remark": cleaned_remark,
            "fx_evidence": fx_evidence,
            "fx_pending": fx_pending,
            "fx_pending_reason": fx_pending_reason,
            "completed_facts": completed_facts,
            "request_fingerprint": request_fingerprint,
            "request_digest": request_digest,
        }

    @staticmethod
    def _inspect_step_a_candidates(
        conn: sqlite3.Connection,
        *,
        account: str,
        flow_date_iso: str,
        currency: str,
        expected_dedup_key: str,
        client_request_id: Optional[str],
    ) -> tuple[Optional[sqlite3.Row], list[sqlite3.Row]]:
        """Query client_request_id, dedup_key, and wide manual scope (no SQL broker filter!)."""
        by_req_id = (
            conn.execute(
                "SELECT * FROM cash_flow WHERE client_request_id = ?",
                (client_request_id,),
            ).fetchone()
            if client_request_id
            else None
        )
        by_dedup = conn.execute(
            "SELECT * FROM cash_flow WHERE dedup_key = ?",
            (expected_dedup_key,),
        ).fetchall()
        # Wide scope via idx_cash_flow_manual_scope(account, flow_date, currency).
        # Never filter by raw broker in SQL so leading/trailing ASCII/full-width spaces
        # or tabs on historical pending rows are normalized in Python by ManualCashFlowFacts.
        scope_rows = conn.execute(
            """
            SELECT * FROM cash_flow
            WHERE account = ? AND flow_date = ? AND currency = ?
            ORDER BY record_id ASC
            """,
            (account, flow_date_iso, currency),
        ).fetchall()

        fetched_at = datetime.now(UTC)
        matched_by_rid: dict[str, sqlite3.Row] = {}
        for row in (*by_dedup, *scope_rows):
            rid = str(row["record_id"])
            if rid in matched_by_rid:
                continue
            stored_key = row["dedup_key"]
            if stored_key == expected_dedup_key:
                matched_by_rid[rid] = row
                continue
            raw_rec = _row_to_raw_cash_flow_record(row, fetched_at=fetched_at)
            manual, _issues = ManualCashFlowFacts.validate(raw_rec)
            if manual is not None and manual.expected_dedup_key == expected_dedup_key:
                matched_by_rid[rid] = row
        matched_rows = [matched_by_rid[rid] for rid in sorted(matched_by_rid)]
        return by_req_id, matched_rows

    @staticmethod
    def _evaluate_step_a_conflict(
        *,
        by_req_id: Optional[sqlite3.Row],
        matched_rows: list[sqlite3.Row],
        expected_dedup_key: str,
        request_digest: str,
        client_request_id: Optional[str],
    ) -> Optional[str]:
        """Return existing record_id on valid idempotent replay, None on fresh insert, or raise 409."""
        if by_req_id is not None:
            req_rid = str(by_req_id["record_id"])
            for row in matched_rows:
                if str(row["record_id"]) != req_rid:
                    raise CashFlowApiError(
                        f"client_request_id={client_request_id!r} (record_id={req_rid}) conflicts "
                        f"with another cash_flow row (record_id={row['record_id']}) sharing the same business key",
                        code="CASH_FLOW_IDENTITY_CONFLICT",
                        status_code=409,
                        details={
                            "client_request_id": client_request_id,
                            "request_record_id": req_rid,
                            "conflicting_record_id": str(row["record_id"]),
                        },
                    )
            if str(by_req_id["request_digest"] or "") != request_digest:
                raise CashFlowApiError(
                    f"client_request_id={client_request_id!r} was already used with different request payload",
                    code="CASH_FLOW_REQUEST_ID_CONFLICT",
                    status_code=409,
                    details={
                        "client_request_id": client_request_id,
                        "record_id": req_rid,
                    },
                )
            return req_rid

        if matched_rows:
            hit = matched_rows[0]
            hit_rid = str(hit["record_id"])
            stored_key = hit["dedup_key"]
            if stored_key is None or not str(stored_key).strip():
                raise CashFlowApiError(
                    f"a pending cash_flow row ({hit_rid}) already exists with the same canonical identity; "
                    "reconcile the pending row instead of creating a duplicate",
                    code="CASH_FLOW_PENDING_DUPLICATE",
                    status_code=409,
                    details={"record_id": hit_rid, "expected_dedup_key": expected_dedup_key},
                )
            if str(stored_key) != expected_dedup_key:
                raise CashFlowApiError(
                    f"an existing cash_flow row ({hit_rid}) matches the canonical identity with a stale dedup_key; "
                    "reconcile it first",
                    code="CASH_FLOW_STALE_DEDUP_CONFLICT",
                    status_code=409,
                    details={
                        "record_id": hit_rid,
                        "stored_dedup_key": str(stored_key),
                        "expected_dedup_key": expected_dedup_key,
                    },
                )
            raise CashFlowApiError(
                f"duplicate cash_flow already exists (record_id={hit_rid})",
                code="CASH_FLOW_DEDUP_CONFLICT",
                status_code=409,
                details={"record_id": hit_rid, "dedup_key": expected_dedup_key},
            )
        return None

    def _fx_confirmation_meta(self, fx_ev: dict[str, Any], *, actor: str, client_request_id: Optional[str] = None) -> dict[str, Any]:
        meta: dict[str, Any] = {
            **CashFlowEffectService._operator_context(),
            "actor": actor,
        }
        if client_request_id is not None:
            meta["client_request_id"] = client_request_id
        for key in ("flow_date", "quote_date", "fetched_at", "used_prior_quote_date"):
            if key in fx_ev and fx_ev[key] is not None:
                meta[key] = fx_ev[key]
        return meta

    def create_cash_flow(
        self,
        *,
        account: str,
        broker: str,
        flow_date: str | date,
        amount: Decimal | str | int,
        currency: str,
        remark: Optional[str] = None,
        exchange_rate: Optional[Decimal | str | int] = None,
        rate_date: Optional[str | date] = None,
        rate_source: Optional[str] = None,
        exchange_rate_evidence_type: Optional[str] = None,
        client_request_id: Optional[str] = None,
        dry_run: bool = True,
        confirm: bool = False,
        actor: str = "lynx_api",
        auto_fx: bool = False,
    ) -> Dict[str, Any]:
        """Create an external cash flow with Step A/B/C atomicity, drift checks & discovery."""
        self._require_sqlite_storage()
        if not dry_run:
            if not confirm:
                raise CashFlowApiError(
                    "creating a cash flow with dry_run=False requires explicit confirm=True",
                    code="CONFIRMATION_REQUIRED",
                    status_code=400,
                )
            if not client_request_id or not str(client_request_id).strip():
                raise CashFlowApiError(
                    "creating a cash flow with dry_run=False requires client_request_id",
                    code="CLIENT_REQUEST_ID_REQUIRED",
                    status_code=422,
                )

        if not dry_run and str(currency or "").strip().upper() != "CNY":
            self._preflight_operation_store_ready()

        prepared = self._prepare_create_request(
            account=account,
            broker=broker,
            flow_date=flow_date,
            amount=amount,
            currency=currency,
            remark=remark,
            exchange_rate=exchange_rate,
            rate_date=rate_date,
            rate_source=rate_source,
            exchange_rate_evidence_type=exchange_rate_evidence_type,
            auto_fx=auto_fx,
        )
        cleaned_req_id = str(client_request_id).strip() if client_request_id else None
        fx_pending = bool(prepared.get("fx_pending"))

        # Strict zero-write preview (including dry_run=True, confirm=True!)
        if dry_run:
            with self.storage.connection_manager.read_connection() as conn:
                by_req_id, matched_rows = self._inspect_step_a_candidates(
                    conn,
                    account=prepared["account"],
                    flow_date_iso=prepared["flow_date"].isoformat(),
                    currency=prepared["currency"],
                    expected_dedup_key=prepared["expected_dedup_key"],
                    client_request_id=cleaned_req_id,
                )
            replayed_rid = self._evaluate_step_a_conflict(
                by_req_id=by_req_id,
                matched_rows=matched_rows,
                expected_dedup_key=prepared["expected_dedup_key"],
                request_digest=prepared["request_digest"],
                client_request_id=cleaned_req_id,
            )
            return {
                "success": True,
                "status_code": 200,
                "dry_run": True,
                "applied": False,
                "replayed": replayed_rid is not None,
                "record_id": replayed_rid,
                "managed_futu": prepared["managed_futu"],
                "expected_dedup_key": prepared["expected_dedup_key"],
                "request_digest": prepared["request_digest"],
                "fx_status": "pending_fx" if fx_pending else "resolved",
                **({"fx_reason": prepared["fx_pending_reason"]} if fx_pending else {}),
                "cash_flow": {
                    "account": prepared["account"],
                    "broker": prepared["canonical_broker"],
                    "flow_date": prepared["flow_date"].isoformat(),
                    "amount": canonical_holding_number(prepared["amount"]),
                    "currency": prepared["currency"],
                    "flow_type": prepared["flow_type"],
                    "exchange_rate": canonical_holding_number(prepared["exchange_rate"]) if prepared["exchange_rate"] is not None else None,
                    "cny_amount": canonical_holding_number(prepared["cny_amount"]) if prepared["cny_amount"] is not None else None,
                    "dedup_key": None if fx_pending else prepared["expected_dedup_key"],
                    "remark": prepared["remark"],
                    "fx_evidence": prepared["fx_evidence"],
                },
            }

        # ========== Step A: Main DB single-tx commit ==========
        q_dir = self._quiesce_data_dir()
        replayed = False
        replayed_row_pending_fx = False
        record_id = ""
        write_seq: Optional[int] = None
        with ExitStack() as stack:
            stack.enter_context(host_quiesce_shared(data_dir=q_dir))
            stack.enter_context(process_lock(account_lock_key(account), data_dir=q_dir))
            with self.storage.connection_manager.write_transaction() as conn:
                live_brokers = self._account_brokers_in_conn(conn, account)
                evaluate_cash_flow_broker_policy(
                    raw_broker=broker,
                    manages_cash=bool(self.evidence_store.manages_cash(account)),
                    existing_brokers=live_brokers,
                )
                by_req_id, matched_rows = self._inspect_step_a_candidates(
                    conn,
                    account=prepared["account"],
                    flow_date_iso=prepared["flow_date"].isoformat(),
                    currency=prepared["currency"],
                    expected_dedup_key=prepared["expected_dedup_key"],
                    client_request_id=cleaned_req_id,
                )
                existing_rid = self._evaluate_step_a_conflict(
                    by_req_id=by_req_id,
                    matched_rows=matched_rows,
                    expected_dedup_key=prepared["expected_dedup_key"],
                    request_digest=prepared["request_digest"],
                    client_request_id=cleaned_req_id,
                )
                if existing_rid is not None:
                    replayed = True
                    record_id = existing_rid
                    row_q = conn.execute(
                        "SELECT exchange_rate, cny_amount FROM cash_flow WHERE record_id = ?",
                        (record_id,),
                    ).fetchone()
                    replayed_row_pending_fx = bool(
                        row_q is not None
                        and (row_q["exchange_rate"] is None or row_q["cny_amount"] is None)
                    )
                else:
                    now_utc = utc_now_iso()
                    record_id = f"cf_{uuid.uuid4().hex[:16]}"
                    rate_db = None if fx_pending else canonical_decimal_text(prepared["exchange_rate"], field_name="exchange_rate")
                    cny_db = None if fx_pending else canonical_decimal_text(prepared["cny_amount"], field_name="cny_amount")
                    dedup_db = None if fx_pending else prepared["expected_dedup_key"]
                    conn.execute(
                        """
                        INSERT INTO cash_flow(
                            record_id, flow_date, account, broker, amount, currency,
                            flow_type, exchange_rate, cny_amount, dedup_key, source,
                            remark, client_request_id, request_digest,
                            source_updated_at, created_at_utc, updated_at_utc, imported_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', ?, ?, ?, NULL, ?, ?, NULL)
                        """,
                        (
                            record_id,
                            prepared["flow_date"].isoformat(),
                            prepared["account"],
                            prepared["canonical_broker"],
                            canonical_decimal_text(prepared["amount"], field_name="amount"),
                            prepared["currency"],
                            prepared["flow_type"],
                            rate_db,
                            cny_db,
                            dedup_db,
                            prepared["remark"],
                            cleaned_req_id,
                            prepared["request_digest"],
                            now_utc,
                            now_utc,
                        ),
                    )
                    record_audit_log_in_tx(
                        conn,
                        entity_type="cash_flow",
                        record_id=record_id,
                        account=prepared["account"],
                        action="create",
                        actor=actor,
                        before=None,
                        after={
                            "record_id": record_id,
                            "account": prepared["account"],
                            "broker": prepared["canonical_broker"],
                            "flow_date": prepared["flow_date"].isoformat(),
                            "amount": canonical_holding_number(prepared["amount"]),
                            "currency": prepared["currency"],
                            "flow_type": prepared["flow_type"],
                            "exchange_rate": canonical_holding_number(prepared["exchange_rate"]) if prepared["exchange_rate"] is not None else None,
                            "cny_amount": canonical_holding_number(prepared["cny_amount"]) if prepared["cny_amount"] is not None else None,
                            "dedup_key": dedup_db,
                            "fx_pending": fx_pending,
                            "client_request_id": cleaned_req_id,
                        },
                        reason="cash_flow_api_create",
                        created_at_utc=now_utc,
                    )
                    write_seq = bump_write_seq(conn)

        if callable(self._after_step_a_hook):
            self._after_step_a_hook(record_id, replayed)

        effective_fx_pending = replayed_row_pending_fx if replayed else fx_pending
        if effective_fx_pending:
            return {
                "success": True,
                "status_code": 200 if replayed else 201,
                "dry_run": False,
                "applied": True,
                "replayed": replayed,
                "record_id": record_id,
                "managed_futu": prepared["managed_futu"],
                "expected_dedup_key": prepared["expected_dedup_key"],
                "request_digest": prepared["request_digest"],
                "fx_status": "pending_fx",
                "fx_reason": prepared.get("fx_pending_reason") or "pending_fx",
                "fx_confirmation": None,
                "discovery_status": "pending_fx",
                "effect": None,
                **({"write_seq": write_seq} if write_seq is not None else {}),
            }

        # ========== Step B: Foreign-currency FX confirmation under shared record lock ==========
        fx_confirmation_result: Optional[dict[str, Any]] = None
        if prepared["currency"] != "CNY":
            fx_ev = prepared["fx_evidence"]
            with host_quiesce_shared(data_dir=q_dir), process_lock(
                cash_flow_record_lock_key(record_id),
                data_dir=q_dir,
            ):
                live_records = self.storage.get_raw_cash_flows(record_id=record_id)
                if len(live_records) != 1:
                    raise CashFlowApiError(
                        f"cash_flow row {record_id} disappeared before Step B FX confirmation",
                        code="CASH_FLOW_ROW_DRIFTED",
                        status_code=409,
                        details={"record_id": record_id},
                    )
                live_facts, live_issues = CompletedCashFlowFacts.validate(live_records[0])
                if live_facts is None:
                    raise CashFlowApiError(
                        f"cash_flow row {record_id} became invalid before Step B FX confirmation",
                        code="CASH_FLOW_ROW_DRIFTED",
                        status_code=409,
                        details={
                            "record_id": record_id,
                            "issues": [i.as_dict() for i in live_issues],
                        },
                    )
                live_fp = cash_flow_generated_fingerprint(live_facts)
                auto_fx_replay = bool(replayed and auto_fx and exchange_rate is None)
                if auto_fx_replay:
                    op_store = self._get_operation_store()
                    existing_conf = op_store.latest_fx_confirmation(record_id)
                    if (
                        existing_conf is not None
                        and str(existing_conf.get("source_hash") or "") == live_fp
                    ):
                        fx_confirmation_result = {
                            "replayed": True,
                            "confirmation": existing_conf,
                        }
                if fx_confirmation_result is None:
                    if fx_ev is None or (
                        _facts_tuple(live_facts) != _facts_tuple(prepared["completed_facts"])
                        or live_fp != prepared["request_fingerprint"]
                    ):
                        raise CashFlowApiError(
                            f"cash_flow row {record_id} drifted from request facts before FX confirmation; "
                            "use explicit fx-confirm after reviewing the live row",
                            code="CASH_FLOW_ROW_DRIFTED",
                            status_code=409,
                            details={
                                "record_id": record_id,
                                "expected_fingerprint": prepared["request_fingerprint"],
                                "live_fingerprint": live_fp,
                            },
                        )
                    live_row_dict = {
                        "record_id": record_id,
                        "flow_date": live_facts.flow_date.isoformat(),
                        "exchange_rate": canonical_holding_number(live_facts.exchange_rate),
                        "cny_amount": canonical_holding_number(live_facts.cny_amount),
                        "generated_fingerprint": live_fp,
                    }
                    # Defer OperationStateStore initialization until after all drift checks pass
                    # so a rejected Step B performs strictly zero writes (including DB creation).
                    op_store = self._get_operation_store()
                    try:
                        fx_confirmation_result = op_store.record_fx_confirmation_if_absent_or_matching(
                            confirmation_id=uuid.uuid4().hex,
                            record_id=record_id,
                            row=live_row_dict,
                            source_hash=live_fp,
                            exchange_rate=canonical_holding_number(live_facts.exchange_rate),
                            exchange_rate_date=fx_ev["exchange_rate_date"],
                            exchange_rate_source=fx_ev["exchange_rate_source"],
                            exchange_rate_evidence_type=fx_ev["exchange_rate_evidence_type"],
                            cny_amount=canonical_holding_number(live_facts.cny_amount),
                            confirmation=self._fx_confirmation_meta(
                                fx_ev,
                                actor=actor,
                                client_request_id=cleaned_req_id,
                            ),
                        )
                    except FXConfirmationConflictError as exc:
                        raise CashFlowApiError(
                            str(exc),
                            code="FX_CONFIRMATION_CONFLICT",
                            status_code=409,
                            details={"record_id": record_id},
                        ) from exc

        # ========== Step C: Post-unlock targeted discovery ==========
        effect: Optional[dict[str, Any]] = None
        discovery_status = "discovered"
        discovery_error: Optional[str] = None
        status_code = 200 if replayed else 201
        try:
            effect_svc = self._get_effect_service()
            effect_svc.scan()
            effect = effect_svc.store.get_latest_for_record(record_id, effect_kind="cash_flow")
            if effect is None:
                discovery_status = "pending_scan"
                status_code = 202
        except Exception as exc:
            discovery_status = "pending_scan"
            discovery_error = str(exc) or exc.__class__.__name__
            status_code = 202

        return {
            "success": True,
            "status_code": status_code,
            "dry_run": False,
            "applied": True,
            "replayed": replayed,
            "record_id": record_id,
            "managed_futu": prepared["managed_futu"],
            "expected_dedup_key": prepared["expected_dedup_key"],
            "request_digest": prepared["request_digest"],
            "fx_status": "resolved",
            "fx_confirmation": fx_confirmation_result,
            "discovery_status": discovery_status,
            **({"discovery_error": discovery_error} if discovery_error else {}),
            "effect": effect,
            **({"write_seq": write_seq} if write_seq is not None else {}),
        }

    def update_cash_flow(
        self,
        record_id: str,
        *,
        account: str,
        expected_updated_at_utc: str,
        actor: str = "mino_web",
        reason: str = "web_edit",
        auto_fx: bool = False,
        **fields,
    ) -> Dict[str, Any]:
        return self._mutate_cash_flow(
            record_id,
            account=account,
            expected_updated_at_utc=expected_updated_at_utc,
            actor=actor,
            reason=reason,
            fields=fields,
            auto_fx=auto_fx,
        )

    def delete_cash_flow(
        self,
        record_id: str,
        *,
        account: str,
        expected_updated_at_utc: str,
        confirm: bool = False,
        actor: str = "mino_web",
        reason: str = "web_delete",
        reversal_action: Optional[str] = None,
        auto_close_delete_effect: bool = False,
    ) -> Dict[str, Any]:
        if confirm is not True:
            raise CashFlowApiError("confirmation required", code="CONFIRMATION_REQUIRED", status_code=400)
        if reversal_action is not None and reversal_action not in {"apply_delta", "already_reflected"}:
            raise CashFlowApiError("invalid reversal_action", code="INVALID_EFFECT_INPUT", status_code=422)
        return self._mutate_cash_flow(
            record_id,
            account=account,
            expected_updated_at_utc=expected_updated_at_utc,
            actor=actor,
            reason=reason,
            fields=None,
            reversal_action=reversal_action,
            auto_close_delete_effect=auto_close_delete_effect,
        )

    def preview_delete_cash_flow(
        self,
        record_id: str,
        *,
        account: str,
        external_action: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read-only zero-write preview of deleting a cash flow and optional reversal."""
        self._require_sqlite_storage()
        if external_action is not None and external_action not in {"apply_delta", "already_reflected"}:
            raise CashFlowApiError("invalid external_action", code="INVALID_EFFECT_INPUT", status_code=422)
        with self.storage.connection_manager.read_connection() as conn:
            row = conn.execute("SELECT * FROM cash_flow WHERE record_id=?", (record_id,)).fetchone()
            if row is None or row["account"] != account:
                raise CashFlowApiError("not found", code="CASH_FLOW_NOT_FOUND", status_code=404)
            self._require_active_account(account, conn=conn)
            row_dict = dict(row)
        effect_svc = self._get_readonly_effect_service()
        latest = effect_svc.store.get_latest_for_record(record_id, effect_kind="cash_flow")
        if latest and latest["state"] in _PROTECTED_INFLIGHT_STATES:
            raise CashFlowApiError("effect in progress", code="EFFECT_APPLYING_IN_PROGRESS", status_code=409)

        if latest is None:
            return {
                "success": True,
                "record_id": record_id,
                "will_create_effect": False,
                "requires_reversal_choice": False,
                "mode": "none",
                "target_rows": [],
                "updated_at_utc": row_dict["updated_at_utc"],
            }

        all_versions = [
            eff for eff in effect_svc.store.list_effects(latest_only=False)
            if eff["effect_kind"] == "cash_flow" and eff["record_id"] == record_id
        ]
        reversal_base = deletion_reversal_baseline(all_versions)
        if reversal_base is not None:
            prev_source = reversal_base.get("source") or {}
            deletion_source = {**prev_source, "deleted": True, "signed_amount": "0.00"}
            legs = cash_flow_operations(deletion_source, prev_source)
            manual_legs = [
                (src, delta)
                for src, delta in legs
                if holding_broker_scope(src.get("broker")) != "futu" and delta != 0
            ]
            if not manual_legs:
                return {
                    "success": True,
                    "record_id": record_id,
                    "will_create_effect": True,
                    "requires_reversal_choice": False,
                    "mode": "record_only",
                    "target_rows": [],
                    "updated_at_utc": row_dict["updated_at_utc"],
                }
            target_rows: list[dict[str, Any]] = []
            if external_action in {"apply_delta", "already_reflected"}:
                cash_assets = {"CNY": "CNY-CASH", "USD": "USD-CASH", "HKD": "HKD-CASH"}
                for leg_src, delta in manual_legs:
                    leg_account = str(leg_src.get("account") or account)
                    leg_broker = str(leg_src.get("broker") or "")
                    leg_ccy = str(leg_src.get("currency") or "").upper()
                    asset_id = cash_assets.get(leg_ccy, f"{leg_ccy}-CASH")
                    live = self.storage.holdings.find_holding_decimal_row(
                        account=leg_account,
                        broker=leg_broker,
                        asset_id=asset_id,
                    )
                    before_qty = Decimal(str(live["quantity"])) if live is not None else Decimal("0")
                    eff_delta = delta if external_action == "apply_delta" else Decimal("0")
                    target_qty = (before_qty + eff_delta).quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP)
                    if external_action == "apply_delta" and target_qty < 0:
                        raise CashFlowApiError(
                            "cash balance cannot be negative after reversal",
                            code="NEGATIVE_CASH_BALANCE",
                            status_code=422,
                        )
                    target_rows.append({
                        "target": {
                            "account": leg_account,
                            "broker": leg_broker,
                            "currency": leg_ccy,
                            "asset_id": asset_id,
                        },
                        "before": {"quantity": canonical_holding_number(before_qty.quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP))},
                        "delta": canonical_holding_number(eff_delta.quantize(CASH_FLOW_MONEY_QUANT, rounding=ROUND_HALF_UP)),
                        "target_quantity": canonical_holding_number(target_qty),
                    })
            return {
                "success": True,
                "record_id": record_id,
                "will_create_effect": True,
                "requires_reversal_choice": True,
                "mode": "apply",
                "external_action": external_action,
                "target_rows": target_rows,
                "updated_at_utc": row_dict["updated_at_utc"],
            }

        return {
            "success": True,
            "record_id": record_id,
            "will_create_effect": True,
            "requires_reversal_choice": False,
            "mode": "record_only",
            "target_rows": [],
            "updated_at_utc": row_dict["updated_at_utc"],
        }

    def _prefetch_auto_fx_for_update(
        self,
        *,
        record_id: str,
        account: str,
        fields: dict[str, Any],
    ) -> Optional[tuple[Optional[Decimal], Optional[dict[str, Any]], Optional[str]]]:
        """Resolve external historical FX outside the SQLite write transaction when needed."""
        currency = str(fields.get("currency") or "").strip().upper()
        if currency == "CNY" or currency not in _SUPPORTED_CURRENCIES:
            return None
        if fields.get("exchange_rate") not in (None, "") or fields.get("rate_source") not in (None, ""):
            return None
        parsed_date = _parse_strict_date(fields.get("flow_date"), field_name="flow_date")
        with self.storage.connection_manager.read_connection() as conn:
            row = conn.execute("SELECT * FROM cash_flow WHERE record_id=?", (record_id,)).fetchone()
        if row is not None and row["account"] == account:
            before_row = dict(row)
            if (
                str(before_row.get("flow_date") or "") == parsed_date.isoformat()
                and str(before_row.get("currency") or "").upper() == currency
            ):
                reused = self._resolve_reusable_fx_evidence(
                    record_id=record_id,
                    flow_date=parsed_date,
                    before_row=before_row,
                )
                if reused is not None:
                    return reused[0], reused[1], None
        try:
            fetched = self._get_fx_service().fetch_historical_rate_with_evidence(currency, parsed_date)
            rate_dec = _parse_positive_rate(fetched["rate"])
            normalized_source = normalize_cash_flow_rate_source(fetched["source"])
            return rate_dec, {
                "exchange_rate_date": str(fetched["quote_date"]),
                "exchange_rate_source": normalized_source,
                "exchange_rate_evidence_type": "provider",
                "flow_date": str(fetched["flow_date"]),
                "quote_date": str(fetched["quote_date"]),
                "fetched_at": str(fetched["fetched_at"]),
                "used_prior_quote_date": bool(fetched.get("used_prior_quote_date", False)),
            }, None
        except FxHistoricalRateUnavailableError as exc:
            return None, None, exc.reason
        except Exception:
            return None, None, "provider_error"

    def _mutate_cash_flow(
        self,
        record_id,
        *,
        account,
        expected_updated_at_utc,
        actor,
        reason,
        fields,
        auto_fx: bool = False,
        reversal_action: Optional[str] = None,
        auto_close_delete_effect: bool = False,
    ):
        self._require_sqlite_storage()
        if fields is not None and str(fields.get("currency") or "").strip().upper() != "CNY":
            self._preflight_operation_store_ready()
        q_dir = self._quiesce_data_dir()
        effect_svc = self._get_effect_service()
        prefetched_fx = (
            self._prefetch_auto_fx_for_update(record_id=record_id, account=account, fields=fields)
            if fields is not None and auto_fx
            else None
        )
        prepared: Optional[dict[str, Any]] = None
        with host_quiesce_shared(data_dir=q_dir), process_lock(
            account_lock_key(account), data_dir=q_dir
        ), process_lock(cash_flow_record_lock_key(record_id), data_dir=q_dir):
            with self.storage.connection_manager.write_transaction() as conn:
                row = conn.execute("SELECT * FROM cash_flow WHERE record_id=?", (record_id,)).fetchone()
                if row is None or row["account"] != account:
                    raise CashFlowApiError("not found", code="CASH_FLOW_NOT_FOUND", status_code=404)
                before = dict(row)
                self._require_active_account(account, conn=conn)
                if not expected_updated_at_utc or row["updated_at_utc"] != expected_updated_at_utc:
                    raise CashFlowApiError("version conflict", code="CASH_FLOW_VERSION_CONFLICT", status_code=409)
                prior_effect = latest = effect_svc.store.get_latest_for_record(record_id, effect_kind="cash_flow")
                if latest and latest["state"] in _PROTECTED_INFLIGHT_STATES:
                    raise CashFlowApiError("effect in progress", code="EFFECT_APPLYING_IN_PROGRESS", status_code=409)
                now = utc_now_iso()
                if fields is None:
                    conn.execute("DELETE FROM cash_flow WHERE record_id=? AND updated_at_utc=?",
                                 (record_id, expected_updated_at_utc))
                    after = None
                else:
                    resolved_source = str(before.get("source") or "").strip() or "manual"
                    prepared = self._prepare_create_request(
                        account=account,
                        source=resolved_source,
                        conn=conn,
                        auto_fx=auto_fx,
                        existing_record_id=record_id,
                        before_row=before,
                        prefetched_fx=prefetched_fx,
                        **{
                            key: fields.get(key)
                            for key in (
                                "broker", "flow_date", "amount", "currency", "remark", "exchange_rate",
                                "rate_date", "rate_source", "exchange_rate_evidence_type",
                            )
                        },
                    )
                    _, candidates = self._inspect_step_a_candidates(
                        conn, account=account, flow_date_iso=prepared["flow_date"].isoformat(),
                        currency=prepared["currency"], expected_dedup_key=prepared["expected_dedup_key"],
                        client_request_id=None)
                    self._evaluate_step_a_conflict(
                        by_req_id=None, matched_rows=[r for r in candidates if r["record_id"] != record_id],
                        expected_dedup_key=prepared["expected_dedup_key"],
                        request_digest=prepared["request_digest"], client_request_id=None)
                    fx_pending = bool(prepared.get("fx_pending"))
                    changes = {
                        "flow_date": prepared["flow_date"].isoformat(), "broker": prepared["canonical_broker"],
                        "amount": canonical_decimal_text(prepared["amount"], field_name="amount"),
                        "currency": prepared["currency"], "flow_type": prepared["flow_type"],
                        "exchange_rate": None if fx_pending else canonical_holding_number(prepared["exchange_rate"]),
                        "cny_amount": None if fx_pending else canonical_holding_number(prepared["cny_amount"]),
                        "dedup_key": None if fx_pending else prepared["expected_dedup_key"],
                        "remark": prepared["remark"],
                        "updated_at_utc": now, "source": resolved_source,
                        # An edited request must never replay as the original create payload.
                        "request_digest": prepared["request_digest"],
                    }
                    conn.execute("UPDATE cash_flow SET " + ",".join(k+"=?" for k in changes)
                                 + " WHERE record_id=? AND updated_at_utc=?",
                                 (*changes.values(), record_id, expected_updated_at_utc))
                    after = {**before, **changes}
                record_audit_log_in_tx(conn, entity_type="cash_flow", record_id=record_id,
                                       account=account, action="delete" if fields is None else "update",
                                       actor=actor, before=before, after=after, reason=reason, created_at_utc=now)
                write_seq = bump_write_seq(conn)
            if fields is not None and prepared is not None and not prepared.get("fx_pending") and prepared["currency"] != "CNY":
                live = CompletedCashFlowFacts.require(self.storage.get_raw_cash_flows(record_id=record_id)[0])
                if cash_flow_generated_fingerprint(live) != prepared["request_fingerprint"]:
                    raise CashFlowApiError("row drifted", code="CASH_FLOW_ROW_DRIFTED", status_code=409)
                ev = prepared["fx_evidence"]
                op_store = self._get_operation_store()
                evidence = dict(
                    source_hash=prepared["request_fingerprint"],
                    exchange_rate=canonical_holding_number(live.exchange_rate),
                    exchange_rate_date=ev["exchange_rate_date"],
                    exchange_rate_source=ev["exchange_rate_source"],
                    exchange_rate_evidence_type=ev["exchange_rate_evidence_type"],
                    cny_amount=canonical_holding_number(live.cny_amount))
                previous_fx = op_store.latest_fx_confirmation(record_id)
                arguments = dict(
                    confirmation_id=uuid.uuid4().hex,
                    record_id=record_id,
                    **evidence,
                    confirmation=self._fx_confirmation_meta(ev, actor=actor),
                )
                if previous_fx and all(str(previous_fx.get(k)) == str(v) for k, v in evidence.items()):
                    op_store.record_fx_confirmation_if_absent_or_matching(
                        **arguments, row={"record_id": record_id, "flow_date": live.flow_date.isoformat(),
                                          "generated_fingerprint": prepared["request_fingerprint"],
                                          "exchange_rate": evidence["exchange_rate"], "cny_amount": evidence["cny_amount"]})
                else:
                    # Explicit edits re-sign changed facts/evidence; retain the old audit binding.
                    op_store.record_fx_confirmation(**arguments)

        if fields is not None and prepared is not None and prepared.get("fx_pending"):
            return {
                "success": True,
                "status_code": 200,
                "record_id": record_id,
                "deleted": False,
                "cash_flow": after,
                "write_seq": write_seq,
                "effect": None,
                "fx_status": "pending_fx",
                "fx_reason": prepared["fx_pending_reason"],
                "discovery_status": "pending_fx",
            }

        try:
            effect_svc.scan()
            latest = effect_svc.store.get_latest_for_record(record_id, effect_kind="cash_flow")
            discovered = (prior_effect is None or bool(latest and (latest.get("source") or {}).get("deleted"))) if fields is None else latest is not None
        except Exception:
            latest, discovered = None, False

        reversal_status: Optional[str] = None
        reversal_error_code: Optional[str] = None
        status_code = 200 if discovered else 202
        if (
            fields is None
            and discovered
            and latest is not None
            and (latest.get("source") or {}).get("deleted")
            and latest.get("state") == "pending"
            and (reversal_action is not None or auto_close_delete_effect)
        ):
            eff_mode = latest.get("mode")
            action_to_use: Optional[str] = None
            should_run = False
            if eff_mode == "apply":
                # Resolve reversal legs from the true applied manual-balance baseline
                all_versions = [
                    eff for eff in effect_svc.store.list_effects(latest_only=False)
                    if eff["effect_kind"] == "cash_flow" and eff["record_id"] == record_id
                ]
                reversal_base = deletion_reversal_baseline(all_versions)
                prev_src = (reversal_base or prior_effect or {}).get("source") or {}
                legs = cash_flow_operations(latest.get("source") or {}, prev_src)
                has_manual = any(holding_broker_scope(s.get("broker")) != "futu" and d != 0 for s, d in legs)
                if has_manual and reversal_action in {"apply_delta", "already_reflected"}:
                    action_to_use = reversal_action
                    should_run = True
                elif not has_manual and auto_close_delete_effect:
                    should_run = True
            elif eff_mode == "record_only" and auto_close_delete_effect:
                should_run = True

            if should_run:
                try:
                    preview_res = self.preview_effect(
                        latest["effect_id"],
                        expected_account=account,
                        external_action=action_to_use,
                    )
                    confirm_res = self.confirm_effect(
                        latest["effect_id"],
                        expected_account=account,
                        preview_hash=preview_res["preview_hash"],
                        confirm=True,
                        external_action=action_to_use,
                    )
                    if confirm_res.get("success") is False:
                        reversal_status = "pending_reconcile"
                        reversal_error_code = str(confirm_res.get("status") or "EFFECT_REVIEW_REQUIRED")
                        latest = confirm_res.get("effect") or effect_svc.store.get_latest_for_record(record_id, effect_kind="cash_flow")
                        status_code = 202
                    else:
                        reversal_status = "completed"
                        latest = confirm_res.get("effect") or latest
                except Exception as exc:
                    reversal_status = "pending_reconcile"
                    reversal_error_code = getattr(exc, "code", None) or (
                        "NEGATIVE_CASH_BALANCE" if "cannot be negative" in str(exc).lower()
                        else "PRECEDING_NAV_REQUIRED" if "preceding final nav" in str(exc).lower()
                        else "EFFECT_REVIEW_REQUIRED"
                    )
                    latest = effect_svc.store.get_latest_for_record(record_id, effect_kind="cash_flow")
                    status_code = 202

        return {
            "success": True,
            "status_code": status_code,
            "record_id": record_id,
            "deleted": fields is None,
            "cash_flow": after,
            "write_seq": write_seq,
            "effect": latest,
            "fx_status": "resolved",
            "discovery_status": "discovered" if discovered else "pending_scan",
            **({"reversal_status": reversal_status} if reversal_status is not None else {}),
            **({"reversal_error_code": reversal_error_code} if reversal_error_code is not None else {}),
        }

    def reconcile_pending_fx(
        self,
        *,
        account: Optional[str] = None,
        actor: str = "fx_backfill",
        run_scan: bool = True,
        deadline_monotonic: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Background-safe auto-retry backfill for foreign cash flows waiting for historical FX."""
        self._require_sqlite_storage()
        self._preflight_operation_store_ready()
        q_dir = self._quiesce_data_dir()
        with self.storage.connection_manager.read_connection() as conn:
            if account is not None:
                self._require_active_account(account, conn=conn)
                rows = conn.execute(
                    """
                    SELECT * FROM cash_flow
                    WHERE account = ? AND currency != 'CNY'
                      AND (exchange_rate IS NULL OR cny_amount IS NULL)
                    ORDER BY flow_date ASC, record_id ASC
                    """,
                    (account,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT cf.* FROM cash_flow cf
                    JOIN accounts a ON a.account_id = cf.account
                    WHERE a.status = 'active'
                      AND cf.currency != 'CNY'
                      AND (cf.exchange_rate IS NULL OR cf.cny_amount IS NULL)
                    ORDER BY cf.flow_date ASC, cf.record_id ASC
                    """,
                ).fetchall()
        candidates = [dict(r) for r in rows]
        backfilled = 0
        still_pending = 0
        skipped_deleted = 0
        skipped_drifted = 0
        skipped_conflict = 0
        timed_out = False
        touched_accounts: set[str] = set()
        results: list[dict[str, Any]] = []

        for idx, row in enumerate(candidates):
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                timed_out = True
                still_pending += len(candidates) - idx
                break
            rid = str(row["record_id"])
            row_account = str(row["account"])
            row_currency = str(row["currency"]).upper()
            row_flow_date = str(row["flow_date"])
            expected_updated = str(row["updated_at_utc"] or "")
            # Fetch FX outside all DB locks, honoring shared deadline budget
            try:
                fx_kwargs: Dict[str, Any] = {}
                if deadline_monotonic is not None:
                    fx_kwargs["deadline"] = deadline_monotonic
                fetched = self._get_fx_service().fetch_historical_rate_with_evidence(
                    row_currency,
                    row_flow_date,
                    **fx_kwargs,
                )
                rate_dec = _parse_positive_rate(fetched["rate"])
                normalized_source = normalize_cash_flow_rate_source(fetched["source"])
                fx_ev = {
                    "exchange_rate_date": str(fetched["quote_date"]),
                    "exchange_rate_source": normalized_source,
                    "exchange_rate_evidence_type": "provider",
                    "flow_date": str(fetched["flow_date"]),
                    "quote_date": str(fetched["quote_date"]),
                    "fetched_at": str(fetched["fetched_at"]),
                    "used_prior_quote_date": bool(fetched.get("used_prior_quote_date", False)),
                }
            except FxHistoricalRateUnavailableError as exc:
                still_pending += 1
                results.append({"record_id": rid, "status": "still_pending", "reason": exc.reason})
                continue
            except Exception:
                still_pending += 1
                results.append({"record_id": rid, "status": "still_pending", "reason": "provider_error"})
                continue

            effect_svc = self._get_effect_service()
            committed_fp: Optional[str] = None
            committed_cny: Optional[Decimal] = None
            with host_quiesce_shared(data_dir=q_dir), process_lock(
                account_lock_key(row_account), data_dir=q_dir
            ), process_lock(cash_flow_record_lock_key(rid), data_dir=q_dir):
                with self.storage.connection_manager.write_transaction() as conn:
                    acct_row = conn.execute("SELECT status FROM accounts WHERE account_id=?", (row_account,)).fetchone()
                    if acct_row is None or str(acct_row["status"]) != "active":
                        skipped_drifted += 1
                        results.append({"record_id": rid, "status": "skipped_archived"})
                        continue
                    live_row = conn.execute("SELECT * FROM cash_flow WHERE record_id=?", (rid,)).fetchone()
                    if live_row is None:
                        skipped_deleted += 1
                        results.append({"record_id": rid, "status": "skipped_deleted"})
                        continue
                    live_dict = dict(live_row)
                    if (
                        str(live_dict.get("updated_at_utc") or "") != expected_updated
                        or str(live_dict.get("flow_date") or "") != row_flow_date
                        or str(live_dict.get("currency") or "").upper() != row_currency
                        or (live_dict.get("exchange_rate") is not None and live_dict.get("cny_amount") is not None)
                    ):
                        skipped_drifted += 1
                        results.append({"record_id": rid, "status": "skipped_drifted"})
                        continue
                    latest_eff = effect_svc.store.get_latest_for_record(rid, effect_kind="cash_flow")
                    if latest_eff and latest_eff["state"] in _PROTECTED_INFLIGHT_STATES:
                        skipped_drifted += 1
                        results.append({"record_id": rid, "status": "skipped_inflight"})
                        continue
                    raw_rec = _row_to_raw_cash_flow_record(live_row, fetched_at=datetime.now(UTC))
                    manual_facts, issues = ManualCashFlowFacts.validate(raw_rec)
                    if manual_facts is None:
                        skipped_conflict += 1
                        results.append({"record_id": rid, "status": "skipped_invalid", "issues": [i.as_dict() for i in issues]})
                        continue
                    cny_dec = _compute_cny_amount_80(manual_facts.amount, rate_dec)
                    dedup_key = manual_facts.expected_dedup_key
                    dup = conn.execute(
                        "SELECT record_id FROM cash_flow WHERE dedup_key = ? AND record_id != ?",
                        (dedup_key, rid),
                    ).fetchone()
                    if dup is not None:
                        skipped_conflict += 1
                        results.append({"record_id": rid, "status": "skipped_dedup_conflict"})
                        continue
                    resolved_source = str(live_dict.get("source") or "").strip() or "manual"
                    completed_facts = CompletedCashFlowFacts.require(
                        RawCashFlowRecord(
                            record_id=rid,
                            raw_fields={
                                "flow_date": manual_facts.flow_date,
                                "account": manual_facts.account,
                                "broker": manual_facts.broker,
                                "amount": manual_facts.amount,
                                "currency": manual_facts.currency,
                                "flow_type": manual_facts.expected_flow_type,
                                "exchange_rate": rate_dec,
                                "cny_amount": cny_dec,
                                "dedup_key": dedup_key,
                                "source": resolved_source,
                                "remark": manual_facts.remark,
                            },
                            source="fx-backfill",
                        )
                    )
                    committed_fp = cash_flow_generated_fingerprint(completed_facts)
                    committed_cny = cny_dec
                    now_utc = utc_now_iso()
                    cur = conn.execute(
                        """
                        UPDATE cash_flow
                        SET flow_type = ?, exchange_rate = ?, cny_amount = ?, dedup_key = ?, updated_at_utc = ?
                        WHERE record_id = ? AND updated_at_utc = ?
                        """,
                        (
                            manual_facts.expected_flow_type,
                            canonical_decimal_text(rate_dec, field_name="exchange_rate"),
                            canonical_decimal_text(cny_dec, field_name="cny_amount"),
                            dedup_key,
                            now_utc,
                            rid,
                            expected_updated,
                        ),
                    )
                    if cur.rowcount != 1:
                        skipped_drifted += 1
                        results.append({"record_id": rid, "status": "skipped_drifted"})
                        continue
                    after_dict = {
                        **live_dict,
                        "flow_type": manual_facts.expected_flow_type,
                        "exchange_rate": canonical_holding_number(rate_dec),
                        "cny_amount": canonical_holding_number(cny_dec),
                        "dedup_key": dedup_key,
                        "updated_at_utc": now_utc,
                    }
                    record_audit_log_in_tx(
                        conn,
                        entity_type="cash_flow",
                        record_id=rid,
                        account=row_account,
                        action="fx_backfill",
                        actor=actor,
                        before=live_dict,
                        after=after_dict,
                        reason="pending_fx_auto_backfill",
                        created_at_utc=now_utc,
                    )
                    bump_write_seq(conn)
                if committed_fp is not None and committed_cny is not None:
                    op_store = self._get_operation_store()
                    op_store.record_fx_confirmation(
                        confirmation_id=uuid.uuid4().hex,
                        record_id=rid,
                        source_hash=committed_fp,
                        exchange_rate=canonical_holding_number(rate_dec),
                        exchange_rate_date=fx_ev["exchange_rate_date"],
                        exchange_rate_source=fx_ev["exchange_rate_source"],
                        exchange_rate_evidence_type=fx_ev["exchange_rate_evidence_type"],
                        cny_amount=canonical_holding_number(committed_cny),
                        confirmation=self._fx_confirmation_meta(fx_ev, actor=actor),
                    )
                    backfilled += 1
                    touched_accounts.add(row_account)
                    results.append({
                        "record_id": rid,
                        "status": "backfilled",
                        "exchange_rate": canonical_holding_number(rate_dec),
                        "quote_date": fx_ev["quote_date"],
                        "used_prior_quote_date": fx_ev["used_prior_quote_date"],
                    })

        if run_scan:
            for touched_account in sorted(touched_accounts):
                try:
                    self._get_effect_service().scan(account=touched_account)
                except Exception:
                    pass

        return {
            "success": True,
            "scanned": len(candidates),
            "backfilled": backfilled,
            "still_pending": still_pending,
            "skipped_deleted": skipped_deleted,
            "skipped_drifted": skipped_drifted,
            "skipped_conflict": skipped_conflict,
            "timed_out": timed_out,
            "records": results,
        }

    def _assert_effect_account(self, effect_id, expected_account):
        effect = self._get_effect_service().store.get_effect(effect_id)
        if not effect or (expected_account is not None and (
            effect.get("account") != expected_account or effect.get("effect_kind") != "cash_flow"
        )):
            raise CashFlowApiError("not found", code="EFFECT_NOT_FOUND", status_code=404)
        self._require_active_account(effect["account"])

    # ========== Explicit FX Confirmation (POST /cash-flows/{record_id}/fx-confirm) ==========

    def confirm_fx(
        self,
        record_id: str,
        *,
        exchange_rate: Decimal | str | int,
        rate_date: str | date,
        rate_source: str,
        exchange_rate_evidence_type: str = "manual_supplement",
        dry_run: bool = True,
        confirm: bool = False,
        actor: str = "lynx_api",
    ) -> Dict[str, Any]:
        """Explicit FX evidence confirmation sharing ``cash_flow_record_lock_key`` with Step B."""
        self._require_sqlite_storage()
        cleaned_rid = str(record_id or "").strip()
        if not cleaned_rid:
            raise CashFlowApiError(
                "record_id is required",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
            )
        if not dry_run and not confirm:
            raise CashFlowApiError(
                "fx-confirm with dry_run=False requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )

        resolved_rate = _parse_positive_rate(exchange_rate)
        parsed_rate_date = _parse_strict_date(rate_date, field_name="rate_date")
        try:
            normalized_source = normalize_cash_flow_rate_source(rate_source)
        except ValueError as exc:
            raise CashFlowApiError(
                str(exc),
                code="INVALID_FX_EVIDENCE",
                status_code=422,
            ) from exc
        resolved_ev_type = str(exchange_rate_evidence_type or "").strip()
        if resolved_ev_type not in ALLOWED_FX_EVIDENCE_TYPES:
            raise CashFlowApiError(
                f"exchange_rate_evidence_type must be one of {sorted(ALLOWED_FX_EVIDENCE_TYPES)}",
                code="INVALID_FX_EVIDENCE",
                status_code=422,
            )

        def _validate_live_row() -> tuple[RawCashFlowRecord, ManualCashFlowFacts, Optional[CompletedCashFlowFacts]]:
            rows = self.storage.get_raw_cash_flows(record_id=cleaned_rid)
            if not rows:
                raise CashFlowApiError(
                    f"cash_flow record not found: {cleaned_rid}",
                    code="CASH_FLOW_NOT_FOUND",
                    status_code=404,
                    details={"record_id": cleaned_rid},
                )
            raw = rows[0]
            manual, manual_issues = ManualCashFlowFacts.validate(raw)
            if manual is None:
                raise CashFlowApiError(
                    f"cash_flow row {cleaned_rid} failed manual validation",
                    code="INVALID_CASH_FLOW_ROW",
                    status_code=422,
                    details={"issues": [i.as_dict() for i in manual_issues]},
                )
            if manual.currency == "CNY":
                raise CashFlowApiError(
                    "CNY cash_flow does not accept foreign FX confirmation",
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                )
            if parsed_rate_date != manual.flow_date:
                raise CashFlowApiError(
                    f"rate_date ({parsed_rate_date.isoformat()}) must equal flow_date ({manual.flow_date.isoformat()})",
                    code="INVALID_FX_EVIDENCE",
                    status_code=422,
                )
            completed, _ = CompletedCashFlowFacts.validate(raw, manual=manual)
            return raw, manual, completed

        if dry_run:
            _, manual, completed = _validate_live_row()
            expected_cny = _compute_cny_amount_80(manual.amount, resolved_rate)
            if completed is not None and (
                completed.exchange_rate != resolved_rate or completed.cny_amount != expected_cny
            ):
                raise CashFlowApiError(
                    f"cash_flow row {cleaned_rid} has live exchange_rate={completed.exchange_rate} "
                    f"which disagrees with requested {resolved_rate}",
                    code="CASH_FLOW_ROW_DRIFTED",
                    status_code=409,
                    details={
                        "record_id": cleaned_rid,
                        "live_exchange_rate": canonical_holding_number(completed.exchange_rate),
                        "requested_exchange_rate": canonical_holding_number(resolved_rate),
                    },
                )
            return {
                "success": True,
                "dry_run": True,
                "applied": False,
                "record_id": cleaned_rid,
                "needs_reconcile": completed is None,
                "exchange_rate": canonical_holding_number(resolved_rate),
                "cny_amount": canonical_holding_number(expected_cny),
                "exchange_rate_date": parsed_rate_date.isoformat(),
                "exchange_rate_source": normalized_source,
                "exchange_rate_evidence_type": resolved_ev_type,
            }

        self._preflight_operation_store_ready()
        q_dir = self._quiesce_data_dir()
        with host_quiesce_shared(data_dir=q_dir), process_lock(
            cash_flow_record_lock_key(cleaned_rid),
            data_dir=q_dir,
        ):
            _, manual, completed = _validate_live_row()
            expected_cny = _compute_cny_amount_80(manual.amount, resolved_rate)
            if completed is None:
                # Preflight existing FX confirmation before mutating primary storage.
                proposed_completed = CompletedCashFlowFacts(
                    manual=manual,
                    flow_type=manual.expected_flow_type,
                    exchange_rate=resolved_rate,
                    cny_amount=expected_cny,
                    dedup_key=manual.expected_dedup_key,
                    source="manual",
                )
                proposed_fp = cash_flow_generated_fingerprint(proposed_completed)
                proposed_row_dict = {
                    "record_id": cleaned_rid,
                    "flow_date": manual.flow_date.isoformat(),
                    "exchange_rate": canonical_holding_number(resolved_rate),
                    "cny_amount": canonical_holding_number(expected_cny),
                    "generated_fingerprint": proposed_fp,
                }
                preflight_store: Optional[OperationStateStore] = self._operation_store
                if preflight_store is None:
                    ro_path = self._resolve_operation_state_db_path()
                    OperationStateStore.assert_no_unmigrated_legacy_db(ro_path)
                    if ro_path.exists():
                        preflight_store = OperationStateStore(db_path=ro_path, read_only=True)
                if preflight_store is not None:
                    try:
                        preflight_store.check_fx_confirmation_compatible(
                            record_id=cleaned_rid,
                            row=proposed_row_dict,
                            source_hash=proposed_fp,
                            exchange_rate=canonical_holding_number(resolved_rate),
                            exchange_rate_date=parsed_rate_date.isoformat(),
                            exchange_rate_source=normalized_source,
                            exchange_rate_evidence_type=resolved_ev_type,
                            cny_amount=canonical_holding_number(expected_cny),
                        )
                    except FXConfirmationConflictError as exc:
                        raise CashFlowApiError(
                            str(exc),
                            code="FX_CONFIRMATION_CONFLICT",
                            status_code=409,
                            details={"record_id": cleaned_rid},
                        ) from exc
                # Reconcile pending row first with the confirmed manual rate.
                rec_res = self.storage.reconcile_cash_flows(
                    record_id=cleaned_rid,
                    dry_run=False,
                    manual_exchange_rate=resolved_rate,
                    rate_date=parsed_rate_date,
                    rate_source=normalized_source,
                )
                if not rec_res.get("success", True) or rec_res.get("error_count"):
                    raise CashFlowApiError(
                        f"failed to reconcile pending cash_flow {cleaned_rid} before FX confirmation",
                        code="CASH_FLOW_RECONCILE_FAILED",
                        status_code=409,
                        details={"reconcile": rec_res},
                    )
                _, manual, completed = _validate_live_row()
            if completed is None:
                raise CashFlowApiError(
                    f"cash_flow row {cleaned_rid} did not reach completed state",
                    code="CASH_FLOW_ROW_DRIFTED",
                    status_code=409,
                )
            if completed.exchange_rate != resolved_rate or completed.cny_amount != expected_cny:
                raise CashFlowApiError(
                    f"cash_flow row {cleaned_rid} has live exchange_rate={completed.exchange_rate} "
                    f"which disagrees with requested {resolved_rate}",
                    code="CASH_FLOW_ROW_DRIFTED",
                    status_code=409,
                    details={
                        "record_id": cleaned_rid,
                        "live_exchange_rate": canonical_holding_number(completed.exchange_rate),
                        "requested_exchange_rate": canonical_holding_number(resolved_rate),
                    },
                )
            live_fp = cash_flow_generated_fingerprint(completed)
            live_row_dict = {
                "record_id": cleaned_rid,
                "flow_date": completed.flow_date.isoformat(),
                "exchange_rate": canonical_holding_number(completed.exchange_rate),
                "cny_amount": canonical_holding_number(completed.cny_amount),
                "generated_fingerprint": live_fp,
            }
            op_store = self._get_operation_store()
            try:
                fx_res = op_store.record_fx_confirmation_if_absent_or_matching(
                    confirmation_id=uuid.uuid4().hex,
                    record_id=cleaned_rid,
                    row=live_row_dict,
                    source_hash=live_fp,
                    exchange_rate=canonical_holding_number(completed.exchange_rate),
                    exchange_rate_date=parsed_rate_date.isoformat(),
                    exchange_rate_source=normalized_source,
                    exchange_rate_evidence_type=resolved_ev_type,
                    cny_amount=canonical_holding_number(completed.cny_amount),
                    confirmation={
                        **CashFlowEffectService._operator_context(),
                        "actor": actor,
                    },
                )
            except FXConfirmationConflictError as exc:
                raise CashFlowApiError(
                    str(exc),
                    code="FX_CONFIRMATION_CONFLICT",
                    status_code=409,
                    details={"record_id": cleaned_rid},
                ) from exc

        return {
            "success": True,
            "dry_run": False,
            "applied": True,
            "record_id": cleaned_rid,
            "fx_confirmation": fx_res,
            "exchange_rate": canonical_holding_number(completed.exchange_rate),
            "cny_amount": canonical_holding_number(completed.cny_amount),
            "exchange_rate_date": parsed_rate_date.isoformat(),
            "exchange_rate_source": normalized_source,
            "exchange_rate_evidence_type": resolved_ev_type,
        }

    # ========== Minimal Technical Write: Discover ==========

    def discover_cash_flow(self, record_id: str) -> Dict[str, Any]:
        """Minimal technical write: scan cash_flow_effects.sqlite3 only; zero main-DB writes."""
        self._require_sqlite_storage()
        cleaned_rid = str(record_id or "").strip()
        if not cleaned_rid:
            raise CashFlowApiError(
                "record_id is required",
                code="INVALID_CASH_FLOW_PAYLOAD",
                status_code=422,
            )
        rows = self.storage.get_raw_cash_flows(record_id=cleaned_rid)
        if not rows:
            raise CashFlowApiError(
                f"cash_flow record not found: {cleaned_rid}",
                code="CASH_FLOW_NOT_FOUND",
                status_code=404,
            )
        effect_svc = self._get_effect_service()
        scan_result = effect_svc.scan()
        effect = effect_svc.store.get_latest_for_record(cleaned_rid, effect_kind="cash_flow")
        return {
            "success": True,
            "record_id": cleaned_rid,
            "discovery_status": "discovered" if effect is not None else "not_found_after_scan",
            "effect": effect,
            "scan": {
                "scan_run_id": (scan_result.get("scan_run") or {}).get("scan_run_id"),
                "added": scan_result.get("added", 0),
                "changed": scan_result.get("changed", 0),
                "deleted": scan_result.get("deleted", 0),
                "blocked": scan_result.get("blocked", 0),
            },
        }

    # ========== Read & Unified Preview / Confirm / Recover Delegation ==========

    def list_cash_flows(self, *, account: Optional[str] = None) -> Dict[str, Any]:
        raw_records = self.storage.get_raw_cash_flows(account=account)
        effect_by_record: dict[str, dict[str, Any]] = {}
        try:
            store = self._effect_store
            if store is None:
                db_path = CashFlowEffectStore.resolve_db_path()
                if db_path.exists():
                    store = CashFlowEffectStore(db_path=db_path, read_only=True)
            if store is not None:
                for eff in store.list_effects(account=account, latest_only=True):
                    if eff.get("effect_kind") == "cash_flow":
                        effect_by_record[str(eff["record_id"])] = eff
        except Exception:
            pass

        items: list[dict[str, Any]] = []
        for raw in raw_records:
            fields = raw.canonical_fields()
            eff = effect_by_record.get(raw.record_id)
            items.append({
                "record_id": raw.record_id,
                **fields,
                "latest_effect": (
                    {
                        "effect_id": eff["effect_id"],
                        "version": eff["version"],
                        "state": eff["state"],
                        "mode": eff["mode"],
                        "last_error": eff.get("last_error"),
                    }
                    if eff is not None
                    else None
                ),
            })
        items.sort(key=lambda item: (str(item.get("flow_date") or ""), str(item.get("record_id") or "")), reverse=True)
        return {
            "success": True,
            "account": account,
            "cash_flows": items,
            "count": len(items),
        }

    def list_effects(
        self,
        *,
        account: Optional[str] = None,
        latest_only: bool = True,
        states: Optional[set[str]] = None,
    ) -> Dict[str, Any]:
        effect_svc = self._get_readonly_effect_service()
        effects = effect_svc.list_effects(
            account=account,
            latest_only=latest_only,
            states=states,
        )
        return {
            "success": True,
            "account": account,
            "effects": effects,
            "count": len(effects),
        }

    def preview_effect(
        self,
        effect_id: str,
        *,
        expected_account: Optional[str] = None,
        external_action: Optional[str] = None,
        historical_apply: bool = False,
        futu_posting: Optional[Dict[str, str]] = None,
        entry_surface: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._assert_effect_account(effect_id, expected_account)
        effect_svc = self._get_effect_service()
        return effect_svc.preview(
            effect_id,
            external_action=external_action,
            historical_apply=historical_apply,
            futu_posting=futu_posting,
            require_explicit_manual_action=True,
            entry_surface=entry_surface,
        )

    def confirm_effect(
        self,
        effect_id: str,
        *,
        preview_hash: str,
        confirm: bool = False,
        expected_account: Optional[str] = None,
        external_action: Optional[str] = None,
        historical_apply: bool = False,
        run_id: Optional[str] = None,
        futu_posting: Optional[Dict[str, str]] = None,
        entry_surface: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._assert_effect_account(effect_id, expected_account)
        if not confirm:
            raise CashFlowApiError(
                "confirming a cash-flow effect requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )
        if not preview_hash or not str(preview_hash).strip():
            raise CashFlowApiError(
                "confirming a cash-flow effect requires preview_hash",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )
        effect_svc = self._get_effect_service()
        return effect_svc.confirm(
            effect_id,
            preview_hash=str(preview_hash).strip(),
            confirm=True,
            external_action=external_action,
            historical_apply=historical_apply,
            run_id=run_id,
            futu_posting=futu_posting,
            require_explicit_manual_action=True,
            entry_surface=entry_surface,
        )

    def recover_effect(
        self,
        effect_id: str,
        *,
        dry_run: bool = True,
        confirm: bool = False,
    ) -> Dict[str, Any]:
        if not dry_run and not confirm:
            raise CashFlowApiError(
                "recovering an applying effect with dry_run=False requires explicit confirm=True",
                code="CONFIRMATION_REQUIRED",
                status_code=400,
            )
        effect_svc = (
            self._get_readonly_effect_service()
            if dry_run
            else self._get_effect_service()
        )
        return effect_svc.recover(
            effect_id,
            dry_run=dry_run,
            confirm=confirm,
        )


__all__ = [
    "BrokerPolicyError",
    "CashFlowApiError",
    "CashFlowApiService",
    "CashFlowEffectConflictError",
    "NumericDomainError",
]
