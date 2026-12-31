"""Multi-account daily NAV job orchestration."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

from src.app.account_service import AccountService, normalize_accounts
from src.app.business_calendar_service import (
    BusinessCalendarService,
    fork_operation_calendar,
    resolve_coverage_calendar,
)
from src.app.nav_account_scope import nav_accounts, resolve_nav_accounts
from src.app.nav_finality import NavWriteContext, evaluate_nav_finality
from src.app.run_quote_pool import RunQuotePool


def _coerce_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


class DailyNavJobService:
    """Run daily NAV recording for one or many accounts through one path."""

    def __init__(
        self,
        *,
        storage: Any,
        portfolio: Any,
        default_account: Optional[str] = None,
        read_service_factory: Optional[Callable[..., Any]] = None,
        calendar: Optional[BusinessCalendarService] = None,
        account_runner_factory: Optional[Callable[[str], Any]] = None,
        holdings_preflight: Any = None,
        valuation_evidence_store: Any = None,
        option_close_now_utc: Any = None,
        option_close_fetcher: Any = None,
        operation_state_store: Any = None,
        gap_recovery_service: Any = None,
        futu_sync_runner: Optional[Callable[[str, bool], Dict[str, Any]]] = None,
        now_utc_factory: Optional[Callable[[], datetime]] = None,
    ):
        self.storage = storage
        self.portfolio = portfolio
        self.option_close_now_utc = option_close_now_utc
        self.option_close_fetcher = option_close_fetcher
        self.operation_state_store = operation_state_store
        self.gap_recovery_service = gap_recovery_service
        self.futu_sync_runner = futu_sync_runner
        self.now_utc_factory = now_utc_factory
        self.default_account = default_account
        self.read_service_factory = read_service_factory
        if calendar is not None:
            self.calendar = calendar
        else:
            from src import config as _cfg

            raw_cal = str(_cfg.get("nav.calendar_source") or "").strip().lower()
            futu_profiles = dict(_cfg.get("futu.profiles") or {})
            if (
                raw_cal in {"static", "exchange_static", "static_exchange_calendar"}
                or (
                    not raw_cal
                    and getattr(storage, "backend_name", None) == "sqlite"
                    and not futu_profiles
                )
            ):
                self.calendar = BusinessCalendarService.from_static_exchange_calendar()
            else:
                self.calendar = BusinessCalendarService.from_config()
        self.account_runner_factory = account_runner_factory
        self._holdings_preflight_instance = holdings_preflight
        self._valuation_evidence_store_instance = valuation_evidence_store

    def _valuation_evidence_store(self) -> Any:
        if self._valuation_evidence_store_instance is None:
            from src.app.nav_valuation_evidence_service import (
                NavValuationEvidenceStore,
            )

            self._valuation_evidence_store_instance = NavValuationEvidenceStore()
        return self._valuation_evidence_store_instance

    def _holdings_preflight(self) -> Any:
        if self._holdings_preflight_instance is None:
            from src.app import HoldingsNavPreflightService

            self._holdings_preflight_instance = HoldingsNavPreflightService(
                storage=self.storage
            )
        return self._holdings_preflight_instance

    def _read_service(self, account: str) -> Any:
        if self.read_service_factory is not None:
            return self.read_service_factory(
                account=account,
                storage=self.storage,
                portfolio=self.portfolio,
                reporting_service=self.portfolio.reporting_service,
            )

        from src.app import PortfolioReadService

        return PortfolioReadService(
            account=account,
            storage=self.storage,
            portfolio=self.portfolio,
            reporting_service=self.portfolio.reporting_service,
        )

    def _account_runner(
        self,
        account: str,
        *,
        calendar: Optional[BusinessCalendarService] = None,
    ) -> Any:
        if self.account_runner_factory is not None:
            return self.account_runner_factory(account)

        from src.app import DailyAccountNavService

        return DailyAccountNavService(
            account=account,
            storage=self.storage,
            portfolio=self.portfolio,
            read_service=self._read_service(account),
            holdings_preflight=self._holdings_preflight(),
            valuation_evidence_store=self._valuation_evidence_store_instance,
            calendar=calendar if calendar is not None else self.calendar,
            option_close_now_utc=self.option_close_now_utc,
            option_close_fetcher=self.option_close_fetcher,
            now_utc_factory=self.now_utc_factory,
        )

    def _resolve_accounts(
        self,
        accounts: Any = None,
        account: Optional[str] = None,
        *,
        include_disabled_accounts: bool = False,
    ) -> Dict[str, Any]:
        allowed = resolve_nav_accounts(accounts, account=account)
        raw_accounts = accounts if accounts is not None else account
        target_accounts = normalize_accounts(raw_accounts)
        if target_accounts is not None:
            return {"success": True, "accounts": target_accounts, "source": "input"}

        discovery = AccountService(
            storage=self.storage,
            default_account=self.default_account,
        ).list_nav_accounts(
            include_default=False,
            strict_raw=True,
            include_disabled=include_disabled_accounts,
        )
        if not discovery.get("success"):
            return discovery
        return {
            "success": True,
            "accounts": [a for a in (discovery.get("accounts") or []) if a in allowed],
            "source": "holdings",
            "discovery": discovery,
            **(
                {"excluded_accounts": discovery["excluded_accounts"]}
                if discovery.get("excluded_accounts")
                else {}
            ),
        }

    def _disabled_account_item(
        self,
        account: str,
        nav_date: date,
        *,
        explicit_named: bool = False,
        overwrite_existing: bool = False,
        allow_named_nav_disabled: bool = False,
        include_disabled_accounts: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if getattr(self.storage, "backend_name", None) != "sqlite":
            return None
        accounts_repo = getattr(self.storage, "accounts", None)
        if accounts_repo is None or not callable(getattr(accounts_repo, "get_account", None)):
            return None
        meta = accounts_repo.get_account(account)
        if meta is None:
            return None
        status = str(meta.get("status") or "active")
        nav_enabled = bool(meta.get("nav_enabled", True))
        if status == "archived":
            # Archived accounts allow historical revision of an existing row,
            # but strictly forbid new formal NAV settlement (even under --include-disabled-accounts).
            if overwrite_existing and explicit_named:
                get_nav_on_date = getattr(self.storage, "get_nav_on_date", None)
                if callable(get_nav_on_date) and get_nav_on_date(account, nav_date) is not None:
                    return None
            if include_disabled_accounts or (explicit_named and allow_named_nav_disabled):
                return {
                    "status": "account_archived_nav_forbidden",
                    "success": False,
                    "error_code": "ACCOUNT_ARCHIVED_NAV_FORBIDDEN",
                    "account": account,
                    "date": nav_date.isoformat(),
                    "account_status": status,
                    "nav_enabled": nav_enabled,
                    "error": (
                        f"archived account {account!r} forbids new formal NAV settlement; "
                        "only historical query and existing-record revision are allowed"
                    ),
                }
            return {
                "status": "skipped_account_disabled",
                "success": True,
                "account": account,
                "date": nav_date.isoformat(),
                "account_status": status,
                "nav_enabled": nav_enabled,
                "reason": "archived",
            }
        if not nav_enabled:
            if include_disabled_accounts or (explicit_named and allow_named_nav_disabled):
                return None
            return {
                "status": "skipped_account_disabled",
                "success": True,
                "account": account,
                "date": nav_date.isoformat(),
                "account_status": status,
                "nav_enabled": nav_enabled,
                "reason": "nav_disabled",
            }
        return None

    def _audit_duplicates(self, account: str) -> Optional[Dict[str, Any]]:
        audit = getattr(self.storage, "audit_nav_history_duplicates", None)
        if not callable(audit):
            return None
        result = audit(account=account)
        if result.get("duplicate_group_count", 0):
            return result
        return None

    def _existing_nav_item(self, account: str, nav_date: date) -> Optional[Dict[str, Any]]:
        get_nav_on_date = getattr(self.storage, "get_nav_on_date", None)
        if not callable(get_nav_on_date):
            return None
        existing = get_nav_on_date(account, nav_date)
        if not existing:
            return None
        record_id = getattr(existing, "record_id", None)
        details = dict(getattr(existing, "details", None) or {})
        task = None
        compensation = getattr(self.portfolio, "compensation", None)
        finder = getattr(compensation, "find_unresolved_by_related_record", None)
        if callable(finder) and record_id:
            task = finder(record_id)
        failed_snapshot = details.get("snapshot_persisted") is False or details.get("snapshot_status") == "failed"
        if failed_snapshot or task:
            task_id = details.get("snapshot_task_id") or (task or {}).get("task_id")
            retry_command = details.get("snapshot_retry_command")
            snapshot_error = details.get("snapshot_error") or (task or {}).get("error") or "holdings_snapshot recovery required"
            if not retry_command and task_id:
                retry_command = f"pm compensation retry --task-id {task_id} --confirm"
            return {
                "status": "recovery_required",
                "success": False,
                "account": account,
                "date": nav_date.isoformat(),
                "record_id": record_id,
                "nav": getattr(existing, "nav", None),
                "total_value": getattr(existing, "total_value", None),
                "snapshot_persisted": False,
                "snapshot_error": snapshot_error,
                "error": snapshot_error,
                "task_id": task_id,
                "retry_command": retry_command,
            }
        finality = evaluate_nav_finality(details, target_date=nav_date)
        if finality.eligible:
            return {
                "status": "skipped_existing_nav",
                "success": True,
                "account": account,
                "date": nav_date.isoformat(),
                "record_id": record_id,
                "nav": getattr(existing, "nav", None),
                "total_value": getattr(existing, "total_value", None),
                "finality": finality.finality,
            }
        return {
            "status": "existing_nav_not_final",
            "success": False,
            "account": account,
            "date": nav_date.isoformat(),
            "record_id": record_id,
            "nav": getattr(existing, "nav", None),
            "total_value": getattr(existing, "total_value", None),
            "finality": finality.finality,
            "finality_reason": finality.reason,
            "error": (
                "existing nav_history row is not finalized for the target date; "
                "classify or repair it before rerunning daily NAV"
            ),
        }

    @staticmethod
    def _summarize(items: list[Dict[str, Any]]) -> Dict[str, int]:
        summary: Dict[str, int] = {}
        for item in items:
            status = str(item.get("status") or ("ok" if item.get("success") else "failed"))
            summary[status] = summary.get(status, 0) + 1
        return summary

    def _run_account(
        self,
        *,
        target_account: str,
        resolved_nav_date: date,
        dry_run: bool,
        confirm: bool,
        overwrite_existing: bool,
        price_timeout: int,
        use_bulk_persist: bool,
        sync_futu_cash_mmf: bool,
        resolved_sync_futu_dry_run: bool,
        resolved_run_id: str,
        run_quote_pool: RunQuotePool,
        valuation_ref: Optional[str],
        job_calendar: Any = None,
        reason: Optional[str] = None,
        expected_plan_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        stage = "account_nav"
        try:
            item_run_id = f"{resolved_run_id}:{target_account}"
            write_context = NavWriteContext(
                status="final",
                writer="daily-nav-job",
                write_reason=(
                    "canonical_daily_nav_replay"
                    if valuation_ref
                    else "canonical_daily_nav_job"
                ),
                nav_date=resolved_nav_date,
                run_id=item_run_id,
            )
            extra_run_kwargs: dict[str, Any] = {}
            if reason is not None:
                extra_run_kwargs["reason"] = reason
            if expected_plan_sha256 is not None:
                extra_run_kwargs["expected_plan_sha256"] = expected_plan_sha256
            result = self._account_runner(
                target_account,
                calendar=job_calendar,
            ).run(
                nav_date=resolved_nav_date,
                price_timeout=price_timeout,
                dry_run=dry_run,
                confirm=confirm,
                overwrite_existing=overwrite_existing,
                use_bulk_persist=use_bulk_persist,
                sync_futu_cash_mmf=sync_futu_cash_mmf,
                sync_futu_dry_run=resolved_sync_futu_dry_run,
                run_id=item_run_id,
                nav_write_context=write_context,
                run_quote_pool=run_quote_pool,
                valuation_ref=valuation_ref,
                **extra_run_kwargs,
            )
            result.setdefault("account", target_account)
            result.setdefault("date", resolved_nav_date.isoformat())
            result.setdefault(
                "status",
                "dry_run"
                if dry_run and result.get("success")
                else ("written" if result.get("success") else "failed"),
            )
            return result
        except Exception as exc:
            error = str(exc) or exc.__class__.__name__
            return {
                "status": "failed",
                "success": False,
                "account": target_account,
                "date": resolved_nav_date.isoformat(),
                "stage": stage,
                "error": error,
                "failure": {
                    "stage": stage,
                    "exception_type": exc.__class__.__name__,
                    "message": error,
                },
            }

    def _precheck_account(
        self,
        *,
        target_account: str,
        resolved_nav_date: date,
        overwrite_existing: bool,
    ) -> Optional[Dict[str, Any]]:
        stage = "duplicate_audit"
        try:
            duplicate_audit = self._audit_duplicates(target_account)
            if duplicate_audit:
                return {
                    "status": "nav_history_duplicate",
                    "success": False,
                    "account": target_account,
                    "date": resolved_nav_date.isoformat(),
                    "error": "nav_history has duplicate account/date records; repair before NAV write",
                    "duplicate_audit": duplicate_audit,
                }
            stage = "existing_nav_check"
            if not overwrite_existing:
                return self._existing_nav_item(
                    target_account,
                    resolved_nav_date,
                )
            return None
        except Exception as exc:
            error = str(exc) or exc.__class__.__name__
            return {
                "status": "failed",
                "success": False,
                "account": target_account,
                "date": resolved_nav_date.isoformat(),
                "stage": stage,
                "error": error,
                "failure": {
                    "stage": stage,
                    "exception_type": exc.__class__.__name__,
                    "message": error,
                },
            }

    def run(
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
        now_utc_factory: Optional[Callable[[], datetime]] = None,
        futu_sync_runner: Optional[Callable[[str, bool], Dict[str, Any]]] = None,
        operation_state_store: Any = None,
        gap_recovery_service: Any = None,
        enforce_target_mode_gate: bool = True,
        reason: Optional[str] = None,
        expected_plan_sha256: Optional[str] = None,
        allow_named_nav_disabled: bool = False,
    ) -> Dict[str, Any]:
        from src.run_id import new_run_id

        resolve_nav_accounts(accounts, account=account)
        job_calendar = fork_operation_calendar(self.calendar)
        resolved_nav_date = (
            _coerce_date(nav_date)
            if nav_date is not None and str(nav_date) != "auto"
            else job_calendar.default_nav_date(run_date=run_date)
        )
        resolved_run_id = run_id or new_run_id("daily-nav-job", account or "multi")
        try:
            return self._run_with_resolved_date(
                resolved_nav_date=resolved_nav_date,
                resolved_run_id=resolved_run_id,
                job_calendar=job_calendar,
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
                valuation_ref=valuation_ref,
                scheduled_morning=scheduled_morning,
                futu_sync_accounts=futu_sync_accounts,
                pre_failed_futu_accounts=pre_failed_futu_accounts,
                now_utc=now_utc,
                now_utc_factory=now_utc_factory or self.now_utc_factory,
                futu_sync_runner=futu_sync_runner or self.futu_sync_runner,
                operation_state_store=operation_state_store or self.operation_state_store,
                gap_recovery_service=gap_recovery_service or self.gap_recovery_service,
                enforce_target_mode_gate=enforce_target_mode_gate,
                reason=reason,
                expected_plan_sha256=expected_plan_sha256,
                allow_named_nav_disabled=allow_named_nav_disabled,
            )
        except Exception as exc:
            if not hasattr(exc, "resolved_nav_date"):
                try:
                    setattr(exc, "resolved_nav_date", resolved_nav_date)
                except (AttributeError, TypeError):
                    pass
            raise

    def _capture_phase1_valuation(
        self,
        *,
        target_account: str,
        resolved_nav_date: date,
        resolved_run_id: str,
        job_calendar: Any,
        price_timeout: int,
        dry_run: bool,
        confirm: bool,
        run_quote_pool: RunQuotePool,
        now_utc: datetime,
    ) -> Dict[str, Any]:
        """Seal immutable valuation evidence inside the <09:00 window (Phase 1) before any cross-batch recovery."""
        item_run_id = f"{resolved_run_id}:{target_account}:phase1"
        preflight_res = self._holdings_preflight().prepare_account(
            account=target_account,
            dry_run=dry_run,
            confirm=confirm,
            trigger={
                "mode": "daily_nav_phase1_capture",
                "nav_date": resolved_nav_date.isoformat(),
                "run_id": item_run_id,
            },
        )
        if not preflight_res.get("success"):
            return {
                "success": False,
                "status": preflight_res.get("status") or "holdings_preflight_failed",
                "account": target_account,
                "date": resolved_nav_date.isoformat(),
                "error": preflight_res.get("error") or "holdings preflight failed",
                "holdings_preflight": preflight_res,
            }
        validated = preflight_res["validated_snapshot"]
        val_holdings = validated.to_valuation_holdings()

        # Finding 21: Enforce real FutuSyncEvidenceStore.require_nav_capture & bind its FX/receipt
        # on the actual valued holdings before sealing Phase 1 evidence!
        from src import config as _cfg
        from src.app.futu_sync_evidence import FutuSyncEvidenceStore

        futu_profiles = dict(_cfg.get("futu.profiles") or {})
        has_futu_holdings = target_account in futu_profiles or any(
            str(getattr(h, "broker", "") or "").strip() == "富途"
            for h in val_holdings
        )
        futu_cash_evidence: Optional[Dict[str, Any]] = None
        if has_futu_holdings:
            try:
                futu_cash_evidence = FutuSyncEvidenceStore().require_nav_capture(
                    target_account,
                    resolved_nav_date,
                    val_holdings,
                    calendar=job_calendar,
                    now_utc=now_utc,
                )
            except Exception as exc:
                return {
                    "success": False,
                    "status": "futu_capture_evidence_invalid",
                    "reason_code": "futu_capture_evidence_invalid",
                    "account": target_account,
                    "date": resolved_nav_date.isoformat(),
                    "error": str(exc) or exc.__class__.__name__,
                }

        read_svc = self._read_service(target_account)
        holdings_prov = validated.provenance()
        snapshot_kwargs: Dict[str, Any] = {
            "price_timeout_seconds": price_timeout,
            "calendar": job_calendar,
            "run_quote_pool": run_quote_pool,
            "holdings": val_holdings,
            "holdings_provenance": holdings_prov,
            "holdings_warnings": list(validated.warnings),
            "option_nav_date": resolved_nav_date,
        }
        bound_futu_fx_rates: Optional[Dict[str, Any]] = None
        if futu_cash_evidence is not None:
            fx_block = futu_cash_evidence.get("fx")
            rates_map = fx_block.get("rates") if isinstance(fx_block, Mapping) else None
            if not isinstance(rates_map, Mapping) or not rates_map:
                return {
                    "success": False,
                    "status": "futu_capture_fx_missing",
                    "reason_code": "futu_capture_fx_missing",
                    "account": target_account,
                    "date": resolved_nav_date.isoformat(),
                    "error": "Futu capture evidence is missing verified fx.rates; refusing Phase 1 capture",
                }
            bound_futu_fx_rates = dict(rates_map)
            snapshot_kwargs["valuation_fx"] = bound_futu_fx_rates
            snapshot_kwargs["holdings_provenance"] = {
                **holdings_prov,
                "futu_capture": futu_cash_evidence,
            }
        if self.option_close_now_utc is not None:
            snapshot_kwargs["option_close_now_utc"] = self.option_close_now_utc
        if self.option_close_fetcher is not None:
            snapshot_kwargs["option_close_fetcher"] = self.option_close_fetcher
        snapshot = read_svc.build_snapshot(**snapshot_kwargs)
        valuation = snapshot["valuation"]
        normalized = getattr(valuation, "_normalized_valuation", None)
        if normalized is None:
            return {
                "success": False,
                "status": "failed",
                "account": target_account,
                "date": resolved_nav_date.isoformat(),
                "error": "Phase 1 capture did not produce an official NormalizedValuationSnapshot",
            }
        missing_assets = sorted(
            {
                f"{row.asset_name}({row.asset_id})" if row.asset_name else str(row.asset_id)
                for row in (getattr(normalized, "rows", ()) or ())
                if not row.is_priced
            }
        )
        if missing_assets:
            return {
                "success": False,
                "status": "missing_snapshot_price",
                "reason_code": "missing_snapshot_price",
                "account": target_account,
                "date": resolved_nav_date.isoformat(),
                "missing_assets": missing_assets,
                "error": (
                    f"Phase 1 估值存在未定价持仓（{len(missing_assets)} 项），"
                    f"拒绝封存残缺估值证据: {', '.join(missing_assets[:5])}"
                ),
            }
        try:
            normalized.target_digest(as_of=resolved_nav_date.isoformat())
        except Exception as exc:
            return {
                "success": False,
                "status": "missing_snapshot_price",
                "reason_code": "missing_snapshot_price",
                "account": target_account,
                "date": resolved_nav_date.isoformat(),
                "missing_assets": [],
                "error": f"Phase 1 估值快照校验失败，拒绝封存残缺估值证据: {exc}",
            }
        dataset = self.portfolio.build_cash_flow_dataset(
            account=target_account,
            nav_date=resolved_nav_date,
            run_id=item_run_id,
            calendar=job_calendar,
        )
        if not dataset.complete:
            return {
                "success": False,
                "status": "cash_flow_dataset_blocked",
                "account": target_account,
                "date": resolved_nav_date.isoformat(),
                "error": "Phase 1 cash-flow dataset is blocked",
            }
        snapshot_time = now_utc.isoformat()
        store = self._valuation_evidence_store()
        from decimal import Decimal
        from src.domain.nav.holdings_evidence import _canonical_holdings_digest

        non_zero_captured = [
            h
            for h in validated.to_valuation_holdings()
            if Decimal(str(getattr(h, "_exact_quantity", h.quantity))) != 0
        ]
        target_period_ev: Dict[str, Any] = {
            "phase1_captured_at_utc": snapshot_time,
            "fx_confirmation_fingerprint": dataset.fx_confirmation_fingerprint,
            "business_holdings_digest": _canonical_holdings_digest(non_zero_captured),
        }
        if futu_cash_evidence is not None:
            target_period_ev["futu_capture_snapshot_id"] = futu_cash_evidence.get("snapshot_id")
            target_period_ev["futu_observed_at_utc"] = futu_cash_evidence.get("observed_at_utc")
            target_period_ev["futu_capture"] = futu_cash_evidence
            if bound_futu_fx_rates is not None:
                target_period_ev["futu_fx_rates"] = bound_futu_fx_rates
        prepared = store.prepare(
            account=target_account,
            nav_date=resolved_nav_date,
            source_run_id=item_run_id,
            snapshot_time=snapshot_time,
            holdings_digest=validated.normalized_holdings_digest,
            cash_flow_financial_fingerprint=dataset.financial_fingerprint,
            cash_flow_fx_confirmation_fingerprint=dataset.fx_confirmation_fingerprint,
            source_effect_store_revision=dataset.effect_store_revision,
            normalized_valuation=normalized,
            preparation="daily_pending_prior_gap",
            captured_at=snapshot_time,
            target_period_evidence=target_period_ev,
        )
        saved_ref = prepared["valuation_ref"]
        if not dry_run and confirm:
            store.save(prepared)
        return {
            "success": True,
            "status": "captured_pending_prior_gap",
            "account": target_account,
            "date": resolved_nav_date.isoformat(),
            "valuation_ref": saved_ref,
            "artifact_digest": prepared["artifact_digest"],
        }

    def _run_with_resolved_date(
        self,
        *,
        resolved_nav_date: date,
        resolved_run_id: str,
        job_calendar: Any,
        nav_date: Optional[Any],
        run_date: Optional[Any],
        accounts: Any,
        account: Optional[str],
        price_timeout: int,
        dry_run: bool,
        confirm: bool,
        overwrite_existing: bool,
        use_bulk_persist: bool,
        sync_futu_cash_mmf: bool,
        sync_futu_dry_run: Optional[bool],
        force_non_business_day: bool,
        include_disabled_accounts: bool,
        valuation_ref: Optional[str],
        scheduled_morning: bool = False,
        futu_sync_accounts: Any = None,
        pre_failed_futu_accounts: Any = None,
        now_utc: Optional[Any] = None,
        now_utc_factory: Optional[Callable[[], datetime]] = None,
        futu_sync_runner: Optional[Callable[[str, bool], Dict[str, Any]]] = None,
        operation_state_store: Any = None,
        gap_recovery_service: Any = None,
        enforce_target_mode_gate: bool = True,
        reason: Optional[str] = None,
        expected_plan_sha256: Optional[str] = None,
        allow_named_nav_disabled: bool = False,
    ) -> Dict[str, Any]:
        if overwrite_existing:
            explicit_raw = accounts if accounts is not None else account
            explicit_accounts = normalize_accounts(explicit_raw)
            if (
                not explicit_accounts
                or len(explicit_accounts) != 1
                or nav_date is None
                or str(nav_date).strip() in ("", "auto")
            ):
                return {
                    "success": False,
                    "status": "failed",
                    "error_code": "NAV_OVERWRITE_SCOPE_INVALID",
                    "stage": "overwrite_preflight",
                    "error": (
                        "NAV overwrite requires exactly one explicit account and one explicit nav_date; "
                        "batch or implicit-date overwrite is forbidden"
                    ),
                    "date": resolved_nav_date.isoformat(),
                    "run_id": resolved_run_id,
                    "dry_run": dry_run,
                    "confirm": confirm,
                    "items": [],
                }

        calendar_info = job_calendar.explain(resolved_nav_date)
        if not calendar_info.get("business_day") and force_non_business_day:
            try:
                latest_market_day = job_calendar.previous_business_day(before=resolved_nav_date)
                calendar_info = {
                    **calendar_info,
                    "forced_non_business_day": True,
                    "actual_market_date": latest_market_day.isoformat(),
                }
            except Exception:
                calendar_info = {
                    **calendar_info,
                    "forced_non_business_day": True,
                    "actual_market_date": None,
                }

        if valuation_ref is not None:
            replay_accounts = normalize_accounts(account)
            if (
                not str(valuation_ref).strip()
                or not replay_accounts
                or len(replay_accounts) != 1
                or accounts is not None
                or nav_date is None
                or str(nav_date) == "auto"
                or sync_futu_cash_mmf
                or sync_futu_dry_run is not None
            ):
                return {
                    "success": False,
                    "status": "failed",
                    "stage": "valuation_evidence_preflight",
                    "error": (
                        "valuation replay requires one explicit account and nav_date, "
                        "and does not accept accounts or Futu sync flags"
                    ),
                    "date": resolved_nav_date.isoformat(),
                    "run_id": resolved_run_id,
                    "dry_run": dry_run,
                    "confirm": confirm,
                }
            try:
                self._valuation_evidence_store().load(
                    valuation_ref,
                    expected_account=replay_accounts[0],
                    expected_nav_date=resolved_nav_date,
                )
            except Exception as exc:
                error = str(exc) or exc.__class__.__name__
                return {
                    "success": False,
                    "status": "failed",
                    "stage": "valuation_evidence_preflight",
                    "error": error,
                    "failure": {
                        "stage": "valuation_evidence_preflight",
                        "exception_type": exc.__class__.__name__,
                        "message": error,
                    },
                    "date": resolved_nav_date.isoformat(),
                    "run_id": resolved_run_id,
                    "dry_run": dry_run,
                    "confirm": confirm,
                }

        if (not dry_run) and (not confirm):
            return {
                "success": False,
                "status": "failed",
                "error": "daily-nav-job write requires confirm=True",
                "date": resolved_nav_date.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "confirm": confirm,
            }

        if (not calendar_info.get("business_day")) and not force_non_business_day:
            return {
                "success": True,
                "status": "skipped_non_business_day",
                "date": resolved_nav_date.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "calendar": calendar_info,
                "items": [],
                "summary": {"skipped_non_business_day": 1},
            }

        account_result = self._resolve_accounts(
            accounts=accounts,
            account=account,
            include_disabled_accounts=include_disabled_accounts,
        )
        if not account_result.get("success"):
            return {
                "success": False,
                "status": account_result.get("status") or "failed",
                "date": resolved_nav_date.isoformat(),
                "run_id": resolved_run_id,
                "error": account_result.get("error") or "failed to resolve accounts",
                "account_result": account_result,
            }

        excluded_accounts = list(account_result.get("excluded_accounts") or ())
        target_accounts = account_result.get("accounts") or []
        if not target_accounts:
            payload = {
                "success": True,
                "status": "skipped_no_accounts",
                "date": resolved_nav_date.isoformat(),
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "confirm": confirm,
                "calendar": calendar_info,
                "account_source": account_result.get("source"),
                "configured_accounts": nav_accounts(),
                "complete_account_scope": set(target_accounts) == set(nav_accounts()),
                "accounts": [],
                "items": [],
                "summary": {"skipped_no_accounts": 1},
            }
            if excluded_accounts:
                payload["excluded_accounts"] = excluded_accounts
            return payload

        items_by_account: Dict[str, Dict[str, Any]] = {}
        ready_accounts: list[str] = []
        explicit_named = account_result.get("source") == "input"
        for target_account in target_accounts:
            disabled_item = self._disabled_account_item(
                target_account,
                resolved_nav_date,
                explicit_named=explicit_named,
                overwrite_existing=overwrite_existing,
                allow_named_nav_disabled=allow_named_nav_disabled,
                include_disabled_accounts=include_disabled_accounts,
            )
            if disabled_item is not None:
                items_by_account[target_account] = disabled_item
                continue
            precheck = self._precheck_account(
                target_account=target_account,
                resolved_nav_date=resolved_nav_date,
                overwrite_existing=overwrite_existing,
            )
            if precheck is None:
                ready_accounts.append(target_account)
            else:
                items_by_account[target_account] = precheck

        run_quote_pool = RunQuotePool()
        resolved_sync_futu_dry_run = (
            True
            if dry_run
            else (False if sync_futu_dry_run is None else sync_futu_dry_run)
        )
        global_preflight = None
        futu_sync_results: Dict[str, Dict[str, Any]] = {}
        sync_only_failures: Dict[str, Dict[str, Any]] = {}
        if isinstance(pre_failed_futu_accounts, Mapping):
            pre_failed_reasons = {
                str(k).strip(): str(v or "Futu holdings sync failed in scheduled morning pre-step")
                for k, v in pre_failed_futu_accounts.items()
                if str(k).strip()
            }
            failed_sync_accounts: set[str] = set(pre_failed_reasons.keys())
        else:
            pre_failed_reasons = {}
            failed_sync_accounts = set(normalize_accounts(pre_failed_futu_accounts) or ())
        for pre_failed in sorted(failed_sync_accounts):
            err_text = pre_failed_reasons.get(
                pre_failed, "Futu holdings sync failed in scheduled morning pre-step"
            )
            futu_sync_results[pre_failed] = {
                "success": False,
                "status": "futu_sync_failed",
                "account": pre_failed,
                "error": err_text,
            }
            if operation_state_store is not None and not dry_run:
                operation_state_store.record_nav_run_ledger_entry(
                    run_id=f"{resolved_run_id}:{pre_failed}:futu-sync",
                    account=pre_failed,
                    nav_date=resolved_nav_date.isoformat(),
                    trigger_source="scheduled_morning" if scheduled_morning else "daily_nav_job",
                    status="futu_sync_failed",
                    error_code="futu_sync_failed",
                    error_message=err_text,
                )

        if scheduled_morning:
            sync_scope = normalize_accounts(futu_sync_accounts) or []
            # Phase 1a: Sync all independent FUTU_ACCOUNTS (incl. sync-only accounts not in NAV_ACCOUNTS).
            for sync_acct in sync_scope:
                if callable(futu_sync_runner):
                    try:
                        s_res = dict(futu_sync_runner(sync_acct, dry_run) or {})
                    except Exception as exc:
                        s_res = {
                            "success": False,
                            "status": "futu_sync_failed",
                            "account": sync_acct,
                            "error": str(exc) or exc.__class__.__name__,
                        }
                else:
                    s_res = {
                        "success": True,
                        "status": "skipped_no_sync_runner",
                        "account": sync_acct,
                    }
                futu_sync_results[sync_acct] = s_res
                if s_res.get("success") is False:
                    failed_sync_accounts.add(sync_acct)
                    if operation_state_store is not None and not dry_run:
                        operation_state_store.record_nav_run_ledger_entry(
                            run_id=f"{resolved_run_id}:{sync_acct}:futu-sync",
                            account=sync_acct,
                            nav_date=resolved_nav_date.isoformat(),
                            trigger_source="scheduled_morning",
                            status="futu_sync_failed",
                            error_code=str(s_res.get("error_code") or "futu_sync_failed"),
                            error_message=str(s_res.get("error") or "Futu sync failed"),
                        )

        if ready_accounts:
            global_trigger = {
                "mode": "daily_nav_global_preflight",
                "nav_date": resolved_nav_date.isoformat(),
                "run_id": resolved_run_id,
                "accounts": list(ready_accounts),
            }
            try:
                global_preflight = self._holdings_preflight().scan_global_orphans(
                    dry_run=dry_run,
                    confirm=confirm,
                    trigger=global_trigger,
                )
            except Exception as exc:
                global_preflight = {
                    "success": False,
                    "status": "holdings_preflight_failed",
                    "scope": "global",
                    "global_blocker": True,
                    "error": str(exc) or exc.__class__.__name__,
                }
            if not global_preflight.get("success"):
                for target_account in ready_accounts:
                    items_by_account[target_account] = {
                        **global_preflight,
                        "account": target_account,
                        "date": resolved_nav_date.isoformat(),
                    }
            elif scheduled_morning:
                from datetime import timezone as _tz
                from zoneinfo import ZoneInfo
                from src import config as _cfg
                from src.app.futu_sync_evidence import FutuSyncEvidenceStore
                from src.app.historical_nav_evidence_builder import (
                    NonFutuMutationAuditError,
                    _ensure_utc,
                    classify_nav_target_mode,
                    extract_latest_non_futu_mutation_utc,
                )

                _bj_tz = ZoneInfo("Asia/Shanghai")

                def _clock_now() -> datetime:
                    if callable(now_utc_factory):
                        return _ensure_utc(now_utc_factory())
                    if now_utc is not None:
                        return _ensure_utc(now_utc)
                    return datetime.now(_tz.utc)

                def _contiguous_prior_recoverable(active_issues: Sequence[Mapping[str, Any]]) -> list[date]:
                    """Finding 04: Return ONLY contiguous missed/failed dates strictly BEFORE any non_final/calendar_unknown/intent blocker."""
                    out: list[date] = []
                    for iss in active_issues:
                        d_str = str(iss.get("date") or "")
                        if d_str >= resolved_nav_date.isoformat():
                            break
                        if iss.get("status") in {"missed", "failed"}:
                            out.append(date.fromisoformat(d_str))
                        else:
                            break
                    return out

                is_explicit_date = nav_date is not None and str(nav_date) != "auto"
                futu_profiles = dict(_cfg.get("futu.profiles") or {})

                # Phase 1b: Time-sensitive (<09:00) market-close check & valuation capture across ALL ready NAV accounts.
                # Per-account exception boundary guarantees one broken account never aborts other accounts (Finding 08).
                phase1_captures: Dict[str, Dict[str, Any]] = {}
                phase1_modes: Dict[str, Dict[str, Any]] = {}
                for target_account in ready_accounts:
                    if target_account in failed_sync_accounts:
                        s_info = futu_sync_results.get(target_account) or {}
                        items_by_account[target_account] = {
                            "success": False,
                            "status": "futu_sync_failed",
                            "account": target_account,
                            "date": resolved_nav_date.isoformat(),
                            "error": str(s_info.get("error") or "Futu holdings sync failed"),
                            "futu_sync": s_info,
                        }
                        continue
                    try:
                        p1_now = _clock_now()
                        acct_holdings = (
                            self.storage.get_holdings(account=target_account, include_empty=False) or []
                            if callable(getattr(self.storage, "get_holdings", None))
                            else []
                        )
                        acct_meta = None
                        accounts_repo = getattr(self.storage, "accounts", None)
                        if accounts_repo is not None and callable(getattr(accounts_repo, "get_account", None)):
                            acct_meta = accounts_repo.get_account(target_account)
                        latest_mut = None
                        audit_err = None
                        try:
                            latest_mut = extract_latest_non_futu_mutation_utc(self.storage, target_account)
                        except NonFutuMutationAuditError as exc:
                            audit_err = str(exc)

                        futu_checker = None
                        if target_account in futu_profiles or any(
                            str(getattr(h, "broker", "") or "").strip() == "富途" for h in acct_holdings
                        ):
                            def _make_futu_checker(acct=target_account, holds=acct_holdings, now_dt=p1_now):
                                return lambda: FutuSyncEvidenceStore().require_nav_capture(
                                    acct,
                                    resolved_nav_date,
                                    holds,
                                    calendar=job_calendar,
                                    now_utc=now_dt,
                                )

                            futu_checker = _make_futu_checker()

                        mode_info = classify_nav_target_mode(
                            nav_date=resolved_nav_date,
                            run_now_utc=p1_now,
                            account=target_account,
                            account_holdings=acct_holdings,
                            account_meta=acct_meta,
                            latest_non_futu_mutation_bj=latest_mut,
                            non_futu_mutation_audit_error=audit_err,
                            calendar=job_calendar,
                            is_explicit_date=is_explicit_date,
                            futu_profiles=futu_profiles,
                            futu_sync_failed=(target_account in failed_sync_accounts),
                            futu_capture_checker=futu_checker,
                        )
                        phase1_modes[target_account] = mode_info
                        if mode_info["mode"] in {"not_due_market_open", "calendar_unknown"}:
                            items_by_account[target_account] = {
                                "success": mode_info["mode"] == "not_due_market_open",
                                "status": mode_info["mode"],
                                "account": target_account,
                                "date": resolved_nav_date.isoformat(),
                                "reason": mode_info["reason"],
                                "target_mode": mode_info,
                            }
                            continue
                        if mode_info["mode"] == "routine_current_capture":
                            cap = self._capture_phase1_valuation(
                                target_account=target_account,
                                resolved_nav_date=resolved_nav_date,
                                resolved_run_id=resolved_run_id,
                                job_calendar=job_calendar,
                                price_timeout=price_timeout,
                                dry_run=dry_run,
                                confirm=confirm,
                                run_quote_pool=run_quote_pool,
                                now_utc=p1_now,
                            )
                            phase1_captures[target_account] = cap
                            if cap.get("success") and operation_state_store is not None and not dry_run and confirm:
                                operation_state_store.record_nav_run_ledger_entry(
                                    run_id=f"{resolved_run_id}:{target_account}:phase1",
                                    account=target_account,
                                    nav_date=resolved_nav_date.isoformat(),
                                    trigger_source="scheduled_morning",
                                    status="captured_pending_prior_gap",
                                    valuation_ref=cap.get("valuation_ref"),
                                )
                    except Exception as exc:
                        items_by_account[target_account] = {
                            "success": False,
                            "status": "phase1_account_error",
                            "reason_code": "phase1_account_error",
                            "account": target_account,
                            "date": resolved_nav_date.isoformat(),
                            "error": str(exc) or exc.__class__.__name__,
                        }

                # Phase 2: Per-account isolated chronological recovery & formal settlement (can run past 09:00!).
                for target_account in ready_accounts:
                    if target_account in items_by_account:
                        continue
                    try:
                        p2_now = _clock_now()
                        p2_run_date = _coerce_date(run_date) if run_date is not None else p2_now.astimezone(_bj_tz).date()
                        cap = phase1_captures.get(target_account)
                        mode_info = phase1_modes.get(target_account) or {}
                        recovery_result = None
                        prior_block_date = None

                        from src.app.nav_coverage_audit_service import NavCoverageAuditService

                        cov_calendar = resolve_coverage_calendar(job_calendar, storage=self.storage)
                        cov_auditor = (
                            gap_recovery_service.coverage_service
                            if gap_recovery_service is not None
                            else NavCoverageAuditService(
                                storage=self.storage,
                                operation_state_store=operation_state_store,
                                calendar=cov_calendar,
                            )
                        )
                        cov_before = cov_auditor.audit_account_readonly(
                            target_account,
                            run_date=p2_run_date,
                            now_utc=p2_now,
                            calendar=cov_calendar,
                        )
                        active_before = list(cov_before.get("active_segment_issues") if "active_segment_issues" in cov_before else (cov_before.get("issues") or ()))
                        prior_issues = [
                            iss for iss in active_before
                            if str(iss.get("date") or "") < resolved_nav_date.isoformat()
                        ]
                        has_open_intent = any(
                            iss.get("status") == "pending_recovery_intent"
                            for iss in active_before
                        ) or bool(
                            operation_state_store is not None
                            and operation_state_store.list_open_nav_recovery_intents(target_account)
                        )
                        prior_block_reason_code = "blocked_by_prior_gap"
                        if prior_issues or has_open_intent:
                            if gap_recovery_service is not None:
                                prior_missed = _contiguous_prior_recoverable(prior_issues)
                                if has_open_intent or prior_missed:
                                    recovery_result = gap_recovery_service.recover_account(
                                        account=target_account,
                                        run_id=f"{resolved_run_id}:{target_account}:recovery",
                                        run_date=p2_run_date,
                                        now_utc=p2_now,
                                        calendar=cov_calendar,
                                        dry_run=dry_run,
                                        confirm=confirm,
                                        automatic=True,
                                        target_dates=None if has_open_intent else prior_missed,
                                        before_date=resolved_nav_date,
                                    )
                                cov_after = cov_auditor.audit_account_readonly(
                                    target_account,
                                    run_date=p2_run_date,
                                    now_utc=p2_now,
                                    calendar=cov_calendar,
                                )
                                active_after = list(cov_after.get("active_segment_issues") if "active_segment_issues" in cov_after else (cov_after.get("issues") or ()))
                                remaining_blocking = [
                                    iss for iss in active_after
                                    if iss.get("status") == "pending_recovery_intent"
                                    or str(iss.get("date") or "") < resolved_nav_date.isoformat()
                                ]
                            else:
                                remaining_blocking = [
                                    iss for iss in active_before
                                    if iss.get("status") == "pending_recovery_intent"
                                    or str(iss.get("date") or "") < resolved_nav_date.isoformat()
                                ]
                            remaining_open_intents = (
                                operation_state_store.list_open_nav_recovery_intents(target_account)
                                if operation_state_store is not None
                                else []
                            )
                            if remaining_blocking:
                                prior_block_date = str(remaining_blocking[0]["date"])
                                if remaining_blocking[0].get("status") == "pending_recovery_intent":
                                    prior_block_reason_code = "pending_recovery_intent"
                            elif remaining_open_intents:
                                prior_block_date = str(
                                    remaining_open_intents[0].get("gap_date")
                                    or resolved_nav_date.isoformat()
                                )
                                prior_block_reason_code = "pending_recovery_intent"
                            elif has_open_intent and gap_recovery_service is None:
                                prior_block_date = resolved_nav_date.isoformat()
                                prior_block_reason_code = "pending_recovery_intent"

                        if prior_block_date is not None:
                            archived_ref = (cap or {}).get("valuation_ref") if (cap and cap.get("success")) else None
                            items_by_account[target_account] = {
                                "success": False,
                                "status": "blocked_by_prior_gap",
                                "reason_code": prior_block_reason_code,
                                "account": target_account,
                                "date": resolved_nav_date.isoformat(),
                                "upstream_gap_date": prior_block_date,
                                "valuation_ref": archived_ref,
                                **({"capture_status": cap.get("status"), "capture_error": cap.get("error")} if (cap and not cap.get("success")) else {}),
                                "error": (
                                    f"存在未解决的前序缺口或未结恢复意图 {prior_block_date}，当日正式结算已阻断（已保留采集证据）"
                                    if archived_ref
                                    else f"存在未解决的前序缺口或未结恢复意图 {prior_block_date}，当日正式结算已阻断"
                                ),
                                "recovery": recovery_result,
                            }
                            if operation_state_store is not None and not dry_run:
                                operation_state_store.record_nav_run_ledger_entry(
                                    run_id=f"{resolved_run_id}:{target_account}",
                                    account=target_account,
                                    nav_date=resolved_nav_date.isoformat(),
                                    trigger_source="scheduled_morning",
                                    status="blocked_by_prior_gap",
                                    error_code=prior_block_reason_code,
                                    error_message=f"blocked by {prior_block_reason_code} {prior_block_date}",
                                    valuation_ref=archived_ref,
                                    upstream_gap_date=prior_block_date,
                                )
                            continue

                        if cap is not None and not cap.get("success"):
                            items_by_account[target_account] = cap
                            if operation_state_store is not None and not dry_run:
                                operation_state_store.record_nav_run_ledger_entry(
                                    run_id=f"{resolved_run_id}:{target_account}",
                                    account=target_account,
                                    nav_date=resolved_nav_date.isoformat(),
                                    trigger_source="scheduled_morning",
                                    status="failed",
                                    error_code=str(
                                        cap.get("reason_code")
                                        or cap.get("status")
                                        or "phase1_failed"
                                    ),
                                    error_message=str(
                                        cap.get("error")
                                        or "Phase 1 valuation capture failed"
                                    ),
                                    valuation_ref=None,
                                )
                            continue

                        # Defense-in-depth: re-read resolved_nav_date after prior recovery/intent resume
                        # so today is NEVER settled twice!
                        if not overwrite_existing and not dry_run:
                            live_today = self.storage.get_nav_on_date(target_account, resolved_nav_date)
                            if live_today is not None:
                                live_fin = evaluate_nav_finality(
                                    dict(live_today.details or {}),
                                    target_date=resolved_nav_date,
                                )
                                if live_fin.eligible:
                                    items_by_account[target_account] = {
                                        "success": True,
                                        "status": "skipped_existing_nav",
                                        "account": target_account,
                                        "date": resolved_nav_date.isoformat(),
                                        "record_id": live_today.record_id,
                                        "nav": live_today.nav,
                                        **({"prior_recovery": recovery_result} if recovery_result is not None else {}),
                                    }
                                    continue

                        if mode_info.get("mode") == "historical_evidence_required":
                            if gap_recovery_service is not None:
                                hist_res = gap_recovery_service.recover_account(
                                    account=target_account,
                                    run_id=f"{resolved_run_id}:{target_account}:historical",
                                    run_date=p2_run_date,
                                    now_utc=p2_now,
                                    calendar=job_calendar,
                                    dry_run=dry_run,
                                    confirm=confirm,
                                    automatic=True,
                                    target_dates=[resolved_nav_date],
                                )
                                items_by_account[target_account] = {
                                    **hist_res,
                                    "account": target_account,
                                    "date": resolved_nav_date.isoformat(),
                                    "target_mode": mode_info,
                                }
                            else:
                                items_by_account[target_account] = {
                                    "success": False,
                                    "status": "historical_evidence_required",
                                    "account": target_account,
                                    "date": resolved_nav_date.isoformat(),
                                    "reason": mode_info.get("reason"),
                                    "error": f"当日需历史证据路径（{mode_info.get('reason')}），拒绝例行实时采集",
                                    "target_mode": mode_info,
                                }
                            continue

                        # Settle formally reusing Phase 1 sealed valuation_ref (safe even past 09:00!).
                        settled = self._run_account(
                            target_account=target_account,
                            resolved_nav_date=resolved_nav_date,
                            dry_run=dry_run,
                            confirm=confirm,
                            overwrite_existing=overwrite_existing,
                            price_timeout=price_timeout,
                            use_bulk_persist=use_bulk_persist,
                            sync_futu_cash_mmf=False,
                            resolved_sync_futu_dry_run=True,
                            resolved_run_id=resolved_run_id,
                            run_quote_pool=run_quote_pool,
                            valuation_ref=(cap or {}).get("valuation_ref") if (not dry_run and confirm) else None,
                            job_calendar=job_calendar,
                            reason=reason,
                            expected_plan_sha256=expected_plan_sha256,
                        )
                        if recovery_result is not None:
                            settled["prior_recovery"] = recovery_result
                        items_by_account[target_account] = settled
                    except Exception as exc:
                        items_by_account[target_account] = {
                            "success": False,
                            "status": "phase2_account_error",
                            "reason_code": "phase2_account_error",
                            "account": target_account,
                            "date": resolved_nav_date.isoformat(),
                            "error": str(exc) or exc.__class__.__name__,
                        }
            else:
                from datetime import timezone as _tz
                from zoneinfo import ZoneInfo
                from src import config as _cfg
                from src.app.historical_nav_evidence_builder import (
                    NonFutuMutationAuditError,
                    _ensure_utc,
                    classify_nav_target_mode,
                    extract_latest_non_futu_mutation_utc,
                )
                from src.app.nav_coverage_audit_service import NavCoverageAuditService

                _bj_tz = ZoneInfo("Asia/Shanghai")
                is_explicit_date = nav_date is not None and str(nav_date) != "auto"
                if callable(now_utc_factory):
                    eff_now = _ensure_utc(now_utc_factory())
                elif self.option_close_now_utc is not None:
                    eff_now = _ensure_utc(self.option_close_now_utc)
                elif now_utc is not None:
                    eff_now = _ensure_utc(now_utc)
                elif run_date is not None and (dry_run or not is_explicit_date):
                    # HTTP & CLI write endpoints already reject external run_date/now_utc (422 / SystemExit).
                    # Only dry_run previews or internal Python auto-date callers with an injected run_date may anchor to it.
                    rd = _coerce_date(run_date)
                    eff_now = datetime(rd.year, rd.month, rd.day, 8, 30, tzinfo=_bj_tz).astimezone(_tz.utc)
                else:
                    eff_now = datetime.now(_tz.utc)
                eff_run_date = (
                    _coerce_date(run_date)
                    if (run_date is not None and (dry_run or not is_explicit_date))
                    else eff_now.astimezone(_bj_tz).date()
                )
                futu_profiles = dict(_cfg.get("futu.profiles") or {})

                cov_calendar = resolve_coverage_calendar(job_calendar, storage=self.storage)
                cov_svc = None
                if gap_recovery_service is not None:
                    cov_svc = gap_recovery_service.coverage_service
                elif operation_state_store is not None:
                    cov_svc = NavCoverageAuditService(
                        storage=self.storage,
                        operation_state_store=operation_state_store,
                        calendar=cov_calendar,
                    )

                for target_account in ready_accounts:
                    if target_account in failed_sync_accounts:
                        s_info = futu_sync_results.get(target_account) or {}
                        items_by_account[target_account] = {
                            "success": False,
                            "status": "futu_sync_failed",
                            "account": target_account,
                            "date": resolved_nav_date.isoformat(),
                            "error": str(s_info.get("error") or "Futu holdings sync failed"),
                            "futu_sync": s_info,
                        }
                        continue
                    try:
                        acct_holdings = (
                            self.storage.get_holdings(account=target_account, include_empty=False) or []
                            if callable(getattr(self.storage, "get_holdings", None))
                            else []
                        )
                        acct_meta = None
                        accounts_repo = getattr(self.storage, "accounts", None)
                        if accounts_repo is not None and callable(getattr(accounts_repo, "get_account", None)):
                            acct_meta = accounts_repo.get_account(target_account)

                        # 1. Active-segment prior-gap & open-intent check (applies even when overwrite_existing=True; fail-closed on read error!)
                        if cov_svc is not None:
                            try:
                                cov_now = cov_svc.audit_account_readonly(
                                    target_account,
                                    run_date=eff_run_date,
                                    now_utc=eff_now,
                                    calendar=cov_calendar,
                                )
                            except Exception as cov_exc:
                                items_by_account[target_account] = {
                                    "success": False,
                                    "status": "prior_gap_audit_failed",
                                    "reason_code": "prior_gap_audit_failed",
                                    "account": target_account,
                                    "date": resolved_nav_date.isoformat(),
                                    "error": f"前序缺口核对读取失败（fail-closed）: {cov_exc}",
                                }
                                continue
                            active_issues = list(
                                cov_now.get("active_segment_issues")
                                if "active_segment_issues" in cov_now
                                else (cov_now.get("issues") or ())
                            )
                            blocking_issues = [
                                iss for iss in active_issues
                                if iss.get("status") == "pending_recovery_intent"
                                or str(iss.get("date") or "") < resolved_nav_date.isoformat()
                            ]
                            direct_open_intents = (
                                operation_state_store.list_open_nav_recovery_intents(target_account)
                                if operation_state_store is not None
                                else []
                            )
                            if blocking_issues or direct_open_intents:
                                if blocking_issues:
                                    upstream_gap = str(blocking_issues[0]["date"])
                                    block_reason = (
                                        "pending_recovery_intent"
                                        if blocking_issues[0].get("status") == "pending_recovery_intent"
                                        else "blocked_by_prior_gap"
                                    )
                                else:
                                    upstream_gap = str(
                                        direct_open_intents[0].get("gap_date")
                                        or resolved_nav_date.isoformat()
                                    )
                                    block_reason = "pending_recovery_intent"
                                items_by_account[target_account] = {
                                    "success": False,
                                    "status": "blocked_by_prior_gap",
                                    "reason_code": block_reason,
                                    "account": target_account,
                                    "date": resolved_nav_date.isoformat(),
                                    "upstream_gap_date": upstream_gap,
                                    "error": f"存在未解决的前序缺口或未结恢复意图 {upstream_gap}，禁止跨过缺口直接结算 {resolved_nav_date.isoformat()}",
                                }
                                continue

                        # 2. Target-mode & market-close gate (never bypassed by overwrite_existing!)
                        if enforce_target_mode_gate:
                            latest_mut = None
                            audit_err = None
                            try:
                                latest_mut = extract_latest_non_futu_mutation_utc(self.storage, target_account)
                            except NonFutuMutationAuditError as exc:
                                audit_err = str(exc)
                            mode_info = classify_nav_target_mode(
                                nav_date=resolved_nav_date,
                                run_now_utc=eff_now,
                                account=target_account,
                                account_holdings=acct_holdings,
                                account_meta=acct_meta,
                                latest_non_futu_mutation_bj=latest_mut,
                                non_futu_mutation_audit_error=audit_err,
                                calendar=job_calendar,
                                is_explicit_date=is_explicit_date,
                                futu_profiles=futu_profiles,
                                futu_sync_failed=(target_account in failed_sync_accounts),
                            )
                            if mode_info["mode"] in {"not_due_market_open", "calendar_unknown"}:
                                items_by_account[target_account] = {
                                    "success": mode_info["mode"] == "not_due_market_open",
                                    "status": mode_info["mode"],
                                    "account": target_account,
                                    "date": resolved_nav_date.isoformat(),
                                    "reason": mode_info["reason"],
                                    "target_mode": mode_info,
                                }
                                continue
                            if (
                                valuation_ref is None
                                and mode_info["mode"] == "historical_evidence_required"
                            ):
                                items_by_account[target_account] = {
                                    "success": False,
                                    "status": "historical_evidence_required",
                                    "reason_code": mode_info.get("reason") or "historical_evidence_required",
                                    "account": target_account,
                                    "date": resolved_nav_date.isoformat(),
                                    "reason": mode_info["reason"],
                                    "error": f"目标日需历史证据路径（{mode_info['reason']}），禁止实时持仓/行情代填",
                                    "target_mode": mode_info,
                                }
                                continue

                        if (
                            overwrite_existing
                            and not dry_run
                            and not str(expected_plan_sha256 or "").strip()
                        ):
                            items_by_account[target_account] = {
                                "success": False,
                                "status": "failed",
                                "error_code": "NAV_OVERWRITE_PLAN_REQUIRED",
                                "stage": "overwrite_preflight",
                                "account": target_account,
                                "date": resolved_nav_date.isoformat(),
                                "error": "NAV overwrite write requires --expected-plan-sha256 from overwrite preview",
                            }
                            continue

                        items_by_account[target_account] = self._run_account(
                            target_account=target_account,
                            resolved_nav_date=resolved_nav_date,
                            dry_run=dry_run,
                            confirm=confirm,
                            overwrite_existing=overwrite_existing,
                            price_timeout=price_timeout,
                            use_bulk_persist=use_bulk_persist,
                            sync_futu_cash_mmf=sync_futu_cash_mmf,
                            resolved_sync_futu_dry_run=resolved_sync_futu_dry_run,
                            resolved_run_id=resolved_run_id,
                            run_quote_pool=run_quote_pool,
                            valuation_ref=valuation_ref,
                            job_calendar=job_calendar,
                            reason=reason,
                            expected_plan_sha256=expected_plan_sha256,
                        )
                    except Exception as exc:
                        items_by_account[target_account] = {
                            "success": False,
                            "status": "account_run_error",
                            "reason_code": "account_run_error",
                            "account": target_account,
                            "date": resolved_nav_date.isoformat(),
                            "error": str(exc) or exc.__class__.__name__,
                        }

        # Finding 08: Even when target date already has a final record (skipped_existing_nav),
        # STILL audit prior active-segment gaps (and trigger Phase 2 recovery in scheduled_morning if authorized!).
        if gap_recovery_service is not None or operation_state_store is not None:
            from datetime import timezone as _tz
            from zoneinfo import ZoneInfo
            from src.app.historical_nav_evidence_builder import _ensure_utc
            from src.app.nav_coverage_audit_service import NavCoverageAuditService

            _bj_tz = ZoneInfo("Asia/Shanghai")
            audit_now = (
                _ensure_utc(now_utc_factory())
                if callable(now_utc_factory)
                else (_ensure_utc(now_utc) if now_utc is not None else datetime.now(_tz.utc))
            )
            audit_run_date = _coerce_date(run_date) if run_date is not None else audit_now.astimezone(_bj_tz).date()
            audit_calendar = resolve_coverage_calendar(job_calendar, storage=self.storage)
            audit_svc = (
                gap_recovery_service.coverage_service
                if gap_recovery_service is not None
                else NavCoverageAuditService(
                    storage=self.storage,
                    operation_state_store=operation_state_store,
                    calendar=audit_calendar,
                )
            )
            for target_account in target_accounts:
                item = items_by_account.get(target_account)
                if not isinstance(item, dict) or item.get("status") != "skipped_existing_nav":
                    continue
                try:
                    cov_skip = audit_svc.audit_account_readonly(
                        target_account,
                        run_date=audit_run_date,
                        now_utc=audit_now,
                        calendar=audit_calendar,
                    )
                    active_skip = list(
                        cov_skip.get("active_segment_issues")
                        if "active_segment_issues" in cov_skip
                        else (cov_skip.get("issues") or ())
                    )
                    prior_skip = [
                        iss for iss in active_skip
                        if str(iss.get("date") or "") < resolved_nav_date.isoformat()
                    ]
                    has_open_skip_intent = any(
                        iss.get("status") == "pending_recovery_intent"
                        for iss in prior_skip
                    ) or bool(
                        operation_state_store is not None
                        and operation_state_store.list_open_nav_recovery_intents(target_account)
                    )
                    if prior_skip or has_open_skip_intent:
                        if prior_skip:
                            item["prior_gaps_detected"] = [str(i["date"]) for i in prior_skip]
                            item["upstream_gap_date"] = str(prior_skip[0]["date"])
                        if scheduled_morning and gap_recovery_service is not None:
                            contiguous = []
                            for iss in prior_skip:
                                if iss.get("status") in {"missed", "failed"}:
                                    contiguous.append(date.fromisoformat(str(iss["date"])))
                                else:
                                    break
                            if has_open_skip_intent or contiguous:
                                item["prior_recovery"] = gap_recovery_service.recover_account(
                                    account=target_account,
                                    run_id=f"{resolved_run_id}:{target_account}:prior-recovery",
                                    run_date=audit_run_date,
                                    now_utc=audit_now,
                                    calendar=job_calendar,
                                    dry_run=dry_run,
                                    confirm=confirm,
                                    automatic=True,
                                    target_dates=None if has_open_skip_intent else contiguous,
                                )
                except Exception as skip_exc:
                    item["prior_recovery_error"] = str(skip_exc) or skip_exc.__class__.__name__
                    item["prior_recovery"] = {
                        "success": False,
                        "status": "prior_recovery_failed",
                        "error": str(skip_exc) or skip_exc.__class__.__name__,
                    }

        if scheduled_morning:
            sync_only_failures = {
                acct: res
                for acct, res in futu_sync_results.items()
                if acct not in items_by_account and res.get("success") is False
            }

        items = [items_by_account[target_account] for target_account in target_accounts]

        summary = self._summarize(items)
        blocking_statuses = {
            "failed",
            "nav_history_duplicate",
            "recovery_required",
            "existing_nav_not_final",
            "account_archived_nav_forbidden",
            "holdings_confirmation_required",
            "holdings_evidence_unavailable",
            "holdings_preflight_failed",
            "blocked_by_prior_gap",
            "prior_gap_audit_failed",
            "historical_evidence_required",
            "calendar_unknown",
            "cash_flow_dataset_blocked",
            "futu_sync_failed",
            "futu_capture_fx_missing",
        }
        has_sync_only_failure = bool(sync_only_failures)
        has_blocker = has_sync_only_failure or any(
            str(item.get("status")) in blocking_statuses
            or item.get("success") is False
            or (
                isinstance(item.get("prior_recovery"), dict)
                and item["prior_recovery"].get("success") is False
            )
            or bool(item.get("prior_recovery_error"))
            for item in items
        )
        if not has_blocker:
            status = "completed"
        elif len(items) == 1 and items[0].get("status") in {"partial", "recovery_required", "blocked_by_prior_gap"}:
            status = str(items[0]["status"])
        else:
            status = "failed" if len(items) == 1 and not has_sync_only_failure else "partial"

        payload = {
            "success": not has_blocker,
            "status": status,
            "date": resolved_nav_date.isoformat(),
            "run_id": resolved_run_id,
            "dry_run": dry_run,
            "confirm": confirm,
            "calendar": calendar_info,
            "account_source": account_result.get("source"),
            "configured_accounts": nav_accounts(),
            "complete_account_scope": set(target_accounts) == set(nav_accounts()),
            "accounts": target_accounts,
            "items": items,
            "summary": summary,
            "pricing_summary": run_quote_pool.summary(),
            "global_holdings_preflight": global_preflight,
        }
        if scheduled_morning:
            payload["scheduled_morning"] = True
            payload["futu_sync_results"] = futu_sync_results
            if has_sync_only_failure:
                payload["sync_only_failures"] = sync_only_failures
        if excluded_accounts:
            payload["excluded_accounts"] = excluded_accounts
        return payload
