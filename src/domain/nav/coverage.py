"""Pure domain evaluation of per-account daily NAV coverage, lifecycle segments, and gap reasons.

Zero I/O: callers pass already-fetched NAV rows, holdings/cash-flow metadata,
ledger runs, open recovery intents, and an operation-scoped calendar.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import re
from typing import Any, Mapping, Optional, Sequence

from src.domain.nav.exchange_calendar import (
    CalendarUnavailableError,
    evaluate_account_markets_closed,
    prefetch_calendar_newest_first,
)
from src.domain.nav_finality_contract import finality_validation_reason


def _check_finality(details: Optional[Mapping[str, Any]], *, target_date: Any) -> tuple[bool, str]:
    raw = (details or {}).get("finality") if isinstance(details, Mapping) else None
    reason = finality_validation_reason(raw, target_date=target_date, expected_status="final")
    if reason is not None:
        return False, reason
    snapshot_status = (details or {}).get("snapshot_status") if isinstance(details, Mapping) else None
    if (isinstance(details, Mapping) and details.get("snapshot_persisted") is False) or (
        snapshot_status is not None and snapshot_status != "complete"
    ):
        return False, "snapshot_incomplete"
    return True, "eligible_final"


# User-facing concise Chinese labels (strictly no parentheses or technical jargon per DESIGN.md §5).
STATUS_LABELS: dict[str, str] = {
    "final": "已定稿",
    "lifecycle_anchor": "生命周期锚点",
    "not_due": "尚未到期",
    "closed_market": "全市场休市",
    "missed": "漏算",
    "failed": "计算失败",
    "non_final": "非正式记录",
    "calendar_unknown": "交易日历未核实",
    "pending_recovery_intent": "恢复待完成",
}


@dataclass(frozen=True)
class LifecycleSegment:
    start_date: date
    end_date: Optional[date]
    start_kind: str  # "initial" | "legacy_start_anchor"
    closed: bool


_STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_optional_coverage_start_date(value: Any) -> Optional[date]:
    """Strictly parse an optional coverage_start_date (None, date, or canonical YYYY-MM-DD)."""
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not _STRICT_ISO_DATE_RE.fullmatch(value):
        raise ValueError(f"coverage_start_date must be a strict YYYY-MM-DD date, got {value!r}")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError(f"coverage_start_date is not canonical YYYY-MM-DD: {value!r}")
    return parsed


def _coerce_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _finality_status(details: Mapping[str, Any]) -> str:
    raw = details.get("finality")
    if isinstance(raw, Mapping):
        return str(raw.get("status") or "").strip().lower()
    return ""


def compute_lifecycle_segments(
    nav_rows: Sequence[Mapping[str, Any]],
) -> list[LifecycleSegment]:
    """Split an account's NAV history into ordered active segments bounded by initial/closed."""
    if not nav_rows:
        return []
    ordered = sorted(nav_rows, key=lambda r: _coerce_date(r["date"]))
    segments: list[LifecycleSegment] = []
    current_start: Optional[date] = None
    current_start_kind = "legacy_start_anchor"

    for row in ordered:
        day = _coerce_date(row["date"])
        status = _finality_status(row.get("details") or {})
        if status == "initial":
            if current_start is not None:
                segments.append(
                    LifecycleSegment(
                        start_date=current_start,
                        end_date=day - timedelta(days=1),
                        start_kind=current_start_kind,
                        closed=True,
                    )
                )
            current_start = day
            current_start_kind = "initial"
        elif status == "closed":
            if current_start is None:
                current_start = day
                current_start_kind = "legacy_start_anchor"
            segments.append(
                LifecycleSegment(
                    start_date=current_start,
                    end_date=day,
                    start_kind=current_start_kind,
                    closed=True,
                )
            )
            current_start = None
        else:
            if current_start is None:
                current_start = day
                current_start_kind = "legacy_start_anchor"

    if current_start is not None:
        segments.append(
            LifecycleSegment(
                start_date=current_start,
                end_date=None,
                start_kind=current_start_kind,
                closed=False,
            )
        )
    return segments


def _suggestion_for_issue(
    *,
    account: str,
    day_str: str,
    status: str,
    reason_code: str,
    auto_recovery_enabled: bool,
    has_valuation_ref: bool = False,
) -> tuple[str, str]:
    """Return ``(reason_label, action_suggestion)`` in plain Chinese without jargon/parentheses."""
    if status == "pending_recovery_intent":
        return (
            "上次历史补算尚未完成",
            f"请先核对 {day_str} 及后续日期记录并执行恢复复核命令完成收尾。",
        )
    if reason_code == "not_due_market_open":
        return (
            "目标交易日相关市场尚未收盘",
            "请等待相关市场收盘后再执行结算。",
        )
    if status == "calendar_unknown":
        return (
            "交易日历超出已核实范围或暂不可用",
            "请核实交易日历来源或等待日历恢复后再重新检查，系统不会猜测休市。",
        )
    if status == "non_final":
        if reason_code == "duplicate_nav_rows":
            return (
                "当日存在重复净值记录",
                f"请先清理 {day_str} 的重复净值记录，再继续后续结算。",
            )
        if reason_code == "recovery_required":
            return (
                "当日持仓快照未完整保存",
                f"请先完成 {day_str} 的持仓快照恢复，再继续结算。",
            )
        return (
            "当日已有手工或非正式净值记录",
            f"系统不会自动覆盖 {day_str} 的非正式记录，请先核实或修正该日记录。",
        )
    if status == "failed":
        if reason_code == "blocked_by_prior_gap":
            if has_valuation_ref:
                return (
                    "受更早未解决缺日阻断",
                    "请先补齐更早的缺失日期，当日已保存估值证据随后可按序正式入账。",
                )
            return (
                "受更早未解决缺日阻断",
                f"请先补齐更早的缺失日期，再核实 {day_str} 的持仓与行情材料按序补算。",
            )
        if reason_code in {
            "missing_holdings_evidence",
            "unreconstructible_holdings_change",
            "missing_trade_funding_settlement",
            "missing_base_snapshot",
            "incomplete_window_coverage",
            "holdings_evidence_reconciliation_mismatch",
            "holdings_evidence_conflict",
            "invalid_funding_settlement_target",
        }:
            return (
                "缺少当日完整持仓证明或持仓证明存在冲突",
                f"请提交或核对账户 {account} 覆盖 {day_str} 全部券商的持仓快照或完整变动材料后再补算。",
            )
        if reason_code in {
            "missing_historical_quotes",
            "missing_historical_price",
            "insufficient_independent_sources",
            "agent_supplement_unconfigured",
            "option_close_unavailable",
        }:
            return (
                "缺少当日历史收盘价或补证来源未配置",
                f"请补充 {day_str} 缺失标的的历史不复权收盘价来源或配置联网补证后再补算。",
            )
        if reason_code == "quote_source_conflict":
            return (
                "多个行情来源收盘价存在冲突",
                f"请核对 {day_str} 冲突标的的官方收盘价并确认唯一正确来源后再补算。",
            )
        if reason_code in {
            "missing_historical_fx",
            "fx_unavailable",
            "archived_evidence_fx_confirmation_drifted",
        }:
            return (
                "缺少所需币种历史汇率或汇率确认证据已变化",
                f"请补齐或核实 {day_str} 的历史汇率与现金流确认证据后再补算。",
            )
        if reason_code in {
            "futu_sync_failed",
            "cash_flow_blocked",
            "cash_flow_dataset_blocked",
            "archived_evidence_cash_flow_drifted",
        }:
            return (
                "当日同步或现金流门禁未通过",
                f"请先处理 {day_str} 的同步、待核对现金流或资金变动问题后重试。",
            )
        if reason_code in {"missing_prior_nav", "non_final_prior_nav"}:
            return (
                "前序正式净值缺失或未定稿",
                f"请先补齐或核实 {day_str} 之前的正式净值记录，再继续按序补算。",
            )
        return (
            "当日定时计算失败",
            f"请查看 {day_str} 失败原因并在补齐证据后重新运行补算。",
        )
    # missed
    if auto_recovery_enabled:
        return (
            "当日未运行正式净值计算",
            f"账户已开启自动补算，若具备 {day_str} 完整持仓与行情证据将按序自动补齐。",
        )
    return (
        "当日未运行正式净值计算",
        f"可在核实 {day_str} 持仓、现金流与历史收盘价后开启自动补算或运行补算预览。",
    )


def _build_open_intent_entry(
    *,
    account: str,
    day_str: str,
    day_intents: Sequence[Mapping[str, Any]],
    auto_recovery_enabled: bool,
    cov_start: Optional[date],
) -> dict[str, Any]:
    """Build one pending_recovery_intent entry preserving every open intent ID/state on day_str."""
    ordered = sorted(
        day_intents,
        key=lambda item: (str(item.get("intent_id") or ""), str(item.get("state") or "")),
    )
    primary = ordered[0]
    reason_code = str(primary.get("error_code") or "pending_recovery_intent")
    label, suggestion = _suggestion_for_issue(
        account=account,
        day_str=day_str,
        status="pending_recovery_intent",
        reason_code=reason_code,
        auto_recovery_enabled=auto_recovery_enabled,
    )
    intent_ids = [
        str(it.get("intent_id"))
        for it in ordered
        if it.get("intent_id") is not None
    ]
    intents_detail = [
        {
            "intent_id": it.get("intent_id"),
            "state": it.get("state"),
            "error_code": str(it.get("error_code") or "pending_recovery_intent"),
        }
        for it in ordered
    ]
    return {
        "date": day_str,
        "status": "pending_recovery_intent",
        "status_label": STATUS_LABELS["pending_recovery_intent"],
        "reason_code": reason_code,
        "reason_label": label,
        "action_suggestion": suggestion,
        "intent_id": primary.get("intent_id"),
        "intent_state": primary.get("state"),
        "intent_ids": intent_ids,
        "intents": intents_detail,
        "intent_count": len(ordered),
        "affected_downstream_dates": [],
        **(
            {"pre_coverage_open_intent": True}
            if cov_start is not None and day_str < cov_start.isoformat()
            else {}
        ),
    }


def evaluate_account_nav_coverage(
    *,
    account: str,
    nav_rows: Sequence[Mapping[str, Any]],
    run_date: date,
    now_utc: Optional[datetime],
    calendar: Any,
    held_markets: Sequence[str] = ("CN", "HK", "US"),
    account_status: str = "active",
    nav_enabled: bool = True,
    has_positive_holdings_or_funding: bool = False,
    ledger_entries: Sequence[Mapping[str, Any]] = (),
    open_intents: Sequence[Mapping[str, Any]] = (),
    auto_recovery_enabled: bool = False,
    schedule_state: Optional[Mapping[str, Any]] = None,
    coverage_start_date: Optional[date] = None,
) -> dict[str, Any]:
    """Evaluate complete per-account daily NAV coverage from verified domain rules."""
    cov_start = parse_optional_coverage_start_date(coverage_start_date)
    effective_now_utc = now_utc or datetime.now(timezone.utc)
    if effective_now_utc.tzinfo is None:
        effective_now_utc = effective_now_utc.replace(tzinfo=timezone.utc)

    # Group nav_history rows by date (detecting duplicates)
    rows_by_date: dict[date, list[Mapping[str, Any]]] = {}
    pre_coverage_history_count = 0
    for row in nav_rows:
        d = _coerce_date(row["date"])
        rows_by_date.setdefault(d, []).append(row)
        if cov_start is not None and d < cov_start:
            pre_coverage_history_count += 1

    # Latest ledger entry per date
    ledger_by_date: dict[str, Mapping[str, Any]] = {}
    for entry in ledger_entries:
        day_str = str(entry.get("nav_date") or "")[:10]
        if day_str and day_str not in ledger_by_date:
            ledger_by_date[day_str] = entry

    open_intents_by_date: dict[str, list[Mapping[str, Any]]] = {}
    for intent in sorted(
        open_intents,
        key=lambda item: (str(item.get("gap_date") or "")[:10], str(item.get("intent_id") or "")),
    ):
        day_str = str(intent.get("gap_date") or "")[:10]
        if day_str:
            open_intents_by_date.setdefault(day_str, []).append(intent)

    # Determine latest final date across all rows
    final_dates: list[date] = []
    for d, group in rows_by_date.items():
        if len(group) == 1:
            eligible, _ = _check_finality(group[0].get("details") or {}, target_date=d)
            if eligible:
                final_dates.append(d)
    latest_final_date = max(final_dates).isoformat() if final_dates else None

    segments = compute_lifecycle_segments(nav_rows)

    # Account with zero nav_history rows -> uninitialized_empty or initialization_required
    if not segments:
        init_state = (
            "initialization_required"
            if (has_positive_holdings_or_funding and account_status == "active" and nav_enabled)
            else "uninitialized_empty"
        )
        issues: list[dict[str, Any]] = []
        for day_str in sorted(open_intents_by_date):
            issues.append(
                _build_open_intent_entry(
                    account=account,
                    day_str=day_str,
                    day_intents=open_intents_by_date[day_str],
                    auto_recovery_enabled=auto_recovery_enabled,
                    cov_start=cov_start,
                )
            )
        overall = "blocked" if issues else ("attention" if init_state == "initialization_required" else "healthy")
        return {
            "account": account,
            "as_of_date": run_date.isoformat(),
            "account_status": account_status,
            "nav_enabled": bool(nav_enabled),
            "initialization_state": init_state,
            "latest_final_date": None,
            "overall_status": overall,
            "auto_recovery_enabled": bool(auto_recovery_enabled),
            "schedule_state": dict(schedule_state) if isinstance(schedule_state, Mapping) else None,
            "legacy_without_initial_anchor": False,
            "coverage_start_date": cov_start.isoformat() if cov_start is not None else None,
            "effective_coverage_start_date": None,
            "pre_coverage_history_count": 0,
            "open_intent_count": len(open_intents),
            "counts": {
                "final": 0,
                "lifecycle_anchor": 0,
                "not_due": 0,
                "closed_market": 0,
                "missed": 0,
                "failed": 0,
                "non_final": 0,
                "calendar_unknown": 0,
                "pending_recovery_intent": len(issues),
            },
            "days": [],
            "issues": issues,
            "active_segment_issues": list(issues),
            "prior_closed_segment_issues": [],
            "recoverable_gap_dates": [],
        }

    # Determine end bound for coverage check (archived / nav_disabled truncate at latest existing row)
    active_for_nav = account_status == "active" and bool(nav_enabled)
    latest_existing_date = max(rows_by_date.keys())
    effective_end = run_date if active_for_nav else latest_existing_date

    active_seg_idx = len(segments) - 1
    active_seg = segments[active_seg_idx]
    effective_cov_start: Optional[date]
    prefetch_start: Optional[date]
    if cov_start is not None:
        if active_seg.closed:
            # No active lifecycle segment exists (latest segment is closed and not reopened):
            # do not scan or prefetch ordinary closed-segment gaps; unresolved open_intents still block below.
            effective_cov_start = None
            segments_to_scan = []
            prefetch_start = None
        else:
            # Enforce strict daily coverage only on the active segment starting at max(seg.start_date, coverage_start_date).
            # Pre-coverage history rows are never modified, never disguised as final, and do not block settlement.
            effective_cov_start = max(active_seg.start_date, cov_start)
            segments_to_scan = [
                (active_seg_idx, active_seg, effective_cov_start)
            ]
            prefetch_start = effective_cov_start
    else:
        effective_cov_start = active_seg.start_date
        segments_to_scan = [(idx, seg, seg.start_date) for idx, seg in enumerate(segments)]
        prefetch_start = min(seg.start_date for seg in segments)

    # Warm up calendar newest-first across the effective scanned span
    if prefetch_start is not None and effective_end >= prefetch_start:
        prefetch_calendar_newest_first(calendar, prefetch_start, effective_end)

    days_out: list[dict[str, Any]] = []
    counts = {
        "final": 0,
        "lifecycle_anchor": 0,
        "not_due": 0,
        "closed_market": 0,
        "missed": 0,
        "failed": 0,
        "non_final": 0,
        "calendar_unknown": 0,
        "pending_recovery_intent": 0,
    }
    issues_raw: list[dict[str, Any]] = []
    recoverable_gap_dates: list[str] = []
    emitted_intent_dates: set[str] = set()

    for _seg_idx, seg, scan_start in segments_to_scan:
        seg_end = seg.end_date if seg.end_date is not None else effective_end
        if seg_end > effective_end:
            seg_end = effective_end
        if seg_end < scan_start:
            continue

        cur = scan_start
        while cur <= seg_end:
            day_str = cur.isoformat()
            group = rows_by_date.get(cur) or []
            day_intents = open_intents_by_date.get(day_str)

            if day_intents:
                emitted_intent_dates.add(day_str)
                counts["pending_recovery_intent"] += 1
                entry_obj = _build_open_intent_entry(
                    account=account,
                    day_str=day_str,
                    day_intents=day_intents,
                    auto_recovery_enabled=auto_recovery_enabled,
                    cov_start=cov_start,
                )
                days_out.append(entry_obj)
                issues_raw.append(entry_obj)
                cur += timedelta(days=1)
                continue

            if len(group) > 1:
                status = "non_final"
                reason_code = "duplicate_nav_rows"
                counts[status] += 1
                label, suggestion = _suggestion_for_issue(
                    account=account,
                    day_str=day_str,
                    status=status,
                    reason_code=reason_code,
                    auto_recovery_enabled=auto_recovery_enabled,
                )
                entry_obj = {
                    "date": day_str,
                    "status": status,
                    "status_label": STATUS_LABELS[status],
                    "reason_code": reason_code,
                    "reason_label": label,
                    "action_suggestion": suggestion,
                    "affected_downstream_dates": [],
                }
                days_out.append(entry_obj)
                issues_raw.append(entry_obj)
                cur += timedelta(days=1)
                continue

            if len(group) == 1:
                row = group[0]
                details = dict(row.get("details") or {})
                fin_status = _finality_status(details)
                if fin_status in {"initial", "closed"}:
                    counts["lifecycle_anchor"] += 1
                    days_out.append({
                        "date": day_str,
                        "status": "lifecycle_anchor",
                        "status_label": STATUS_LABELS["lifecycle_anchor"],
                        "anchor_kind": fin_status,
                    })
                    cur += timedelta(days=1)
                    continue
                if cur == seg.start_date and seg.start_kind == "legacy_start_anchor":
                    fin_ok, _ = _check_finality(details, target_date=cur)
                    if fin_ok:
                        counts["final"] += 1
                        days_out.append({
                            "date": day_str,
                            "status": "final",
                            "status_label": STATUS_LABELS["final"],
                            "legacy_start_anchor": True,
                        })
                    else:
                        counts["lifecycle_anchor"] += 1
                        days_out.append({
                            "date": day_str,
                            "status": "lifecycle_anchor",
                            "status_label": STATUS_LABELS["lifecycle_anchor"],
                            "anchor_kind": "legacy_start_anchor",
                        })
                    cur += timedelta(days=1)
                    continue

                fin_ok, fin_reason = _check_finality(details, target_date=cur)
                if fin_ok:
                    counts["final"] += 1
                    days_out.append({
                        "date": day_str,
                        "status": "final",
                        "status_label": STATUS_LABELS["final"],
                    })
                    cur += timedelta(days=1)
                    continue

                failed_snap = (
                    details.get("snapshot_persisted") is False
                    or details.get("snapshot_status") == "failed"
                )
                reason_code = "recovery_required" if failed_snap else (fin_reason or "non_final_record")
                counts["non_final"] += 1
                label, suggestion = _suggestion_for_issue(
                    account=account,
                    day_str=day_str,
                    status="non_final",
                    reason_code=reason_code,
                    auto_recovery_enabled=auto_recovery_enabled,
                )
                entry_obj = {
                    "date": day_str,
                    "status": "non_final",
                    "status_label": STATUS_LABELS["non_final"],
                    "reason_code": reason_code,
                    "reason_label": label,
                    "action_suggestion": suggestion,
                    "finality_status": fin_status or "unknown",
                    "affected_downstream_dates": [],
                }
                days_out.append(entry_obj)
                issues_raw.append(entry_obj)
                cur += timedelta(days=1)
                continue

            # No NAV row on cur -> evaluate calendar & due status
            if cur >= run_date:
                counts["not_due"] += 1
                days_out.append({
                    "date": day_str,
                    "status": "not_due",
                    "status_label": STATUS_LABELS["not_due"],
                    "reason_code": "future_or_current_day",
                })
                cur += timedelta(days=1)
                continue

            try:
                cal_info = calendar.explain(cur)
                is_open = bool(cal_info.get("business_day"))
                cal_verified = bool(getattr(calendar, "is_verified", True))
                cal_error = None
            except CalendarUnavailableError as exc:
                is_open = False
                cal_verified = False
                cal_error = next(iter(exc.market_errors.values()), "calendar_unavailable")
            except Exception as exc:
                market_errors = getattr(exc, "market_errors", None)
                if isinstance(market_errors, Mapping):
                    is_open = False
                    cal_verified = False
                    cal_error = next(iter(market_errors.values()), "calendar_unavailable")
                else:
                    raise

            if not cal_verified:
                counts["calendar_unknown"] += 1
                reason_code = cal_error or "calendar_unavailable"
                label, suggestion = _suggestion_for_issue(
                    account=account,
                    day_str=day_str,
                    status="calendar_unknown",
                    reason_code=reason_code,
                    auto_recovery_enabled=auto_recovery_enabled,
                )
                entry_obj = {
                    "date": day_str,
                    "status": "calendar_unknown",
                    "status_label": STATUS_LABELS["calendar_unknown"],
                    "reason_code": reason_code,
                    "reason_label": label,
                    "action_suggestion": suggestion,
                    "affected_downstream_dates": [],
                }
                days_out.append(entry_obj)
                issues_raw.append(entry_obj)
                cur += timedelta(days=1)
                continue

            if not is_open:
                counts["closed_market"] += 1
                days_out.append({
                    "date": day_str,
                    "status": "closed_market",
                    "status_label": STATUS_LABELS["closed_market"],
                })
                cur += timedelta(days=1)
                continue

            # Market was open on cur (< run_date). Verify held open markets actually closed by now_utc!
            close_check = evaluate_account_markets_closed(
                cur,
                effective_now_utc,
                markets=held_markets,
                calendar=calendar,
            )
            if close_check["all_closed"] is False:
                counts["not_due"] += 1
                days_out.append({
                    "date": day_str,
                    "status": "not_due",
                    "status_label": STATUS_LABELS["not_due"],
                    "reason_code": "not_due_market_open",
                    "open_markets": close_check["open_markets"],
                })
                cur += timedelta(days=1)
                continue
            if close_check["all_closed"] is None:
                counts["calendar_unknown"] += 1
                label, suggestion = _suggestion_for_issue(
                    account=account,
                    day_str=day_str,
                    status="calendar_unknown",
                    reason_code="calendar_unavailable",
                    auto_recovery_enabled=auto_recovery_enabled,
                )
                entry_obj = {
                    "date": day_str,
                    "status": "calendar_unknown",
                    "status_label": STATUS_LABELS["calendar_unknown"],
                    "reason_code": "calendar_unavailable",
                    "reason_label": label,
                    "action_suggestion": suggestion,
                    "affected_downstream_dates": [],
                }
                days_out.append(entry_obj)
                issues_raw.append(entry_obj)
                cur += timedelta(days=1)
                continue

            # Confirmed open trading day, markets closed, and no NAV row -> failed or missed
            ledger_entry = ledger_by_date.get(day_str)
            has_ref = bool(ledger_entry and ledger_entry.get("valuation_ref"))
            if ledger_entry is not None and str(ledger_entry.get("status") or "") not in {"written", "skipped_existing_nav"}:
                status = "failed"
                reason_code = str(ledger_entry.get("error_code") or ledger_entry.get("status") or "daily_nav_failed")
            else:
                status = "missed"
                reason_code = "missed_nav_run"
            counts[status] += 1
            label, suggestion = _suggestion_for_issue(
                account=account,
                day_str=day_str,
                status=status,
                reason_code=reason_code,
                auto_recovery_enabled=auto_recovery_enabled,
                has_valuation_ref=has_ref,
            )
            entry_obj = {
                "date": day_str,
                "status": status,
                "status_label": STATUS_LABELS[status],
                "reason_code": reason_code,
                "reason_label": label,
                "action_suggestion": suggestion,
                "gap_kind": "interior_gap" if cur < latest_existing_date else "tail_gap",
                **({"valuation_ref": ledger_entry.get("valuation_ref")} if has_ref else {}),
                **({"upstream_gap_date": ledger_entry.get("upstream_gap_date")} if ledger_entry and ledger_entry.get("upstream_gap_date") else {}),
                "affected_downstream_dates": [],
            }
            days_out.append(entry_obj)
            issues_raw.append(entry_obj)
            recoverable_gap_dates.append(day_str)
            cur += timedelta(days=1)

    # HARD FAIL-CLOSED BOUNDARY: Unresolved open_intents are NEVER hidden or skipped
    # even when their gap_date precedes coverage_start_date or falls outside scanned segments,
    # and multiple intents on the same date are ALL preserved in intent_ids/intents without double-counting days.
    for day_str in sorted(open_intents_by_date):
        if day_str in emitted_intent_dates:
            continue
        emitted_intent_dates.add(day_str)
        counts["pending_recovery_intent"] += 1
        entry_obj = _build_open_intent_entry(
            account=account,
            day_str=day_str,
            day_intents=open_intents_by_date[day_str],
            auto_recovery_enabled=auto_recovery_enabled,
            cov_start=cov_start,
        )
        days_out.append(entry_obj)
        issues_raw.append(entry_obj)

    days_out.sort(key=lambda item: str(item.get("date") or ""))
    issues_raw.sort(key=lambda item: str(item.get("date") or ""))

    # Populate segment_index, in_active_segment, and affected_downstream_dates within each lifecycle segment
    all_segment_dates_by_seg = []
    for seg_idx, seg in enumerate(segments):
        s_end = seg.end_date or effective_end
        seg_existing = sorted(
            d.isoformat()
            for d in rows_by_date
            if seg.start_date <= d <= s_end
        )
        all_segment_dates_by_seg.append((seg_idx, seg.start_date.isoformat(), s_end.isoformat(), seg_existing, seg.closed))

    active_segment_issues: list[dict[str, Any]] = []
    prior_closed_segment_issues: list[dict[str, Any]] = []
    for issue in issues_raw:
        issue_d = issue["date"]
        downstream: list[str] = []
        matched_idx = active_seg_idx
        matched_closed = False
        for seg_idx, s_start, s_end, seg_existing, seg_closed in all_segment_dates_by_seg:
            if s_start <= issue_d <= s_end:
                downstream = [d for d in seg_existing if d > issue_d]
                matched_idx = seg_idx
                matched_closed = seg_closed
                break
        issue["affected_downstream_dates"] = downstream
        issue["segment_index"] = matched_idx
        # Open intents ALWAYS surface in active_segment_issues so settlement & recovery cannot bypass them.
        force_active_blocker = issue.get("status") == "pending_recovery_intent"
        issue["in_active_segment"] = force_active_blocker or (matched_idx == active_seg_idx and not matched_closed)
        if issue["in_active_segment"] or (cov_start is None and matched_idx == active_seg_idx):
            active_segment_issues.append(issue)
        else:
            prior_closed_segment_issues.append(issue)

    has_blocker = (
        counts["pending_recovery_intent"] > 0
        or counts["failed"] > 0
        or counts["non_final"] > 0
        or counts["calendar_unknown"] > 0
    )
    if has_blocker:
        overall_status = "blocked"
    elif counts["missed"] > 0:
        overall_status = "attention"
    else:
        overall_status = "healthy"

    legacy_without_initial = any(seg.start_kind == "legacy_start_anchor" for seg in segments)

    return {
        "account": account,
        "as_of_date": run_date.isoformat(),
        "account_status": account_status,
        "nav_enabled": bool(nav_enabled),
        "initialization_state": "initialized",
        "latest_final_date": latest_final_date,
        "overall_status": overall_status,
        "auto_recovery_enabled": bool(auto_recovery_enabled),
        "schedule_state": dict(schedule_state) if isinstance(schedule_state, Mapping) else None,
        "legacy_without_initial_anchor": legacy_without_initial,
        "coverage_start_date": cov_start.isoformat() if cov_start is not None else None,
        "effective_coverage_start_date": (
            effective_cov_start.isoformat() if effective_cov_start is not None else None
        ),
        "pre_coverage_history_count": pre_coverage_history_count,
        "open_intent_count": len(open_intents),
        "active_segment_start_date": active_seg.start_date.isoformat(),
        "active_segment_closed": bool(active_seg.closed),
        "counts": counts,
        "days": days_out,
        "issues": issues_raw,
        "active_segment_issues": active_segment_issues,
        "prior_closed_segment_issues": prior_closed_segment_issues,
        "recoverable_gap_dates": recoverable_gap_dates,
    }


def summarize_nav_coverage_for_overview(coverage: Mapping[str, Any]) -> dict[str, Any]:
    """Build concise overview summary used by Web overview alert bar (hidden when healthy)."""
    counts = dict(coverage.get("counts") or {})
    issues = list(coverage.get("issues") or [])
    schedule = coverage.get("schedule_state") if isinstance(coverage.get("schedule_state"), Mapping) else {}
    sched_status = str(schedule.get("status") or "")
    sched_last_error = str(schedule.get("last_error") or "").strip()
    schedule_warning = sched_status in {"registered_broken", "legacy_conflict", "failed"} or (
        sched_status in {"unconfigured", "unknown"} and bool(sched_last_error)
    )
    init_state = str(coverage.get("initialization_state") or "initialized")

    issue_count = len(issues)
    overall = str(coverage.get("overall_status") or "healthy")
    show_alert = (
        overall != "healthy"
        or issue_count > 0
        or schedule_warning
        or init_state == "initialization_required"
    )

    headline = ""
    if show_alert:
        if counts.get("pending_recovery_intent", 0) > 0:
            headline = "有未完成的历史净值恢复任务，请查看历史净值核对处理"
        elif init_state == "initialization_required":
            headline = "账户已有持仓或资金但尚未初始化净值，请先完成净值初始化"
        elif issue_count > 0:
            latest = coverage.get("latest_final_date")
            suffix = f"，最近成功日 {latest}" if latest else ""
            headline = f"有 {issue_count} 个交易日净值异常或缺失{suffix}"
        elif schedule_warning:
            if sched_status == "unknown":
                headline = "每日净值定时任务归属或状态暂无法确认，请检查调度状态"
            else:
                headline = "每日净值定时任务未正常启用，请检查调度状态"

    return {
        "status": overall,
        "show_alert": show_alert,
        "headline": headline,
        "latest_final_date": coverage.get("latest_final_date"),
        "initialization_state": init_state,
        "issue_count": issue_count,
        "missed_count": int(counts.get("missed", 0)),
        "failed_count": int(counts.get("failed", 0)),
        "non_final_count": int(counts.get("non_final", 0)),
        "calendar_unknown_count": int(counts.get("calendar_unknown", 0)),
        "pending_intent_count": int(counts.get("pending_recovery_intent", 0)),
        "auto_recovery_enabled": bool(coverage.get("auto_recovery_enabled", False)),
        "coverage_start_date": coverage.get("coverage_start_date"),
        "schedule_warning": schedule_warning,
        "schedule_status": sched_status or "unconfigured",
        "next_run_at_bj": (schedule.get("details") or {}).get("next_run_at_bj") if isinstance(schedule, Mapping) else None,
    }
