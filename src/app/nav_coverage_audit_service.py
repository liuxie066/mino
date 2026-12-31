"""Application service for per-account NAV coverage auditing with freshness-checked read-only reads."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from src import config
from src.app.business_calendar_service import (
    BusinessCalendarService,
    fork_operation_calendar,
    resolve_coverage_calendar,
)
from src.app.operation_state._nav_coverage_mixin import read_nav_coverage_state_readonly
from src.domain.nav.coverage import (
    evaluate_account_nav_coverage,
    parse_optional_coverage_start_date,
    summarize_nav_coverage_for_overview as summarize_nav_coverage_for_overview,
)
from src.domain.nav.exchange_calendar import markets_for_holdings
from src.time_utils import bj_today

_UNSET: Any = object()


def _resolve_operation_state_path(
    operation_state_store: Any = None,
    operation_state_db_path: Optional[Path] = None,
) -> Path:
    if operation_state_db_path is not None:
        return Path(operation_state_db_path)
    if operation_state_store is not None and getattr(operation_state_store, "db_path", None) is not None:
        return Path(operation_state_store.db_path)
    from src.app.operation_state import OperationStateStore

    return OperationStateStore.resolve_db_path()


def _nav_rows_fingerprint(nav_rows: list[dict[str, Any]]) -> str:
    canonical = [
        (
            str(r.get("date") or ""),
            str(r.get("record_id") or ""),
            str(r.get("nav") or ""),
            str(((r.get("details") or {}).get("finality") or {}).get("status") or ""),
            str((r.get("details") or {}).get("snapshot_status") or ""),
        )
        for r in nav_rows
    ]
    raw = json.dumps(sorted(canonical), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _default_calendar_for_storage(storage: Any) -> BusinessCalendarService:
    return BusinessCalendarService.from_coverage_config(storage=storage)


class NavCoverageAuditService:
    """Single source of truth for per-account daily NAV coverage (zero Feishu dependency)."""

    def __init__(
        self,
        *,
        storage: Any,
        operation_state_store: Any = None,
        operation_state_db_path: Optional[Path] = None,
        calendar: Optional[BusinessCalendarService] = None,
        now_utc_factory: Optional[Callable[[], datetime]] = None,
        run_date_factory: Optional[Callable[[], date]] = None,
    ) -> None:
        self.storage = storage
        self.operation_state_store = operation_state_store
        self.operation_state_db_path = _resolve_operation_state_path(
            operation_state_store, operation_state_db_path
        )
        self.calendar = calendar
        self.now_utc_factory = now_utc_factory or (lambda: datetime.now(timezone.utc))
        self.run_date_factory = run_date_factory or bj_today

    def _calendar(self) -> BusinessCalendarService:
        base = (
            resolve_coverage_calendar(self.calendar, storage=self.storage)
            if self.calendar is not None
            else _default_calendar_for_storage(self.storage)
        )
        return fork_operation_calendar(base)

    def _load_account_context_readonly(self, account: str) -> dict[str, Any]:
        nav_models = self.storage.get_nav_history(account, days=99999) or []
        nav_rows = [
            {
                "date": n.date.isoformat() if isinstance(n.date, date) else str(n.date)[:10],
                "record_id": getattr(n, "record_id", None),
                "nav": getattr(n, "nav", None),
                "details": dict(getattr(n, "details", None) or {}),
            }
            for n in nav_models
        ]
        account_status = "active"
        nav_enabled = True
        accounts_repo = getattr(self.storage, "accounts", None)
        if accounts_repo is not None and callable(getattr(accounts_repo, "get_account", None)):
            meta = accounts_repo.get_account(account)
            if isinstance(meta, Mapping):
                account_status = str(meta.get("status") or "active")
                nav_enabled = bool(meta.get("nav_enabled", True))

        holdings = self.storage.get_holdings(account=account, include_empty=False) or []
        has_positive_holdings = any(Decimal(str(getattr(h, "quantity", 0) or 0)) > 0 for h in holdings)
        has_funding = has_positive_holdings
        if not has_funding:
            get_cf = getattr(self.storage, "get_cash_flows", None)
            if callable(get_cf):
                try:
                    flows = get_cf(account=account) or []
                    has_funding = len(flows) > 0
                except Exception:
                    has_funding = False

        held_markets = markets_for_holdings(holdings)

        # Read write_seq when SQLite storage provides it; fallback to content fingerprint.
        nav_sig = _nav_rows_fingerprint(nav_rows)
        conn_mgr = getattr(self.storage, "connection_manager", None) or getattr(self.storage, "_conn_manager", None)
        if conn_mgr is not None and callable(getattr(conn_mgr, "read_connection", None)):
            try:
                with conn_mgr.read_connection() as conn:
                    row = conn.execute("SELECT value FROM db_meta WHERE key = 'write_seq'").fetchone()
                    if row is not None:
                        nav_sig = f"seq:{row[0]}:{nav_sig}"
            except Exception:
                pass

        return {
            "nav_rows": nav_rows,
            "nav_sig": nav_sig,
            "account_status": account_status,
            "nav_enabled": nav_enabled,
            "has_positive_holdings_or_funding": has_funding,
            "held_markets": held_markets,
        }

    def _resolve_auto_recovery_enabled_readonly(
        self,
        account: str,
        policy_row: Optional[Mapping[str, Any]],
    ) -> bool:
        if policy_row is not None and policy_row.get("explicit_override"):
            return bool(policy_row.get("auto_recovery_enabled", False))
        raw = config.get("nav.auto_recovery.accounts") or {}
        if isinstance(raw, Mapping):
            entry = raw.get(account)
            if isinstance(entry, Mapping):
                return entry.get("enabled") is True
            if isinstance(entry, bool):
                return entry is True
        return False

    @staticmethod
    def _resolve_coverage_start_date_readonly(
        policy_row: Optional[Mapping[str, Any]],
    ) -> Optional[date]:
        if policy_row is None:
            return None
        raw = policy_row.get("coverage_start_date")
        if raw is None:
            return None
        return parse_optional_coverage_start_date(raw)

    def audit_account_readonly(
        self,
        account: str,
        *,
        run_date: Optional[date] = None,
        now_utc: Optional[datetime] = None,
        calendar: Optional[BusinessCalendarService] = None,
        coverage_start_date_override: Any = _UNSET,
    ) -> dict[str, Any]:
        """Pure read-only daily NAV coverage evaluation. Never writes any DB or drains intents."""
        effective_run_date = run_date or self.run_date_factory()
        effective_now = now_utc or self.now_utc_factory()
        # Finding 18: Reuse caller-provided operation calendar without wiping its cache,
        # while routing default raw OpenD calendars through static-first coverage bounds.
        op_calendar = (
            resolve_coverage_calendar(calendar, storage=self.storage)
            if calendar is not None
            else self._calendar()
        )

        acct_ctx = self._load_account_context_readonly(account)
        op_state = read_nav_coverage_state_readonly(self.operation_state_db_path, account)
        auto_enabled = self._resolve_auto_recovery_enabled_readonly(
            account, op_state["recovery_policy"]
        )
        cov_start = (
            self._resolve_coverage_start_date_readonly(op_state["recovery_policy"])
            if coverage_start_date_override is _UNSET
            else parse_optional_coverage_start_date(coverage_start_date_override)
        )
        return evaluate_account_nav_coverage(
            account=account,
            nav_rows=acct_ctx["nav_rows"],
            run_date=effective_run_date,
            now_utc=effective_now,
            calendar=op_calendar,
            held_markets=acct_ctx["held_markets"],
            account_status=acct_ctx["account_status"],
            nav_enabled=acct_ctx["nav_enabled"],
            has_positive_holdings_or_funding=acct_ctx["has_positive_holdings_or_funding"],
            ledger_entries=op_state["ledger_entries"],
            open_intents=op_state["open_intents"],
            auto_recovery_enabled=auto_enabled,
            schedule_state=op_state["schedule_state"],
            coverage_start_date=cov_start,
        )

    def get_fresh_account_coverage_readonly(
        self,
        account: str,
        *,
        run_date: Optional[date] = None,
        now_utc: Optional[datetime] = None,
        calendar: Optional[BusinessCalendarService] = None,
    ) -> dict[str, Any]:
        """Return fresh coverage without writes: reuses same-day snapshot only when fingerprints match,
        and ALWAYS overlays live auto_recovery policy, schedule state, and initialization status."""
        effective_run_date = run_date or self.run_date_factory()
        effective_now = now_utc or self.now_utc_factory()
        acct_ctx = self._load_account_context_readonly(account)
        op_state = read_nav_coverage_state_readonly(self.operation_state_db_path, account)
        auto_enabled = self._resolve_auto_recovery_enabled_readonly(
            account, op_state["recovery_policy"]
        )
        cov_start = self._resolve_coverage_start_date_readonly(op_state["recovery_policy"])
        cov_start_str = cov_start.isoformat() if cov_start is not None else None
        cached = op_state.get("cached_snapshot")

        expected_init_state = (
            "initialized"
            if acct_ctx["nav_rows"]
            else (
                "initialization_required"
                if (
                    acct_ctx["has_positive_holdings_or_funding"]
                    and acct_ctx["account_status"] == "active"
                    and acct_ctx["nav_enabled"]
                )
                else "uninitialized_empty"
            )
        )

        # Reuse cached payload ONLY if same Beijing date, same nav fingerprint, same ledger ID,
        # same open intent count, same coverage_start_date, same init state, AND no open-market not_due transition risk.
        cached_payload = (cached.get("payload") or {}) if isinstance(cached, Mapping) else {}
        if (
            cached is not None
            and cached.get("as_of_date") == effective_run_date.isoformat()
            and cached.get("nav_write_seq") == acct_ctx["nav_sig"]
            and int(cached.get("ledger_latest_id") or 0) == int(op_state["ledger_latest_id"])
            and int(cached.get("open_intent_count") or 0) == len(op_state["open_intents"])
            and cached_payload.get("initialization_state") == expected_init_state
            and cached_payload.get("coverage_start_date") == cov_start_str
            and "coverage_start_date" in cached_payload
            and cached_payload.get("counts", {}).get("not_due", 0) <= 1
        ):
            payload = dict(cached_payload)
            # Always overlay live policy & schedule state (changes don't bump nav_history write_seq)
            payload["auto_recovery_enabled"] = bool(auto_enabled)
            payload["schedule_state"] = op_state["schedule_state"]
            return payload

        op_calendar = (
            resolve_coverage_calendar(calendar, storage=self.storage)
            if calendar is not None
            else self._calendar()
        )
        return evaluate_account_nav_coverage(
            account=account,
            nav_rows=acct_ctx["nav_rows"],
            run_date=effective_run_date,
            now_utc=effective_now,
            calendar=op_calendar,
            held_markets=acct_ctx["held_markets"],
            account_status=acct_ctx["account_status"],
            nav_enabled=acct_ctx["nav_enabled"],
            has_positive_holdings_or_funding=acct_ctx["has_positive_holdings_or_funding"],
            ledger_entries=op_state["ledger_entries"],
            open_intents=op_state["open_intents"],
            auto_recovery_enabled=auto_enabled,
            schedule_state=op_state["schedule_state"],
            coverage_start_date=cov_start,
        )

    def refresh_account_coverage(
        self,
        account: str,
        *,
        run_date: Optional[date] = None,
        now_utc: Optional[datetime] = None,
        calendar: Optional[BusinessCalendarService] = None,
    ) -> dict[str, Any]:
        """Compute fresh coverage and persist read-model snapshot into operation_state."""
        effective_run_date = run_date or self.run_date_factory()
        effective_now = now_utc or self.now_utc_factory()
        acct_ctx = self._load_account_context_readonly(account)
        payload = self.audit_account_readonly(
            account,
            run_date=effective_run_date,
            now_utc=effective_now,
            calendar=calendar,
        )
        op_state = read_nav_coverage_state_readonly(self.operation_state_db_path, account)
        store = self.operation_state_store
        if store is None:
            from src.app.operation_state import OperationStateStore

            store = OperationStateStore(self.operation_state_db_path)
        store.save_nav_coverage_snapshot(
            account=account,
            as_of_date=effective_run_date.isoformat(),
            nav_write_seq=acct_ctx["nav_sig"],
            ledger_latest_id=op_state["ledger_latest_id"],
            open_intent_count=len(op_state["open_intents"]),
            latest_final_date=payload.get("latest_final_date"),
            overall_status=str(payload.get("overall_status") or "healthy"),
            payload=payload,
        )
        return payload
