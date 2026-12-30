"""Evidence-driven chronological historical NAV gap recovery with write-ahead intents,
protected v2 evidence preservation, full-window cash-flow/FX fingerprint checks,
and automatic multi-batch continuation with fine-grained authorization revocation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any, Callable, Mapping, Optional, Sequence
from uuid import uuid4

from src.app.business_calendar_service import BusinessCalendarService, fork_operation_calendar
from src.app.historical_nav_evidence_builder import HistoricalNavEvidenceBuilder
from src.app.nav_coverage_audit_service import NavCoverageAuditService
from src.app.nav_finality import NavWriteContext, evaluate_nav_finality
from src.domain.snapshot_contracts import (
    SnapshotWriteAuthority,
    digest_payload,
    snapshot_digest,
)
from src.maintenance.nav_history_repair.common import (
    BASE_FIELDS,
    MAINTENANCE_FIELDS,
    PROTECTED_EVIDENCE_KEYS,
    FieldState,
    FreshNavRow,
    maintenance_dependency_evidence,
    maintenance_target_states,
    read_fresh_nav_rows,
    recompute_derived_row,
    state_subset,
    validate_protected_evidence_preservation,
)
from src.models import NAVHistory
from src.time_utils import bj_today


def _stable_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _norm_num(value: Any) -> Optional[str]:
    if value is None:
        return None
    dec = Decimal(str(value))
    if dec == 0:
        return "0"
    return format(dec.normalize(), "f")


def _nav_content_digest(nav: NAVHistory) -> str:
    fin = dict(((nav.details or {}).get("finality") or {}))
    fin.pop("recorded_at", None)
    payload = {
        "account": nav.account,
        "date": nav.date.isoformat(),
        **{f: _norm_num(getattr(nav, f)) for f in BASE_FIELDS},
        "shares": _norm_num(nav.shares),
        "nav": _norm_num(nav.nav),
        "cash_flow": _norm_num(nav.cash_flow),
        "share_change": _norm_num(nav.share_change),
        "finality": fin,
    }
    return _stable_digest(payload)


def _protected_evidence_digest(details: Optional[Mapping[str, Any]]) -> str:
    subset = {
        k: (details or {}).get(k)
        for k in PROTECTED_EVIDENCE_KEYS
        if isinstance(details, Mapping) and k in details
    }
    return _stable_digest(subset)


def _dataset_fingerprints(dataset: Any) -> dict[str, Any]:
    return {
        "financial_fingerprint": str(dataset.financial_fingerprint),
        "fx_confirmation_fingerprint": str(dataset.fx_confirmation_fingerprint),
    }


def _verify_dataset_fingerprints(dataset: Any, expected: Mapping[str, Any]) -> tuple[bool, Optional[str]]:
    """Verify cash-flow completeness, financial_fingerprint, and fx_confirmation_fingerprint.

    Deliberately ignores ``effect_store_revision`` (fresh scan UUID per invocation),
    matching ``src/maintenance/nav_history_repair/cash_restatement.py:165-172``.
    """
    if not getattr(dataset, "complete", False):
        return False, "cash_flow_dataset_blocked"
    for field in ("financial_fingerprint", "fx_confirmation_fingerprint"):
        if str(getattr(dataset, field, "")) != str(expected.get(field, "")):
            return False, f"cash_flow_or_fx_fingerprint_drifted:{field}"
    return True, None


@dataclass(frozen=True)
class _RepairContext:
    account: str
    storage: Any
    portfolio: Any


def _row_matches_envelopes(row: FreshNavRow, expected_envelopes: Mapping[str, Mapping[str, Any]]) -> bool:
    for field, envelope in expected_envelopes.items():
        exp_state = FieldState.from_envelope(envelope)
        live_state = row.field_states.get(field, FieldState.missing())
        if live_state != exp_state:
            return False
    return True


def _is_manual_derived_override(
    *,
    context: _RepairContext,
    observed: FreshNavRow,
    pre_existing_navs: list[NAVHistory],
    run_id: str,
    calendar: Optional[BusinessCalendarService] = None,
) -> bool:
    """Detect whether a manual downstream row overrode derived shares/nav rather than only base facts."""
    details = dict(observed.nav.details or {})
    fin_status = str((details.get("finality") or {}).get("status") or "")
    if fin_status != "manual":
        return False
    try:
        canonical_before, _ = recompute_derived_row(
            context=context,
            observed=observed,
            working_navs=pre_existing_navs,
            run_id=f"{run_id}:manual-check:{observed.nav.date.isoformat()}",
            calendar=calendar,
        )
    except Exception:
        return True
    obs_shares = Decimal(str(observed.nav.shares))
    can_shares = Decimal(str(canonical_before.shares))
    obs_nav = Decimal(str(observed.nav.nav))
    can_nav = Decimal(str(canonical_before.nav))
    if abs(obs_shares - can_shares) >= Decimal("0.01"):
        return True
    if abs(obs_nav - can_nav) >= Decimal("0.0001"):
        return True
    return False


def _has_unresolved_business_day_gap_between(
    d_start: date,
    d_end: date,
    existing_dates: set[date],
    calendar: BusinessCalendarService,
) -> bool:
    """Return True if any business day (or unverified calendar date) strictly between d_start and d_end is missing."""
    cur = d_start + timedelta(days=1)
    while cur < d_end:
        if cur not in existing_dates:
            try:
                is_bday = calendar.is_business_day(cur)
            except Exception:
                return True
            if is_bday is True or is_bday is None:
                return True
        cur += timedelta(days=1)
    return False


def _same_lifecycle_downstream(
    fresh_rows: Sequence[FreshNavRow],
    target_date: date,
) -> list[FreshNavRow]:
    downstream: list[FreshNavRow] = []
    for row in sorted(fresh_rows, key=lambda r: r.nav.date):
        if row.nav.date <= target_date:
            continue
        fin_status = str(((row.nav.details or {}).get("finality") or {}).get("status") or "")
        if fin_status == "initial":
            break
        downstream.append(row)
        if fin_status == "closed":
            break
    return downstream


def _contiguous_downstream_prefix(
    fresh_rows: Sequence[FreshNavRow],
    gap_date: date,
    calendar: BusinessCalendarService,
    existing_dates: set[date],
) -> tuple[list[FreshNavRow], bool]:
    """Return the maximal contiguous, formal/manual downstream prefix immediately after ``gap_date``.

    Stops immediately BEFORE:
    - Any unresolved business-day (or unverified calendar) gap between two adjacent rows;
    - Any intermediate row that is non-final/incomplete (neither formal final/closed nor valid manual).
    Returns ``(prefix_rows, truncated_by_later_blocker)``.
    """
    all_downstream = _same_lifecycle_downstream(fresh_rows, gap_date)
    prefix: list[FreshNavRow] = []
    prev_date = gap_date
    for row in all_downstream:
        if _has_unresolved_business_day_gap_between(prev_date, row.nav.date, existing_dates, calendar):
            return prefix, True
        details = dict(row.nav.details or {})
        fin = evaluate_nav_finality(details, target_date=row.nav.date)
        snap_status = details.get("snapshot_status")
        snap_persisted = details.get("snapshot_persisted")
        incomplete_snap = (
            snap_persisted is False
            or (snap_status is not None and str(snap_status) != "complete")
        )
        # Allow recalculation through verified formal (final/closed) or manual rows only
        # (manual derived overrides are checked immediately after by _is_manual_derived_override).
        fin_status = (
            str((fin.finality or {}).get("status") or "")
            if isinstance(fin.finality, Mapping)
            else ""
        )
        if incomplete_snap or (not fin.eligible and fin_status != "manual"):
            return prefix, True
        prefix.append(row)
        prev_date = row.nav.date
    return prefix, False


class NavGapRecoveryService:
    """Chronological historical NAV gap recovery with write-ahead crash recovery and batching."""

    def __init__(
        self,
        *,
        storage: Any,
        portfolio: Any,
        operation_state_store: Any,
        evidence_builder: HistoricalNavEvidenceBuilder,
        coverage_service: Optional[NavCoverageAuditService] = None,
        calendar: Optional[BusinessCalendarService] = None,
        max_days_per_batch: int = 30,
        now_utc_factory: Optional[Callable[[], datetime]] = None,
        run_date_factory: Optional[Callable[[], date]] = None,
    ) -> None:
        self.storage = storage
        self.portfolio = portfolio
        self.operation_state_store = operation_state_store
        self.evidence_builder = evidence_builder
        self.calendar = calendar
        self.max_days_per_batch = max(1, int(max_days_per_batch))
        self.now_utc_factory = now_utc_factory or (lambda: datetime.now(timezone.utc))
        self.run_date_factory = run_date_factory or bj_today
        self.coverage_service = coverage_service or NavCoverageAuditService(
            storage=storage,
            operation_state_store=operation_state_store,
            calendar=calendar,
            now_utc_factory=self.now_utc_factory,
            run_date_factory=self.run_date_factory,
        )

    def _calendar(self, calendar: Optional[BusinessCalendarService] = None) -> BusinessCalendarService:
        # Finding 18: Reuse caller-provided operation calendar without wiping its window cache!
        if calendar is not None:
            return calendar
        base = self.calendar or self.coverage_service._calendar()
        return fork_operation_calendar(base)

    def _check_authorized(self, account: str, *, automatic: bool) -> bool:
        if not automatic:
            return True
        return bool(self.operation_state_store.is_account_auto_recovery_enabled(account))

    def _record_ledger(
        self,
        *,
        run_id: str,
        account: str,
        nav_date: str,
        trigger_source: str,
        status: str,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
        valuation_ref: Optional[str] = None,
        upstream_gap_date: Optional[str] = None,
    ) -> None:
        if self.operation_state_store is None:
            return
        self.operation_state_store.record_nav_run_ledger_entry(
            run_id=run_id,
            account=account,
            nav_date=nav_date,
            trigger_source=trigger_source,
            status=status,
            error_code=error_code,
            error_message=error_message,
            valuation_ref=valuation_ref,
            upstream_gap_date=upstream_gap_date,
        )

    def resolve_open_intents(
        self,
        *,
        account: str,
        run_id: str,
        calendar: BusinessCalendarService,
        dry_run: bool = True,
        confirm: bool = False,
        automatic: bool = False,
        on_downstream_patched: Optional[Callable[[str, str], None]] = None,
    ) -> dict[str, Any]:
        """Inspect or safely resume/abort open write-ahead intents.

        HARD INVARIANT:
        - Read-only / dry_run / unconfirmed / unauthorized automatic callers NEVER write or patch anything.
        - Before ANY downstream patch, verifies BOTH:
          (1) fresh CashFlowDatasetSnapshot for target D AND every downstream D_later matches recorded
              ``financial_fingerprint`` and ``fx_confirmation_fingerprint``;
          (2) target D is committed as ``final`` with complete matching holdings_snapshot(D) and intact ``< D`` deps.
        - If D is absent (e.g. pre-write crash or SQLite rollback), FORBIDS downstream patching and
          cleanly aborts intent as ``aborted_target_not_committed``.
        """
        open_intents = self.operation_state_store.list_open_nav_recovery_intents(account)
        if not open_intents:
            return {"status": "clear", "resolved": [], "blocked": []}

        # Hard permission gate: dry_run / unconfirmed / revoked automatic -> ZERO writes!
        if dry_run or (not confirm) or (automatic and not self._check_authorized(account, automatic=True)):
            return {
                "status": "blocked_by_open_intent",
                "resolved": [],
                "blocked": [
                    {
                        "intent_id": item["intent_id"],
                        "gap_date": item["gap_date"],
                        "state": item["state"],
                        "error_code": item.get("error_code") or "open_intent_present_no_write",
                        "error_message": item.get("error_message") or "存在未结历史恢复意图，当前模式禁止自动续写",
                    }
                    for item in open_intents
                ],
            }

        resolved: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        repair_ctx = _RepairContext(account=account, storage=self.storage, portfolio=self.portfolio)

        for intent in open_intents:
            intent_id = str(intent["intent_id"])
            gap_date_str = str(intent["gap_date"])
            gap_date = date.fromisoformat(gap_date_str)
            state = str(intent["state"])

            # Finding 12: Do NOT permanently brick conflict_blocked/failed intents; re-verify LIVE facts
            # against STEP 1 (target & downstream cash-flow/FX fingerprints) and STEP 2 (target commit/deps)
            # so once the user corrects drifted facts, re-running recovery safely unlocks or aborts!
            if state in {"conflict_blocked", "failed"}:
                pass

            plan = dict(intent.get("plan") or {})
            downstream_targets = list(plan.get("downstream_targets") or ())
            target_cf_expected = dict(plan.get("target_cash_flow_dataset") or {})

            # STEP 1 (PRIOR TO ANY WRITE): Verify fresh cash-flow & FX confirmation fingerprints
            # for BOTH target D AND every affected downstream window D_later!
            target_ds = self.portfolio.build_cash_flow_dataset(
                account=account,
                nav_date=gap_date,
                run_id=f"{run_id}:resume-cf-check:{gap_date_str}",
                calendar=calendar,
            )
            ok_target_cf, err_target_cf = _verify_dataset_fingerprints(target_ds, target_cf_expected)
            if not ok_target_cf:
                self.operation_state_store.update_nav_recovery_intent(
                    intent_id,
                    state="conflict_blocked",
                    error_code="cash_flow_or_fx_fingerprint_drifted",
                    error_message=f"target {gap_date_str} {err_target_cf}",
                )
                blocked.append({
                    "intent_id": intent_id,
                    "gap_date": gap_date_str,
                    "state": "conflict_blocked",
                    "error_code": "cash_flow_or_fx_fingerprint_drifted",
                    "error_message": f"目标日 {gap_date_str} 现金流或汇率确认指纹已漂移，已阻断并停止下游写入",
                })
                break

            cf_drift_error = None
            for dt in downstream_targets:
                dt_date = date.fromisoformat(str(dt["date"]))
                expected_dt_cf = dict(dt.get("expected_cash_flow_dataset") or {})
                live_dt_ds = self.portfolio.build_cash_flow_dataset(
                    account=account,
                    nav_date=dt_date,
                    run_id=f"{run_id}:resume-cf-check:{dt['date']}",
                    calendar=calendar,
                )
                ok_dt_cf, err_dt_cf = _verify_dataset_fingerprints(live_dt_ds, expected_dt_cf)
                if not ok_dt_cf:
                    cf_drift_error = (str(dt["date"]), str(err_dt_cf))
                    break

            if cf_drift_error is not None:
                drift_day, drift_reason = cf_drift_error
                self.operation_state_store.update_nav_recovery_intent(
                    intent_id,
                    state="conflict_blocked",
                    error_code="cash_flow_or_fx_fingerprint_drifted",
                    error_message=f"downstream {drift_day} {drift_reason}",
                )
                blocked.append({
                    "intent_id": intent_id,
                    "gap_date": gap_date_str,
                    "state": "conflict_blocked",
                    "error_code": "cash_flow_or_fx_fingerprint_drifted",
                    "error_message": f"下游日期 {drift_day} 现金流或汇率确认指纹已变化，已阻断且零写入",
                })
                break

            # STEP 2: Read fresh target D, its holdings_snapshot(D), compensation tasks, and all rows.
            fresh_rows = read_fresh_nav_rows(repair_ctx)
            by_date = {r.nav.date: r for r in fresh_rows}
            by_id = {r.record_id: r for r in fresh_rows}
            target_row = by_date.get(gap_date)

            # Case 2a: Target D is ABSENT (pre-write exit or SQLite rollback) -> NEVER patch downstream!
            if target_row is None:
                downstream_clean = True
                for dt in downstream_targets:
                    live_row = by_id.get(str(dt["record_id"]))
                    if live_row is None:
                        downstream_clean = False
                        break
                    if not _row_matches_envelopes(live_row, dt.get("base_fields") or {}):
                        downstream_clean = False
                        break
                    if not _row_matches_envelopes(live_row, dt.get("original_maintenance_fields") or {}):
                        downstream_clean = False
                        break
                if downstream_clean:
                    self.operation_state_store.update_nav_recovery_intent(
                        intent_id,
                        state="aborted_target_not_committed",
                        error_code="target_not_committed",
                        error_message="目标日未落库，已安全终止旧意图且未改动任何下游记录",
                    )
                    resolved.append({
                        "intent_id": intent_id,
                        "gap_date": gap_date_str,
                        "resolution": "aborted_target_not_committed",
                    })
                    continue
                self.operation_state_store.update_nav_recovery_intent(
                    intent_id,
                    state="conflict_blocked",
                    error_code="downstream_drifted_without_target",
                    error_message="目标日未落库但下游记录已偏离原态，已阻断",
                )
                blocked.append({
                    "intent_id": intent_id,
                    "gap_date": gap_date_str,
                    "state": "conflict_blocked",
                    "error_code": "downstream_drifted_without_target",
                    "error_message": "目标日未落库但下游记录已变化，已阻断",
                })
                break

            # Case 2b: Target D exists, check Feishu prepared/failed/unresolved compensation -> NEVER patch downstream!
            target_details = dict(target_row.nav.details or {})
            comp = getattr(self.portfolio, "compensation", None)
            unresolved_task = (
                comp.find_unresolved_by_related_record(target_row.record_id)
                if comp is not None and callable(getattr(comp, "find_unresolved_by_related_record", None)) and target_row.record_id
                else None
            )
            snap_status = str(target_details.get("snapshot_status") or "")
            if (
                unresolved_task is not None
                or target_details.get("snapshot_persisted") is False
                or snap_status in {"prepared", "planned", "failed"}
            ):
                blocked.append({
                    "intent_id": intent_id,
                    "gap_date": gap_date_str,
                    "state": "recovery_required",
                    "error_code": "target_snapshot_incomplete_recovery_required",
                    "error_message": f"{gap_date_str} 目标日处于未完成快照态（{snap_status or 'pending_compensation'}），严禁修补下游，请先走补偿恢复",
                    "task_id": target_details.get("snapshot_task_id") or (unresolved_task or {}).get("task_id"),
                })
                break

            # Case 2c: Target D must be final, match target_nav_digest & target_snapshot_digest, and < D deps intact.
            finality = evaluate_nav_finality(target_details, target_date=gap_date)
            reader = getattr(self.storage, "list_holding_snapshots_fresh", None) or getattr(
                self.storage, "get_holding_snapshots", None
            )
            live_target_snaps = (reader(account=account, as_of=gap_date_str) if callable(reader) else []) or []
            live_snap_digest = snapshot_digest(live_target_snaps) if live_target_snaps else ""
            live_nav_digest = _nav_content_digest(target_row.nav)

            expected_deps = list(plan.get("dependency_evidence") or ())
            live_deps = maintenance_dependency_evidence(
                [r for r in fresh_rows if r.nav.date < gap_date],
                target_dates=[gap_date],
            )
            if (
                not finality.eligible
                or live_nav_digest != str(intent["target_nav_digest"])
                or live_snap_digest != str(intent["target_snapshot_digest"])
                or live_deps != expected_deps
            ):
                self.operation_state_store.update_nav_recovery_intent(
                    intent_id,
                    state="conflict_blocked",
                    error_code="target_or_dependency_digest_mismatch",
                    error_message="目标日记录、持仓快照或前序依赖与原意图不一致，已阻断",
                )
                blocked.append({
                    "intent_id": intent_id,
                    "gap_date": gap_date_str,
                    "state": "conflict_blocked",
                    "error_code": "target_or_dependency_digest_mismatch",
                    "error_message": "目标日记录、持仓快照或前序依赖与原意图不一致，已阻断",
                })
                break

            # STEP 3: Target D & all cash-flow/FX fingerprints verified! Resume remaining downstream rows via CAS.
            cas_failed = None
            revoked_mid_resume = False
            for dt in downstream_targets:
                # Finding 12: Re-check per-account authorization BEFORE EVERY non-atomic downstream patch!
                if automatic and not self._check_authorized(account, automatic=True):
                    revoked_mid_resume = True
                    break
                rec_id = str(dt["record_id"])
                dt_day = str(dt["date"])
                live_rows_now = {r.record_id: r for r in read_fresh_nav_rows(repair_ctx)}
                live_row = live_rows_now.get(rec_id)
                if live_row is None:
                    cas_failed = (dt_day, "downstream_row_missing")
                    break
                if not _row_matches_envelopes(live_row, dt.get("base_fields") or {}):
                    cas_failed = (dt_day, "downstream_base_field_drifted")
                    break
                target_fields = dict(dt.get("target_fields") or {})
                if not target_fields or _row_matches_envelopes(live_row, target_fields):
                    continue
                if not _row_matches_envelopes(live_row, dt.get("original_maintenance_fields") or {}):
                    cas_failed = (dt_day, "downstream_cas_conflict")
                    break

                # Enforce protected evidence preservation before calling storage patch
                if "details" in target_fields:
                    incoming_det = FieldState.from_envelope(target_fields["details"]).value
                    validate_protected_evidence_preservation(
                        live_row.nav.details,
                        incoming_det,
                        require_known_baseline=True,
                    )

                self.storage.patch_nav_maintenance_fields(rec_id, target_fields, dry_run=False)
                # Readback verification after every single downstream patch
                readback = {r.record_id: r for r in read_fresh_nav_rows(repair_ctx)}.get(rec_id)
                if readback is None or not _row_matches_envelopes(readback, target_fields):
                    cas_failed = (dt_day, "downstream_readback_mismatch")
                    break
                if callable(on_downstream_patched):
                    on_downstream_patched(rec_id, dt_day)

            if revoked_mid_resume:
                self.operation_state_store.update_nav_recovery_intent(
                    intent_id,
                    state="applying",
                    error_code="auto_recovery_disabled",
                    error_message="账户自动补算授权已关闭，已暂停剩余下游续修并保留已完成记录",
                )
                blocked.append({
                    "intent_id": intent_id,
                    "gap_date": gap_date_str,
                    "state": "applying",
                    "error_code": "auto_recovery_disabled",
                    "error_message": "账户自动补算授权已关闭，已暂停剩余下游续修",
                })
                break

            if cas_failed is not None:
                c_day, c_code = cas_failed
                self.operation_state_store.update_nav_recovery_intent(
                    intent_id,
                    state="conflict_blocked",
                    error_code=c_code,
                    error_message=f"下游日期 {c_day} 发生并发或手工变更（{c_code}），拒绝覆盖",
                )
                blocked.append({
                    "intent_id": intent_id,
                    "gap_date": gap_date_str,
                    "state": "conflict_blocked",
                    "error_code": c_code,
                    "error_message": f"下游日期 {c_day} 发生变更冲突（{c_code}），已停止续修",
                })
                break

            # STEP 4: Full-chain readback verification before closing intent as completed.
            verify_err = self._verify_post_write_chain(
                repair_ctx=repair_ctx,
                downstream_targets=downstream_targets,
                calendar=calendar,
                run_id=f"{run_id}:resume-verify:{gap_date_str}",
                target_date=gap_date,
                expected_target_record_id=target_row.record_id,
                expected_target_snapshot_digest=str(intent["target_snapshot_digest"]),
            )
            if verify_err is not None:
                self.operation_state_store.update_nav_recovery_intent(
                    intent_id,
                    state="conflict_blocked",
                    error_code="post_write_verification_failed",
                    error_message=verify_err,
                )
                blocked.append({
                    "intent_id": intent_id,
                    "gap_date": gap_date_str,
                    "state": "conflict_blocked",
                    "error_code": "post_write_verification_failed",
                    "error_message": verify_err,
                })
                break

            self.operation_state_store.update_nav_recovery_intent(intent_id, state="completed")
            resolved.append({
                "intent_id": intent_id,
                "gap_date": gap_date_str,
                "resolution": "completed_resumed_downstream",
            })

        return {
            "status": "blocked_by_open_intent" if blocked else "resolved",
            "resolved": resolved,
            "blocked": blocked,
        }

    def _verify_post_write_chain(
        self,
        *,
        repair_ctx: _RepairContext,
        downstream_targets: Sequence[Mapping[str, Any]],
        calendar: BusinessCalendarService,
        run_id: str,
        target_date: Optional[date] = None,
        expected_target_record_id: Optional[str] = None,
        expected_target_nav: Optional[NAVHistory] = None,
        expected_target_snapshot_digest: Optional[str] = None,
    ) -> Optional[str]:
        fresh = read_fresh_nav_rows(repair_ctx)
        working = [r.nav for r in fresh]
        by_id = {r.record_id: r for r in fresh}
        by_date = {r.nav.date: r for r in fresh}

        # Always verify target row readback even when downstream_targets is empty!
        if target_date is not None:
            t_row = by_date.get(target_date)
            if t_row is None:
                return f"target record missing on readback: {target_date.isoformat()}"
            if expected_target_record_id and str(t_row.record_id) != str(expected_target_record_id):
                return f"target record_id mismatch on readback for {target_date.isoformat()}"
            t_det = dict(t_row.nav.details or {})
            if t_det.get("snapshot_status") != "complete" or t_det.get("snapshot_persisted") is not True:
                return f"target snapshot not confirmed complete on readback: {target_date.isoformat()}"
            if expected_target_snapshot_digest and str(t_det.get("snapshot_digest") or "") != str(expected_target_snapshot_digest):
                return f"target snapshot_digest mismatch on readback: {target_date.isoformat()}"
            if expected_target_nav is not None:
                for check_f in (
                    "total_value",
                    "shares",
                    "nav",
                    "cash_flow",
                    "share_change",
                    "pnl",
                    "mtd_nav_change",
                    "ytd_nav_change",
                    "mtd_pnl",
                    "ytd_pnl",
                ):
                    if _norm_num(getattr(t_row.nav, check_f)) != _norm_num(getattr(expected_target_nav, check_f)):
                        return f"target field mismatch on readback: {target_date.isoformat()}.{check_f}"

        for dt in downstream_targets:
            rec_id = str(dt["record_id"])
            observed = by_id.get(rec_id)
            if observed is None:
                return f"downstream record missing on readback: {dt['date']}"
            try:
                candidate, dataset = recompute_derived_row(
                    context=repair_ctx,
                    observed=observed,
                    working_navs=working,
                    run_id=f"{run_id}:{dt['date']}",
                    calendar=calendar,
                )
            except Exception as exc:
                return f"downstream canonical verify failed on {dt['date']}: {exc}"
            ok_cf, err_cf = _verify_dataset_fingerprints(
                dataset,
                dt.get("expected_cash_flow_dataset") or {},
            )
            if not ok_cf:
                return f"downstream cash-flow verify failed on {dt['date']}: {err_cf}"
            for field in MAINTENANCE_FIELDS:
                if field == "details":
                    continue
                if getattr(candidate, field) != getattr(observed.nav, field):
                    return f"downstream field mismatch on {dt['date']}.{field}"
        return None

    def recover_single_gap(
        self,
        *,
        account: str,
        gap_date: date,
        run_id: str,
        calendar: BusinessCalendarService,
        now_utc: Optional[datetime] = None,
        outbound_now_utc: Optional[datetime] = None,
        dry_run: bool = True,
        confirm: bool = False,
        automatic: bool = False,
        allow_agent_supplement: bool = True,
        existing_verified_prices: Optional[Mapping[str, Mapping[str, Any]]] = None,
        explicit_fx_rates: Optional[Mapping[str, Any]] = None,
        on_intent_created: Optional[Callable[[str, str], None]] = None,
        after_target_hook: Optional[Callable[[Any], None]] = None,
        on_downstream_patched: Optional[Callable[[str, str], None]] = None,
        simulated_prior_navs: Optional[Sequence[NAVHistory]] = None,
    ) -> dict[str, Any]:
        """Recover one historical gap date ``gap_date`` with interior downstream recalculation."""
        day_str = gap_date.isoformat()
        repair_ctx = _RepairContext(account=account, storage=self.storage, portfolio=self.portfolio)

        # Idempotency & target-day protection check
        existing = self.storage.get_nav_on_date(account, gap_date)
        if existing is not None:
            finality = evaluate_nav_finality(dict(existing.details or {}), target_date=gap_date)
            if finality.eligible:
                return {
                    "success": True,
                    "status": "skipped_existing_final",
                    "account": account,
                    "date": day_str,
                    "record_id": existing.record_id,
                    "nav": existing.nav,
                }
            return {
                "success": False,
                "status": "existing_nav_not_final",
                "error_code": "existing_nav_not_final",
                "account": account,
                "date": day_str,
                "record_id": existing.record_id,
                "error": f"{day_str} 已存在非正式或手工记录（{finality.finality}），拒绝覆盖",
            }

        # Build verified 5-pillar historical valuation evidence (read-only; no writes yet)
        has_simulated_prior = bool(
            dry_run and simulated_prior_navs and any(n.date < gap_date for n in simulated_prior_navs)
        )
        built = self.evidence_builder.build(
            account=account,
            nav_date=gap_date,
            run_id=run_id,
            calendar=calendar,
            now_utc=now_utc,
            outbound_now_utc=outbound_now_utc,
            existing_verified_prices=existing_verified_prices,
            explicit_fx_rates=explicit_fx_rates,
            allow_agent_supplement=allow_agent_supplement,
            require_prior_nav=not has_simulated_prior,
        )
        if not built.success:
            if not dry_run:
                ledger_msg = built.error_message
                if built.error_code == "quote_source_conflict" and built.details:
                    try:
                        ledger_msg = f"{built.error_message or 'quote_source_conflict'} | details={json.dumps(built.details, ensure_ascii=False, sort_keys=True, default=str)}"
                    except Exception:
                        pass
                self._record_ledger(
                    run_id=run_id,
                    account=account,
                    nav_date=day_str,
                    trigger_source="auto_recovery" if automatic else "manual_recovery",
                    status="failed",
                    error_code=built.error_code or built.status,
                    error_message=ledger_msg,
                )
            return {
                "success": False,
                "status": built.status,
                "error_code": built.error_code or built.status,
                "account": account,
                "date": day_str,
                "error": built.error_message,
                "details": built.details,
            }

        # Memory pre-simulation for target D AND all contiguous downstream rows in the same lifecycle segment
        fresh_rows = read_fresh_nav_rows(repair_ctx)
        pre_existing_by_date: dict[date, NAVHistory] = {r.nav.date: r.nav for r in fresh_rows}
        if dry_run and simulated_prior_navs:
            for sim_nav in simulated_prior_navs:
                pre_existing_by_date[sim_nav.date] = sim_nav.model_copy(deep=True)
        pre_existing_navs = sorted(pre_existing_by_date.values(), key=lambda n: n.date)
        known_dates = set(pre_existing_by_date.keys()) | {gap_date}
        downstream_rows, downstream_deferred_by_later_gap = _contiguous_downstream_prefix(
            fresh_rows,
            gap_date,
            calendar,
            known_dates,
        )

        # Check manual downstream rows for manual derived-field overrides BEFORE any write!
        for d_row in downstream_rows:
            if _is_manual_derived_override(
                context=repair_ctx,
                observed=d_row,
                pre_existing_navs=pre_existing_navs,
                run_id=run_id,
                calendar=calendar,
            ):
                return {
                    "success": False,
                    "status": "downstream_manual_override_conflict",
                    "error_code": "downstream_manual_override_conflict",
                    "account": account,
                    "date": day_str,
                    "conflict_date": d_row.nav.date.isoformat(),
                    "error": f"下游日期 {d_row.nav.date.isoformat()} 存在手工覆写份额或净值，已停止补算且未写入",
                }

        valuation_ref = str((built.prepared_evidence or {}).get("valuation_ref") or built.reused_valuation_ref or "")
        artifact = dict((built.prepared_evidence or {}).get("artifact") or {})
        write_context = NavWriteContext(
            status="final",
            writer="daily-nav-job",
            write_reason="historical_gap_recovery",
            nav_date=gap_date,
            run_id=run_id,
            provenance={
                "mode": "valuation_evidence_replay",
                "preparation": artifact.get("preparation") or "historical_gap_recovery",
                "valuation_ref": valuation_ref,
                "valuation_digest": artifact.get("valuation_digest"),
                "holdings_digest": artifact.get("holdings_digest"),
                "target_period_evidence": artifact.get("target_period_evidence"),
            },
        )
        target_nav_record = self.portfolio.record_nav(
            account,
            valuation=built.normalized_valuation.to_portfolio_valuation(),
            normalized_valuation=built.normalized_valuation,
            nav_date=gap_date,
            persist=False,
            overwrite_existing=False,
            dry_run=True,
            run_id=run_id,
            cash_flow_dataset=built.cash_flow_dataset,
            nav_write_context=write_context,
            nav_history_snapshot=tuple(pre_existing_navs) if (dry_run and simulated_prior_navs) else None,
        )

        plan = self.portfolio.snapshot_service.plan_exact_set(
            account=account,
            as_of=day_str,
            normalized_valuation=built.normalized_valuation,
        )

        working_navs = sorted(
            [*[n.model_copy(deep=True) for n in pre_existing_navs], target_nav_record.model_copy(deep=True)],
            key=lambda n: n.date,
        )
        downstream_specs: list[dict[str, Any]] = []
        for d_row in downstream_rows:
            d_str = d_row.nav.date.isoformat()
            try:
                candidate, d_dataset = recompute_derived_row(
                    context=repair_ctx,
                    observed=d_row,
                    working_navs=working_navs,
                    run_id=f"{run_id}:downstream:{d_str}",
                    calendar=calendar,
                )
                validate_protected_evidence_preservation(
                    d_row.nav.details,
                    candidate.details,
                    require_known_baseline=True,
                )
            except Exception as exc:
                return {
                    "success": False,
                    "status": "downstream_simulation_failed",
                    "error_code": "downstream_simulation_failed",
                    "account": account,
                    "date": day_str,
                    "conflict_date": d_str,
                    "error": f"下游日期 {d_str} 预演失败: {exc}",
                }
            desired_states = maintenance_target_states(d_row, candidate)
            orig_states = state_subset(d_row, MAINTENANCE_FIELDS)
            base_states = state_subset(d_row, BASE_FIELDS)
            changed_target = {
                k: v.envelope()
                for k, v in desired_states.items()
                if orig_states.get(k, FieldState.missing()) != v
            }
            downstream_specs.append({
                "record_id": d_row.record_id,
                "date": d_str,
                "base_fields": {k: v.envelope() for k, v in base_states.items()},
                "original_maintenance_fields": {k: v.envelope() for k, v in orig_states.items()},
                "target_fields": changed_target,
                "expected_cash_flow_dataset": _dataset_fingerprints(d_dataset),
                "protected_evidence_digest": _protected_evidence_digest(d_row.nav.details),
                "preview_nav": candidate.nav,
                "preview_shares": candidate.shares,
            })
            working_navs = [
                candidate.model_copy(deep=True) if n.record_id == d_row.record_id else n
                for n in working_navs
            ]

        # Dry-run or unconfirmed preview -> ZERO writes!
        if dry_run or not confirm:
            return {
                "success": True,
                "status": "dry_run",
                "account": account,
                "date": day_str,
                "nav": target_nav_record.nav,
                "shares": target_nav_record.shares,
                "total_value": target_nav_record.total_value,
                "downstream_count": len(downstream_specs),
                "downstream_dates": [d["date"] for d in downstream_specs],
                "downstream_deferred_by_later_gap": downstream_deferred_by_later_gap,
                "valuation_ref": valuation_ref,
                "dry_run": True,
                "_simulated_nav_records": [
                    target_nav_record,
                    *[n for n in working_navs if n.date in {d.nav.date for d in downstream_rows}],
                ],
            }

        # Fine-grained authorization check immediately BEFORE creating intent / writing!
        if automatic and not self._check_authorized(account, automatic=True):
            return {
                "success": False,
                "status": "stopped_authorization_revoked",
                "error_code": "auto_recovery_disabled",
                "account": account,
                "date": day_str,
                "error": "账户历史自动补算授权已关闭，已停止启动新恢复意图",
            }

        # Finding 07: Enforce canonical NavRecordService valuation reliability & official quality gate
        # BEFORE creating any write-ahead intent or committing to SQLite/Feishu!
        from src.app.quality.evidence import valuation_quality_evidence
        from src.app.quality.policy import assert_official_nav_write_allowed

        canonical_val = built.normalized_valuation.to_portfolio_valuation()
        try:
            nav_rec_svc = getattr(self.portfolio, "nav_record_service", None)
            if nav_rec_svc is not None and callable(getattr(nav_rec_svc, "_assert_valuation_reliable_for_write", None)):
                nav_rec_svc._assert_valuation_reliable_for_write(canonical_val)
            assert_official_nav_write_allowed(
                account=account,
                valuation_quality=valuation_quality_evidence(canonical_val),
                historical_evidence_replay=True,
            )
        except Exception as exc:
            self._record_ledger(
                run_id=run_id,
                account=account,
                nav_date=day_str,
                trigger_source="auto_recovery" if automatic else "manual_recovery",
                status="failed",
                error_code="valuation_quality_blocked",
                error_message=str(exc),
                valuation_ref=valuation_ref or None,
            )
            return {
                "success": False,
                "status": "valuation_quality_blocked",
                "error_code": "valuation_quality_blocked",
                "account": account,
                "date": day_str,
                "error": str(exc),
            }

        # Save immutable valuation evidence to disk now that write is authorized
        if built.reused_valuation_ref is None and built.prepared_evidence is not None:
            self.evidence_builder.valuation_evidence_store.save(built.prepared_evidence)

        target_nav_digest = _nav_content_digest(target_nav_record)
        target_snapshot_digest = plan.row_digest
        dep_evidence = maintenance_dependency_evidence(
            [r for r in fresh_rows if r.nav.date < gap_date],
            target_dates=[gap_date],
        )
        intent_plan = {
            "account": account,
            "gap_date": day_str,
            "valuation_ref": valuation_ref,
            "target_cash_flow_dataset": _dataset_fingerprints(built.cash_flow_dataset),
            "dependency_evidence": dep_evidence,
            "downstream_targets": downstream_specs,
        }
        plan_digest = digest_payload(intent_plan)
        intent_id = f"nav-gap:{account}:{day_str}:{uuid4().hex[:10]}"

        # Persist write-ahead intent BEFORE any business DB mutation
        self.operation_state_store.create_nav_recovery_intent(
            intent_id=intent_id,
            account=account,
            gap_date=day_str,
            plan_digest=plan_digest,
            valuation_ref=valuation_ref,
            target_nav_digest=target_nav_digest,
            target_snapshot_digest=target_snapshot_digest,
            plan=intent_plan,
            state="planned",
        )
        if callable(on_intent_created):
            on_intent_created(intent_id, day_str)

        # Finding 07: Re-verify prior dependencies, target cash-flow & FX confirmation fingerprints,
        # AND every downstream cash-flow/FX fingerprint immediately BEFORE committing (catches drift
        # between preview/intent-creation and commit even when downstream_specs is empty!).
        live_rows_pre_commit = read_fresh_nav_rows(repair_ctx)
        live_dep_pre_commit = maintenance_dependency_evidence(
            [r for r in live_rows_pre_commit if r.nav.date < gap_date],
            target_dates=[gap_date],
        )
        if live_dep_pre_commit != dep_evidence:
            self.operation_state_store.update_nav_recovery_intent(
                intent_id,
                state="aborted_target_not_committed",
                error_code="pre_commit_prior_dependency_drifted",
                error_message=f"{day_str} 提交前前序净值依赖已变化，已安全中止且未写入",
            )
            return {
                "success": False,
                "status": "pre_commit_prior_dependency_drifted",
                "error_code": "pre_commit_prior_dependency_drifted",
                "account": account,
                "date": day_str,
                "intent_id": intent_id,
                "error": f"{day_str} 提交前前序净值依赖已变化，已中止且未写入",
            }
        live_target_ds = self.portfolio.build_cash_flow_dataset(
            account=account,
            nav_date=gap_date,
            run_id=f"{run_id}:pre-commit-cf-check",
            calendar=calendar,
        )
        ok_pre_cf, err_pre_cf = _verify_dataset_fingerprints(
            live_target_ds,
            intent_plan["target_cash_flow_dataset"],
        )
        if not ok_pre_cf:
            self.operation_state_store.update_nav_recovery_intent(
                intent_id,
                state="aborted_target_not_committed",
                error_code="pre_commit_cash_flow_or_fx_drifted",
                error_message=f"{day_str} {err_pre_cf}",
            )
            return {
                "success": False,
                "status": "pre_commit_cash_flow_or_fx_drifted",
                "error_code": "pre_commit_cash_flow_or_fx_drifted",
                "account": account,
                "date": day_str,
                "intent_id": intent_id,
                "error": f"{day_str} 提交前目标日现金流或汇率确认指纹已漂移，已中止且未写入",
            }
        for dt in downstream_specs:
            dt_date = date.fromisoformat(str(dt["date"]))
            live_dt_ds = self.portfolio.build_cash_flow_dataset(
                account=account,
                nav_date=dt_date,
                run_id=f"{run_id}:pre-commit-dt-cf:{dt['date']}",
                calendar=calendar,
            )
            ok_dt_cf, err_dt_cf = _verify_dataset_fingerprints(
                live_dt_ds,
                dt.get("expected_cash_flow_dataset") or {},
            )
            if not ok_dt_cf:
                self.operation_state_store.update_nav_recovery_intent(
                    intent_id,
                    state="aborted_target_not_committed",
                    error_code="pre_commit_downstream_cash_flow_drifted",
                    error_message=f"{dt['date']} {err_dt_cf}",
                )
                return {
                    "success": False,
                    "status": "pre_commit_downstream_cash_flow_drifted",
                    "error_code": "pre_commit_downstream_cash_flow_drifted",
                    "account": account,
                    "date": day_str,
                    "intent_id": intent_id,
                    "error": f"下游日期 {dt['date']} 提交前现金流或汇率确认指纹已漂移，已中止且未写入",
                }

        self.operation_state_store.update_nav_recovery_intent(intent_id, state="applying")

        authority = SnapshotWriteAuthority(
            account=account,
            as_of=day_str,
            run_id=run_id,
            issuer="daily-nav-job",
            overwrite_existing=False,
            confirmed=True,
            target_digest=plan.target_digest,
        )

        class _AuthorizationRevokedMidWrite(Exception):
            pass

        # Persist target D + holdings_snapshot(D) + downstream rows
        atomic_supported = (
            getattr(self.storage, "supports_atomic_nav_snapshot", False) is True
            and callable(getattr(self.storage, "persist_nav_snapshot_and_downstream_atomic", None))
        )
        try:
            if atomic_supported:
                bound = self.portfolio.snapshot_service.bind_authority(
                    authority=authority,
                    plan=plan,
                    dry_run=False,
                )
                complete_evidence = self.portfolio.snapshot_service.evidence(
                    normalized_valuation=built.normalized_valuation,
                    plan=plan,
                    authority=bound,
                    status="complete",
                )
                complete_details = {
                    **dict(target_nav_record.details or {}),
                    "snapshot_evidence": complete_evidence,
                    "snapshot_persisted": True,
                    "snapshot_status": "complete",
                    "snapshot_digest": plan.row_digest,
                    "snapshot_plan_digest": plan.plan_digest,
                }
                nav_preview = self.storage.preview_nav_write(target_nav_record, overwrite_existing=False)
                expected_baseline = nav_preview.get("nav_baseline")
                atomic_res = self.storage.persist_nav_snapshot_and_downstream_atomic(
                    nav_record=target_nav_record,
                    complete_details=complete_details,
                    plan=plan,
                    authority=bound,
                    expected_nav_baseline=expected_baseline,
                    downstream_patches=downstream_specs,
                    overwrite_existing=False,
                    acquire_locks=True,
                    after_target_hook=after_target_hook,
                )
                target_nav_record.record_id = atomic_res["nav_record_id"]
                target_nav_record.details = complete_details
                write_local = getattr(self.portfolio.snapshot_service, "_write_local_snapshot", None)
                if callable(write_local):
                    write_local(account=account, as_of=day_str, snapshots=list(plan.desired))
            else:
                # Non-atomic backend (e.g. Feishu): persist D + snapshot via canonical record_nav,
                # verify D complete, then CAS-patch each downstream row sequentially.
                written = self.portfolio.record_nav(
                    account,
                    valuation=built.normalized_valuation.to_portfolio_valuation(),
                    normalized_valuation=built.normalized_valuation,
                    nav_date=gap_date,
                    persist=True,
                    overwrite_existing=False,
                    dry_run=False,
                    run_id=run_id,
                    cash_flow_dataset=built.cash_flow_dataset,
                    nav_write_context=write_context,
                    snapshot_write_authority=authority,
                )
                target_nav_record = written
                if callable(after_target_hook):
                    after_target_hook(written)
                # Verify D is complete before touching downstream
                readback_d = self.storage.get_nav_on_date(account, gap_date)
                if (
                    readback_d is None
                    or (readback_d.details or {}).get("snapshot_status") != "complete"
                    or (readback_d.details or {}).get("snapshot_persisted") is not True
                ):
                    raise RuntimeError("target NAV snapshot not confirmed complete before downstream patch")
                for dt in downstream_specs:
                    # Finding 12: Re-check authorization before EVERY non-atomic downstream patch!
                    if automatic and not self._check_authorized(account, automatic=True):
                        raise _AuthorizationRevokedMidWrite("auto_recovery_disabled_mid_downstream_patch")
                    rec_id = str(dt["record_id"])
                    dt_day = str(dt["date"])
                    if not dt.get("target_fields"):
                        continue
                    live_row = {r.record_id: r for r in read_fresh_nav_rows(repair_ctx)}.get(rec_id)
                    if (
                        live_row is None
                        or not _row_matches_envelopes(live_row, dt["base_fields"])
                        or not _row_matches_envelopes(live_row, dt["original_maintenance_fields"])
                    ):
                        raise RuntimeError(f"downstream CAS conflict on {dt_day}")
                    if "details" in dt["target_fields"]:
                        incoming_det = FieldState.from_envelope(dt["target_fields"]["details"]).value
                        validate_protected_evidence_preservation(
                            live_row.nav.details,
                            incoming_det,
                            require_known_baseline=True,
                        )
                    self.storage.patch_nav_maintenance_fields(rec_id, dt["target_fields"], dry_run=False)
                    rb = {r.record_id: r for r in read_fresh_nav_rows(repair_ctx)}.get(rec_id)
                    if rb is None or not _row_matches_envelopes(rb, dt["target_fields"]):
                        raise RuntimeError(f"downstream readback mismatch on {dt_day}")
                    if callable(on_downstream_patched):
                        on_downstream_patched(rec_id, dt_day)
        except _AuthorizationRevokedMidWrite as exc:
            # Leave intent open in 'applying' state so re-enabling later can cleanly resume remaining rows!
            self._record_ledger(
                run_id=run_id,
                account=account,
                nav_date=day_str,
                trigger_source="auto_recovery" if automatic else "manual_recovery",
                status="stopped_authorization_revoked",
                error_code="auto_recovery_disabled",
                error_message=str(exc),
                valuation_ref=valuation_ref,
            )
            return {
                "success": False,
                "status": "stopped_authorization_revoked",
                "error_code": "auto_recovery_disabled",
                "account": account,
                "date": day_str,
                "intent_id": intent_id,
                "error": "账户历史自动补算授权已关闭，已停止后续非原子下游修补",
            }
        except Exception as exc:
            # Leave intent open in 'applying' state so restart/recovery inspects actual DB state!
            self._record_ledger(
                run_id=run_id,
                account=account,
                nav_date=day_str,
                trigger_source="auto_recovery" if automatic else "manual_recovery",
                status="failed",
                error_code=type(exc).__name__,
                error_message=str(exc),
                valuation_ref=valuation_ref,
            )
            return {
                "success": False,
                "status": "recovery_write_interrupted",
                "error_code": type(exc).__name__,
                "account": account,
                "date": day_str,
                "intent_id": intent_id,
                "error": str(exc),
            }

        # Post-write full-chain readback verification before closing intent
        verify_err = self._verify_post_write_chain(
            repair_ctx=repair_ctx,
            downstream_targets=downstream_specs,
            calendar=calendar,
            run_id=f"{run_id}:verify",
            target_date=gap_date,
            expected_target_record_id=target_nav_record.record_id,
            expected_target_nav=target_nav_record,
            expected_target_snapshot_digest=target_snapshot_digest,
        )
        if verify_err is not None:
            self.operation_state_store.update_nav_recovery_intent(
                intent_id,
                state="conflict_blocked",
                error_code="post_write_verification_failed",
                error_message=verify_err,
            )
            return {
                "success": False,
                "status": "conflict_blocked",
                "error_code": "post_write_verification_failed",
                "account": account,
                "date": day_str,
                "intent_id": intent_id,
                "error": verify_err,
            }

        self.operation_state_store.update_nav_recovery_intent(intent_id, state="completed")
        self._record_ledger(
            run_id=run_id,
            account=account,
            nav_date=day_str,
            trigger_source="auto_recovery" if automatic else "manual_recovery",
            status="recovered",
            valuation_ref=valuation_ref,
        )
        return {
            "success": True,
            "status": "recovered",
            "account": account,
            "date": day_str,
            "record_id": target_nav_record.record_id,
            "nav": target_nav_record.nav,
            "shares": target_nav_record.shares,
            "total_value": target_nav_record.total_value,
            "downstream_count": len(downstream_specs),
            "downstream_dates": [d["date"] for d in downstream_specs],
            "downstream_deferred_by_later_gap": downstream_deferred_by_later_gap,
            "intent_id": intent_id,
            "valuation_ref": valuation_ref,
        }

    def recover_account(
        self,
        *,
        account: str,
        run_id: Optional[str] = None,
        run_date: Optional[date] = None,
        now_utc: Optional[datetime] = None,
        outbound_now_utc: Optional[datetime] = None,
        calendar: Optional[BusinessCalendarService] = None,
        dry_run: bool = True,
        confirm: bool = False,
        automatic: bool = False,
        allow_agent_supplement: bool = True,
        target_dates: Optional[Sequence[date]] = None,
        before_date: Optional[date] = None,
        max_days_per_batch: Optional[int] = None,
        max_batches: Optional[int] = None,
        on_batch_complete: Optional[Callable[[int, list[dict[str, Any]]], None]] = None,
        on_gap_complete: Optional[Callable[[str, dict[str, Any]], None]] = None,
        on_intent_created: Optional[Callable[[str, str], None]] = None,
        after_target_hook: Optional[Callable[[Any], None]] = None,
        on_downstream_patched: Optional[Callable[[str, str], None]] = None,
        simulated_prior_navs: Optional[Sequence[NAVHistory]] = None,
    ) -> dict[str, Any]:
        """Recover all chronological recoverable gaps for ``account``, automatically continuing across
        batches when authorized, stopping cleanly on block or authorization revocation."""
        from src.run_id import new_run_id

        resolved_run_id = run_id or new_run_id("nav-gap-recovery", account)
        effective_run_date = run_date or self.run_date_factory()
        effective_now = now_utc or self.now_utc_factory()
        effective_outbound_now = (
            outbound_now_utc
            if outbound_now_utc is not None
            else (
                self.now_utc_factory()
                if (dry_run and (now_utc is not None or run_date is not None))
                else None
            )
        )
        op_calendar = self._calendar(calendar)
        batch_limit = max(1, int(max_days_per_batch or self.max_days_per_batch))

        # Check authorization upfront for automatic runs (strictly ZERO writes if disabled!)
        if automatic and not self._check_authorized(account, automatic=True):
            coverage = self.coverage_service.audit_account_readonly(
                account,
                run_date=effective_run_date,
                now_utc=effective_now,
                calendar=op_calendar,
            )
            return {
                "success": True,
                "status": "skipped_auto_recovery_disabled",
                "account": account,
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "auto_recovery_enabled": False,
                "recovered_dates": [],
                "items": [],
                "batches_executed": 0,
                "coverage": coverage,
            }

        # Step 1: Resolve open write-ahead intents FIRST
        intent_res = self.resolve_open_intents(
            account=account,
            run_id=resolved_run_id,
            calendar=op_calendar,
            dry_run=dry_run,
            confirm=confirm,
            automatic=automatic,
            on_downstream_patched=on_downstream_patched,
        )
        if intent_res["status"] == "blocked_by_open_intent":
            return {
                "success": False,
                "status": "blocked_by_open_intent",
                "account": account,
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "intent_resolution": intent_res,
                "recovered_dates": [],
                "items": [],
                "batches_executed": 0,
            }

        # If open intent was aborted and authorization was revoked in the meantime, stop cleanly!
        if automatic and not self._check_authorized(account, automatic=True):
            return {
                "success": True,
                "status": "stopped_authorization_revoked",
                "account": account,
                "run_id": resolved_run_id,
                "dry_run": dry_run,
                "intent_resolution": intent_res,
                "recovered_dates": [],
                "items": [],
                "batches_executed": 0,
            }

        all_items: list[dict[str, Any]] = []
        recovered_dates: list[str] = []
        batches_executed = 0
        final_status = "healthy"
        blocked_item: Optional[dict[str, Any]] = None

        while True:
            if max_batches is not None and batches_executed >= max_batches:
                final_status = "batch_limit_reached"
                break

            # Re-read authoritative local policy before EVERY batch
            if automatic and not self._check_authorized(account, automatic=True):
                final_status = "stopped_authorization_revoked"
                break

            # Finding 04 & 18: ALWAYS compute active-segment coverage & earliest contiguous recoverable
            # prefix FIRST — even when explicit target_dates are supplied!
            coverage = self.coverage_service.audit_account_readonly(
                account,
                run_date=effective_run_date,
                now_utc=effective_now,
                calendar=op_calendar,
            )
            all_active_issues = list(
                coverage.get("active_segment_issues")
                if "active_segment_issues" in coverage
                else (coverage.get("issues") or ())
            )
            if not all_active_issues:
                if target_dates is not None:
                    unrecovered_req = [
                        d for d in sorted(target_dates)
                        if d.isoformat() not in set(recovered_dates)
                    ]
                    if unrecovered_req:
                        # Explicit target_date has no active-segment recoverable gap (e.g. closed market / Saturday / out of lifecycle / future)
                        final_status = "ineligible_target_date"
                        blocked_item = {
                            "date": unrecovered_req[0].isoformat(),
                            "status": "ineligible_target_date",
                            "error_code": "ineligible_target_date",
                            "error": f"{unrecovered_req[0].isoformat()} 非有效可补算交易日（可能为休市日、未到期、已有正式记录或不在当前生命周期）",
                        }
                        break
                final_status = "recovered" if recovered_dates else "healthy"
                break

            oldest = all_active_issues[0]
            if oldest.get("status") not in {"missed", "failed"}:
                final_status = f"blocked_{oldest.get('status')}"
                blocked_item = oldest
                break

            contiguous_prefix: list[date] = []
            for issue in all_active_issues:
                if issue.get("status") in {"missed", "failed"}:
                    cand_d = date.fromisoformat(str(issue["date"]))
                    if before_date is not None and cand_d >= before_date:
                        break
                    contiguous_prefix.append(cand_d)
                else:
                    break

            if target_dates is not None:
                req_sorted = sorted(
                    d for d in set(target_dates) if d.isoformat() not in set(recovered_dates)
                )
                if not req_sorted:
                    final_status = "recovered" if recovered_dates else "healthy"
                    break
                # Every requested date must lie inside the earliest contiguous prefix with NO skipped earlier gaps!
                prefix_set = set(contiguous_prefix)
                invalid_req = [d for d in req_sorted if d not in prefix_set]
                if invalid_req:
                    final_status = "blocked_out_of_order_or_ineligible"
                    blocked_item = {
                        "date": invalid_req[0].isoformat(),
                        "status": "blocked_out_of_order_or_ineligible",
                        "error_code": "blocked_out_of_order_or_ineligible",
                        "earliest_recoverable_date": contiguous_prefix[0].isoformat(),
                        "error": (
                            f"{invalid_req[0].isoformat()} 不在最早连续可恢复交易日区间内"
                            f"（最早未补日期 {contiguous_prefix[0].isoformat()}），禁止跳日或补算休市/阻断后日期"
                        ),
                    }
                    break
                # Also reject skipping an earlier missed date inside contiguous_prefix
                earliest_idx = contiguous_prefix.index(req_sorted[0])
                if earliest_idx > 0:
                    earlier_gap = contiguous_prefix[0].isoformat()
                    final_status = "blocked_by_prior_gap"
                    blocked_item = {
                        "date": req_sorted[0].isoformat(),
                        "status": "blocked_by_prior_gap",
                        "error_code": "blocked_by_prior_gap",
                        "upstream_gap_date": earlier_gap,
                        "error": f"存在更早未补缺日 {earlier_gap}，禁止跳日直接补算 {req_sorted[0].isoformat()}",
                    }
                    break
                # Ensure requested dates are contiguous from index 0
                expected_slice = contiguous_prefix[: len(req_sorted)]
                if req_sorted != expected_slice:
                    final_status = "blocked_by_prior_gap"
                    blocked_item = {
                        "date": req_sorted[0].isoformat(),
                        "status": "blocked_by_prior_gap",
                        "error_code": "blocked_by_prior_gap",
                        "error": "指定补算日期存在跳日缺口，须按交易日严格连续顺序补算",
                    }
                    break
                remaining = req_sorted
            else:
                remaining = contiguous_prefix

            if not remaining:
                final_status = "recovered" if recovered_dates else "healthy"
                break

            batch_slice = remaining[:batch_limit]
            batch_items: list[dict[str, Any]] = []
            stopped_in_batch = False
            batches_executed += 1
            simulated_navs_in_batch: list[NAVHistory] = []

            for gap_d in batch_slice:
                # Re-check authorization before EVERY new gap intent inside the batch
                if automatic and not self._check_authorized(account, automatic=True):
                    final_status = "stopped_authorization_revoked"
                    stopped_in_batch = True
                    break

                item_res = self.recover_single_gap(
                    account=account,
                    gap_date=gap_d,
                    run_id=f"{resolved_run_id}:b{batches_executed}:{gap_d.isoformat()}",
                    calendar=op_calendar,
                    now_utc=effective_now,
                    outbound_now_utc=effective_outbound_now,
                    dry_run=dry_run,
                    confirm=confirm,
                    automatic=automatic,
                    allow_agent_supplement=allow_agent_supplement,
                    on_intent_created=on_intent_created,
                    after_target_hook=after_target_hook,
                    on_downstream_patched=on_downstream_patched,
                    simulated_prior_navs=simulated_navs_in_batch if dry_run else None,
                )
                sim_recs = item_res.pop("_simulated_nav_records", None)
                if dry_run and isinstance(sim_recs, list):
                    by_d = {n.date: n for n in simulated_navs_in_batch}
                    for rec in sim_recs:
                        if isinstance(rec, NAVHistory):
                            by_d[rec.date] = rec
                    simulated_navs_in_batch = sorted(by_d.values(), key=lambda n: n.date)
                batch_items.append(item_res)
                all_items.append(item_res)
                if callable(on_gap_complete):
                    on_gap_complete(gap_d.isoformat(), item_res)

                if not item_res.get("success"):
                    final_status = str(item_res.get("status") or "blocked")
                    blocked_item = item_res
                    stopped_in_batch = True
                    break

                if item_res.get("status") in {"recovered", "dry_run", "skipped_existing_final"}:
                    recovered_dates.append(gap_d.isoformat())

            if callable(on_batch_complete):
                on_batch_complete(batches_executed, batch_items)

            if stopped_in_batch:
                break
            # In dry_run mode, only preview one batch (since DB wasn't mutated, remaining wouldn't shrink)
            if dry_run:
                final_status = "dry_run"
                break

        # Refresh coverage cache only on real write runs (never on dry-run!)
        if not dry_run and confirm and self.operation_state_store is not None:
            coverage_after = self.coverage_service.refresh_account_coverage(
                account,
                run_date=effective_run_date,
                now_utc=effective_now,
                calendar=op_calendar,
            )
        else:
            coverage_after = self.coverage_service.audit_account_readonly(
                account,
                run_date=effective_run_date,
                now_utc=effective_now,
                calendar=op_calendar,
            )

        ok = final_status in {"healthy", "recovered", "dry_run", "stopped_authorization_revoked"}
        return {
            "success": ok,
            "status": final_status,
            "account": account,
            "run_id": resolved_run_id,
            "dry_run": dry_run,
            "batches_executed": batches_executed,
            "recovered_dates": recovered_dates,
            "items": all_items,
            "intent_resolution": intent_res,
            **({"blocked": blocked_item} if blocked_item is not None else {}),
            "coverage": coverage_after,
        }
