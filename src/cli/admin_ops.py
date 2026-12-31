"""Operational/admin handlers for `mino admin` commands."""
from __future__ import annotations

import argparse
import contextlib
import logging
import math
import os
import json
import re
import sys
import tempfile
import threading
from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4

# Ensure repo root is on sys.path for direct local imports.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _call_backend(args, call):
    if bool(getattr(args, "debug_internal", False)):
        return call()
    with open(os.devnull, "w") as devnull, contextlib.redirect_stdout(devnull):
        return call()


def _dump(obj, as_json: bool):
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
    else:
        # simple human-readable
        if isinstance(obj, dict):
            print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
        else:
            print(obj)


def _money(value) -> str:
    try:
        number = float(value)
        return f"¥{number:,.2f}" if math.isfinite(number) else "—"
    except (TypeError, ValueError):
        return "—"


def _pct(value) -> str:
    try:
        number = float(value)
        return f"{number:.2%}" if math.isfinite(number) else "—"
    except (TypeError, ValueError):
        return "—"


def _print_distribution(payload):
    if not isinstance(payload, dict):
        print(payload)
        return
    if payload.get("success") is False:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return

    if payload.get("by_asset") is not None:
        _print_asset_distribution(payload)
        return

    print(f"Total value: {_money(payload.get('total_value'))}")

    sections = (
        ("By type", "by_type", "type"),
        ("By broker", "by_broker", "broker"),
        ("By currency", "by_currency", "currency"),
    )
    for title, key, label_key in sections:
        rows = payload.get(key) or []
        if not rows:
            continue
        print(f"\n{title}")
        for row in rows:
            label = row.get(label_key) or "unknown"
            print(f"  {label}: {_money(row.get('value'))} ({_pct(row.get('ratio'))})")


def _qty(value) -> str:
    try:
        number = float(value)
        return f"{number:,.4f}" if math.isfinite(number) else "—"
    except (TypeError, ValueError):
        return "—"


def _print_asset_distribution(payload):
    rows = payload.get("by_asset") or []
    if not rows:
        print("No asset positions found.")
        return

    include_value = "total_value" in payload
    if include_value:
        print(f"Total value: {_money(payload.get('total_value'))}")

    accounts = payload.get("accounts") or []
    if accounts:
        print(f"Accounts: {', '.join(str(a) for a in accounts)}")

    print("")
    for row in rows:
        code = row.get("code") or "unknown"
        name = row.get("name") or code
        asset_type = row.get("normalized_type") or row.get("type") or "unknown"
        line = f"{code} ({name}) [{asset_type}] qty={_qty(row.get('quantity'))}"
        if include_value:
            line += f" value={_money(row.get('value'))} ({_pct(row.get('ratio'))})"
        else:
            line += f" ({_pct(row.get('quantity_ratio'))})"
        print(line)

        breakdown = row.get("breakdown") or []
        for item in breakdown:
            account = item.get("account") or "default"
            broker = item.get("broker") or "-"
            detail = f"    {account}/{broker}: qty={_qty(item.get('quantity'))}"
            if include_value and "value" in item:
                detail += f" value={_money(item.get('value'))}"
            print(detail)


def _print_daily(payload):
    if not isinstance(payload, dict):
        print(payload)
        return
    if payload.get("success") is False:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return

    account = payload.get("account") or "default"
    nav = payload.get("nav") or {}
    print(f"Daily NAV [{account}]")
    print(f"  date: {nav.get('date')}")
    print(f"  mode: {'dry-run' if nav.get('dry_run') else 'write'}")
    print(f"  nav: {nav.get('nav')}")
    print(f"  shares: {nav.get('shares')}")
    print(f"  total value: {_money(nav.get('total_value'))}")

    distribution = payload.get("distribution") or {}
    if distribution:
        print("")
        _print_distribution(distribution)


def _print_cash_flow_reconcile(payload):
    if not isinstance(payload, dict):
        print(payload)
        return
    if payload.get("success") is False:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return

    account = payload.get("account") or "all"
    mode = "dry-run" if payload.get("dry_run") else "apply"
    print(f"Cash flow reconcile [{account}]")
    print(f"  mode: {mode}")
    print(f"  scanned: {payload.get('scanned', 0)}")
    print(f"  changes: {payload.get('change_count', 0)}")
    print(f"  updated: {payload.get('updated_count', 0)}")
    if payload.get("error_count"):
        print(f"  errors: {payload.get('error_count')}")

    for row in payload.get("rows") or []:
        if row.get("status") not in {"pending", "error"}:
            continue
        label = row.get("record_id") or "(no record id)"
        if row.get("status") == "error":
            print(f"  - {label}: error: {row.get('error')}")
            continue
        fields = ", ".join(sorted((row.get("updates") or {}).keys()))
        print(f"  - {label}: fill {fields}")


def _emit_daily(payload, as_json: bool):
    if as_json:
        _dump(payload, True)
    else:
        _print_daily(payload)


def _emit_cash_flow_reconcile(payload, as_json: bool):
    if as_json:
        _dump(payload, True)
    else:
        _print_cash_flow_reconcile(payload)


def _print_daily_job(payload):
    if not isinstance(payload, dict):
        print(payload)
        return
    if payload.get("success") is False:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return

    print(f"Daily NAV job [{payload.get('date')}]")
    print(f"  status: {payload.get('status')}")
    print(f"  mode: {'dry-run' if payload.get('dry_run') else 'write'}")
    summary = payload.get("summary") or {}
    if summary:
        print(f"  summary: {json.dumps(summary, ensure_ascii=False, default=str)}")
    for item in payload.get("items") or []:
        account = item.get("account") or "default"
        status = item.get("status") or ("ok" if item.get("success") else "failed")
        nav_result = item.get("nav_result") if isinstance(item.get("nav_result"), dict) else item
        nav = nav_result.get("nav") if isinstance(nav_result, dict) else None
        suffix = f", nav={nav}" if nav is not None else ""
        print(f"  - {account}: {status}{suffix}")


def _service_or_fallback(
    args,
    service_call,
    fallback_call,
    *,
    allow_fallback,
    bypass_on_local_storage_override: bool = False,
):
    from src.cli.runtime import has_client_storage_env_override, has_explicit_cli_path_override

    bypass_service = bool(getattr(args, "no_service", False)) or (
        allow_fallback
        and bypass_on_local_storage_override
        and not bool(getattr(args, "require_service", False))
        and not getattr(args, "service_url", None)
        and (has_explicit_cli_path_override(args) or has_client_storage_env_override())
    )
    if not bypass_service:
        from src.service.client import (
            PortfolioServiceClient,
            PortfolioServiceOutcomeUnknown,
            PortfolioServiceUnavailable,
        )

        try:
            from src import config as _svc_cfg

            raw_timeout = getattr(args, "service_timeout", None)
            effective_timeout = (
                float(raw_timeout)
                if raw_timeout is not None
                else (_svc_cfg.get_float("service.timeout", 0.5) or 0.5)
            )
            client = PortfolioServiceClient(
                base_url=getattr(args, "service_url", None),
                timeout=effective_timeout,
            )
            return _call_backend(args, lambda: service_call(client))
        except PortfolioServiceUnavailable as exc:
            if not allow_fallback:
                raise PortfolioServiceOutcomeUnknown(
                    "local service write outcome is unknown: the request may already have executed; "
                    "direct fallback was not attempted. Do not blindly retry; inspect state first, "
                    "or use --no-service only when intentionally bypassing the service."
                ) from exc
            if bool(getattr(args, "require_service", False)):
                raise SystemExit("local service is unavailable and --require-service was set")
    return _call_backend(args, fallback_call)


def _default_account(account):
    if account:
        return account
    from src import config

    return config.get_account()


def _daily_parts_from_bundle(bundle):
    if not isinstance(bundle, dict):
        nav = {"success": False, "error": "invalid daily bundle response"}
        distribution = {"success": False, "error": "daily bundle did not return a distribution"}
        return nav, distribution

    if bundle.get("success") is False:
        distribution = {"success": False, "error": "skipped because daily bundle failed"}
        return bundle, distribution

    nav = bundle.get("nav_result") or bundle.get("nav")
    if not isinstance(nav, dict):
        nav = {"success": False, "error": "daily bundle missing nav_result"}

    distribution = bundle.get("distribution")
    if not isinstance(distribution, dict):
        report_distribution = (bundle.get("report") or {}).get("distribution")
        if isinstance(report_distribution, dict):
            distribution = report_distribution
        elif isinstance(report_distribution, list):
            distribution = {
                "success": True,
                "total_value": nav.get("total_value"),
                "by_type": report_distribution,
            }
        else:
            distribution = {"success": False, "error": "daily bundle missing distribution"}

    return nav, distribution


def cmd_holdings_reconcile(args):
    """Fresh holdings validation with separately confirmed workflow actions."""

    from src.app.holdings_reconciliation_service import HoldingsReconciliationService
    from src.app.holdings_workflow_service import HoldingsWorkflowService, operator_context
    from src.service.application import PortfolioService

    notify = bool(getattr(args, "notify", False))
    apply = bool(getattr(args, "apply", False))
    if (notify or apply) and not bool(getattr(args, "confirm", False)):
        raise SystemExit("holdings workflow mutation requires --confirm")
    record_id = getattr(args, "record_id", None)
    account = getattr(args, "account", None)
    if apply and not record_id:
        raise SystemExit("holdings apply requires exactly one --record-id")
    if apply and account:
        raise SystemExit("holdings apply does not support account or all-record scope")
    application = PortfolioService()
    reconciliation = HoldingsReconciliationService(storage=application.storage)
    workflow = (
        HoldingsWorkflowService(
            storage=application.storage,
            reconciliation=reconciliation,
        )
        if notify or apply
        else None
    )
    result = _call_backend(
        args,
        lambda: (
            workflow.apply_missing(
                record_id=record_id,
                confirmed_operator=operator_context(command_mode="holdings_reconcile_apply"),
            )
            if apply
            else workflow.notify(
                account=account,
                record_id=record_id,
                trigger={"mode": "manual_notify"},
            )
            if notify
            else reconciliation.reconcile(account=account, record_id=record_id)
        ),
    )
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_cases(args):
    from src.app.operation_state import OperationStateStore

    db_path = OperationStateStore.resolve_db_path_read_only()
    OperationStateStore.assert_no_unmigrated_legacy_db(db_path)
    case_key = getattr(args, "case_key", None)
    if not db_path.exists():
        if case_key:
            raise KeyError(f"holding case not found: {case_key}")
        result = {"success": True, "count": 0, "cases": []}
        _dump(result, bool(getattr(args, "json", False)))
        return result

    store = OperationStateStore(db_path=db_path, read_only=True)
    if case_key:
        case = store.get_holding_case(case_key)
        if not case:
            raise KeyError(f"holding case not found: {case_key}")
        result = {
            "success": True,
            "case": case,
            "events": store.list_holding_case_events(case_key),
        }
    else:
        cases = store.list_holding_cases(
            account=getattr(args, "account", None),
            state=getattr(args, "state", None),
        )
        result = {"success": True, "count": len(cases), "cases": cases}
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_resolve(args):
    if not bool(args.confirm):
        raise SystemExit("holdings resolve requires --confirm")
    from src.app.holdings_workflow_service import HoldingsWorkflowService, operator_context
    from src.service.application import PortfolioService

    result = HoldingsWorkflowService(storage=PortfolioService().storage).resolve(
        case_key=args.case_key,
        decision=args.decision,
        reason=args.reason,
        confirmed_operator=operator_context(command_mode="holdings_resolve"),
    )
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_recover(args):
    if not bool(args.confirm):
        raise SystemExit("holdings recover requires --confirm")
    from src.app.holdings_workflow_service import HoldingsWorkflowService, operator_context
    from src.service.application import PortfolioService

    result = HoldingsWorkflowService(storage=PortfolioService().storage).recover(
        case_key=args.case_key,
        confirmed_operator=operator_context(command_mode="holdings_recover"),
    )
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_events_status(args):
    from src import config
    from src.app.holdings_event_service import HoldingsEventTarget
    from src.app.operation_state import OperationStateStore
    from src.configuration.feishu_credentials import FeishuCredentialConfigError
    from src.feishu.holdings_event_adapter import FeishuHoldingsEventAdapter
    from src.storage import require_feishu_backend

    require_feishu_backend("holdings event listener")

    from src.app.feishu_events_ops import classify_target_config_error, target_to_dict

    target = None
    target_error = None
    try:
        target = HoldingsEventTarget.from_config()
    except Exception as exc:
        target_error = classify_target_config_error(exc)
    sdk_available = FeishuHoldingsEventAdapter.sdk_available()
    credential_issues = []

    def role_value_configured(key, role_issues):
        try:
            return bool(str(config.get(key) or "").strip())
        except FeishuCredentialConfigError as exc:
            if exc.as_issue() not in credential_issues:
                credential_issues.append(exc.as_issue())
            if exc.as_issue() not in role_issues:
                role_issues.append(exc.as_issue())
            return False

    listener_issues = []
    listener_app_id_configured = role_value_configured(
        "feishu.listener.app_id", listener_issues
    )
    listener_app_secret_configured = role_value_configured(
        "feishu.listener.app_secret", listener_issues
    )
    agent_issues = []
    agent_app_id_configured = role_value_configured(
        "feishu.agent.app_id", agent_issues
    )
    agent_app_secret_configured = role_value_configured(
        "feishu.agent.app_secret", agent_issues
    )
    listener_ready = bool(
        listener_app_id_configured and listener_app_secret_configured
    )
    agent_ready = bool(agent_app_id_configured and agent_app_secret_configured)

    result = {
        "success": bool(
            target_error is None
            and target
            and not credential_issues
            and sdk_available
            and listener_ready
            and agent_ready
        ),
        "read_only": True,
        "target": target_to_dict(target) if target else None,
        "target_status": {
            "valid": target_error is None,
            "error": target_error,
        },
        "credentials": {
            "listener_ingress": {
                "role": "listener",
                "ready": listener_ready,
                "app_id_configured": listener_app_id_configured,
                "app_secret_configured": listener_app_secret_configured,
                "issues": listener_issues,
            },
            "agent_worker": {
                "role": "agent",
                "ready": agent_ready,
                "app_id_configured": agent_app_id_configured,
                "app_secret_configured": agent_app_secret_configured,
                "issues": agent_issues,
            },
            "issues": credential_issues,
        },
        "sdk_available": sdk_available,
        "local_inbox": OperationStateStore.inspect_holding_event_status(),
        "remote_subscription_verified": False,
        "listener_connection_verified": False,
        "note": "local/config status only; no Feishu request was made",
    }
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_events_subscribe(args):
    from src.app.feishu_events_ops import (
        check_holdings_file_subscription_scope,
        enrich_subscription_result,
        format_event_failure_summary,
        target_to_dict,
    )
    from src.storage import require_feishu_backend

    require_feishu_backend("holdings event listener")
    if not bool(args.confirm):
        raise SystemExit("holdings events subscribe requires --confirm")
    from src.feishu.holdings_event_adapter import FeishuHoldingsEventAdapter

    try:
        adapter = FeishuHoldingsEventAdapter()
    except Exception as exc:
        summary = format_event_failure_summary(
            stage="adapter_init",
            error_code="SUBSCRIPTION_FAILED",
            exc=exc,
        )
        result = {
            "success": False,
            "code": summary["code"],
            "reason": summary["reason"],
            "exception_class": summary["exception_class"],
            "scope": "holdings",
            "subscription_granularity": "bitable_file",
            "error": summary["error"],
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    shared_conflict = check_holdings_file_subscription_scope(adapter.target)
    if shared_conflict is not None:
        result = {
            "success": False,
            "code": str(shared_conflict.get("code") or "SUBSCRIPTION_SCOPE_EXCEEDS_AUTHORIZATION"),
            "scope": "holdings",
            "subscription_granularity": "bitable_file",
            "error": str(
                shared_conflict.get("error")
                or "holdings-only subscription blocked by shared-file or target conflict"
            ),
            **shared_conflict,
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    extra_secrets = (getattr(adapter, "app_secret", None),)
    try:
        raw = adapter.subscribe()
    except Exception as exc:
        safe_outcome = getattr(exc, "safe_outcome", None)
        if isinstance(safe_outcome, dict):
            summary = format_event_failure_summary(
                stage="subscribe_response" if safe_outcome.get("response_code") is not None else "subscribe_runtime",
                error_code="SUBSCRIPTION_FAILED",
                exc=None if safe_outcome.get("response_code") is not None else exc,
                response_code=safe_outcome.get("response_code"),
                log_id=safe_outcome.get("log_id"),
                targets=(adapter.target,),
                extra_secrets=extra_secrets,
            )
        else:
            summary = format_event_failure_summary(
                stage="subscribe_runtime",
                error_code="SUBSCRIPTION_FAILED",
                exc=exc,
                targets=(adapter.target,),
                extra_secrets=extra_secrets,
            )
        result = {
            "success": False,
            "code": summary["code"],
            "reason": summary["reason"],
            "scope": "holdings",
            "subscription_granularity": "bitable_file",
            "targets": [target_to_dict(adapter.target)],
            "error": summary["error"],
            **({"response_code": summary["response_code"]} if "response_code" in summary else {}),
            **({"log_id": summary["log_id"]} if "log_id" in summary else {}),
            **({"exception_class": summary["exception_class"]} if "exception_class" in summary else {}),
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    result = enrich_subscription_result(
        raw,
        scope="holdings",
        targets=(adapter.target,),
        extra_secrets=extra_secrets,
    )
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_holdings_changes(args):
    from src.storage import require_feishu_backend

    require_feishu_backend("holdings change monitor")
    from src.app.holding_change_monitor_service import HoldingChangeMonitorService
    from src.service.application import PortfolioService

    operation = args.changes_cmd
    monitor = HoldingChangeMonitorService(
        storage=None if operation == "status" else PortfolioService().storage,
    )
    if operation == "status":
        result = monitor.status()
    elif operation == "init":
        result = monitor.initialize(apply=args.apply, confirm=args.confirm, rebuild=args.rebuild)
    else:
        result = monitor.scan(apply=args.apply, confirm=args.confirm)
    _dump(result, bool(getattr(args, "json", False)))
    return result


def _holding_monitor_worker(storage, store, stop_event, *, target=None):
    from src.app.holding_change_monitor_service import HoldingChangeMonitorService, MonitorSettings

    settings = MonitorSettings.from_config()
    if not settings.enabled:
        return None
    monitor = HoldingChangeMonitorService(storage=storage, store=store, settings=settings, target=target)
    worker = threading.Thread(
        target=monitor.run_worker_loop, kwargs={"stop_event": stop_event},
        name="holdings-change-monitor", daemon=False,
    )
    worker.start()
    return worker


def cmd_holdings_events_listen(args):
    from src.app.feishu_events_ops import (
        ListenerAlreadyRunningError,
        acquire_listener_locks,
        emit_listener_lifecycle,
        format_event_failure_summary,
        target_to_dict,
        utc_now_iso,
    )
    from src.storage import require_feishu_backend

    require_feishu_backend("holdings event listener")
    if not bool(args.confirm):
        raise SystemExit("holdings events listen requires --confirm")
    from src.app.holding_event_inbox_service import HoldingEventInboxService
    from src.feishu.holdings_event_adapter import FeishuHoldingsEventAdapter
    from src.service.application import PortfolioService

    try:
        inbox = HoldingEventInboxService(storage=PortfolioService().storage)
        adapter = FeishuHoldingsEventAdapter(target=inbox.target)
    except Exception as exc:
        summary = format_event_failure_summary(
            stage="adapter_init",
            error_code="LISTENER_INIT_FAILED",
            exc=exc,
        )
        result = {
            "success": False,
            "code": summary["code"],
            "reason": summary["reason"],
            "exception_class": summary["exception_class"],
            "scope": "holdings",
            "status": "failed",
            "lifecycle": "failed",
            "error": summary["error"],
            "events_received_verified": False,
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    started_at = utc_now_iso()
    targets = [target_to_dict(inbox.target)]
    failure_summary: dict[str, Any] | None = None
    try:
        with acquire_listener_locks((inbox.target,)):
            stop_event = threading.Event()
            worker = threading.Thread(
                target=inbox.run_worker_loop,
                kwargs={
                    "stop_event": stop_event,
                    "poll_seconds": float(args.poll_seconds),
                    "limit": int(args.limit),
                },
                name="holdings-event-worker",
                daemon=True,
            )
            worker.start()
            monitor_worker = _holding_monitor_worker(
                inbox.storage, inbox.store, stop_event,
                target=(inbox.target.file_token, inbox.target.table_id),
            )
            emit_listener_lifecycle("started", scope="holdings", targets=targets, timestamp_utc=started_at)
            try:
                adapter.start(inbox.accept)
            except Exception as exc:
                failure_summary = format_event_failure_summary(
                    stage="listen_runtime",
                    error_code="LISTENER_RUNTIME_ERROR",
                    exc=exc,
                )
            finally:
                stop_event.set()
                worker.join(timeout=10)
                if monitor_worker is not None:
                    monitor_worker.join()
    except ListenerAlreadyRunningError as exc:
        result = {
            "success": False,
            "code": "LISTENER_ALREADY_RUNNING",
            "scope": "holdings",
            "status": "failed",
            "lifecycle": "failed",
            "targets": targets,
            "lock_key": exc.lock_key,
            "error": str(exc),
            "events_received_verified": False,
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result
    except Exception as exc:
        summary = format_event_failure_summary(
            stage="lock",
            error_code="LISTENER_LOCK_ERROR",
            exc=exc,
        )
        result = {
            "success": False,
            "code": summary["code"],
            "reason": summary["reason"],
            "exception_class": summary["exception_class"],
            "scope": "holdings",
            "status": "failed",
            "lifecycle": "failed",
            "targets": targets,
            "error": summary["error"],
            "events_received_verified": False,
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result
    exited_at = utc_now_iso()
    if failure_summary is not None:
        emit_listener_lifecycle(
            "failed",
            scope="holdings",
            targets=targets,
            timestamp_utc=exited_at,
            failure_summary=failure_summary,
        )
        result = {
            "success": False,
            "code": failure_summary["code"],
            "reason": failure_summary["reason"],
            "exception_class": failure_summary["exception_class"],
            "scope": "holdings",
            "status": "failed",
            "lifecycle": "failed",
            "lifecycle_events": ["started", "failed"],
            "targets": targets,
            "started_at_utc": started_at,
            "exited_at_utc": exited_at,
            "error": failure_summary["error"],
            "events_received_verified": False,
            "note": "holdings listener exited with an error; process start does not prove event arrival or remote subscription",
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result
    emit_listener_lifecycle("stopped", scope="holdings", targets=targets, timestamp_utc=exited_at)
    result = {
        "success": True,
        "scope": "holdings",
        "status": "stopped",
        "lifecycle": "stopped",
        "lifecycle_events": ["started", "stopped"],
        "targets": targets,
        "started_at_utc": started_at,
        "exited_at_utc": exited_at,
        "events_received_verified": False,
        "note": "holdings listener stopped; process start does not prove event arrival or remote subscription",
    }
    _dump(result, bool(getattr(args, "json", False)))
    return result


def _combined_event_targets():
    from src.app.cash_flow_event_service import CashFlowEventTarget
    from src.app.holdings_event_service import HoldingsEventTarget
    from src.feishu.bitable_event_adapter import validate_bitable_targets

    return validate_bitable_targets(
        (HoldingsEventTarget.from_config(), CashFlowEventTarget.from_config())
    )


def cmd_events_status(args):
    from src.storage import require_feishu_backend

    require_feishu_backend("feishu bitable event listener")
    from src import config
    from src.app.cash_flow_event_service import CashFlowEventTarget
    from src.app.holdings_event_service import HoldingsEventTarget
    from src.app.operation_state import OperationStateStore
    from src.configuration.feishu_credentials import FeishuCredentialConfigError
    from src.feishu.bitable_event_adapter import (
        FeishuBitableEventAdapter,
        validate_bitable_targets,
    )

    from src.app.feishu_events_ops import classify_target_config_error, target_to_dict

    targets = []
    registry_error = None
    try:
        targets = [
            HoldingsEventTarget.from_config(),
            CashFlowEventTarget.from_config(),
        ]
        validate_bitable_targets(targets)
    except Exception as exc:
        registry_error = classify_target_config_error(exc)
    sdk_available = FeishuBitableEventAdapter.sdk_available()
    credential_issues = []

    def role_value_configured(key, role_issues):
        try:
            return bool(str(config.get(key) or "").strip())
        except FeishuCredentialConfigError as exc:
            if exc.as_issue() not in credential_issues:
                credential_issues.append(exc.as_issue())
            if exc.as_issue() not in role_issues:
                role_issues.append(exc.as_issue())
            return False

    listener_issues = []
    listener_app_id_configured = role_value_configured(
        "feishu.listener.app_id", listener_issues
    )
    listener_app_secret_configured = role_value_configured(
        "feishu.listener.app_secret", listener_issues
    )
    agent_issues = []
    agent_app_id_configured = role_value_configured(
        "feishu.agent.app_id", agent_issues
    )
    agent_app_secret_configured = role_value_configured(
        "feishu.agent.app_secret", agent_issues
    )
    listener_ready = bool(
        listener_app_id_configured and listener_app_secret_configured
    )
    agent_ready = bool(agent_app_id_configured and agent_app_secret_configured)

    registry_valid = registry_error is None
    result = {
        "success": bool(
            registry_valid
            and not credential_issues
            and sdk_available
            and listener_ready
            and agent_ready
        ),
        "read_only": True,
        "target_registry": {
            "valid": registry_valid,
            "error": registry_error,
            "targets": [target_to_dict(target) for target in targets],
        },
        "credentials": {
            "listener_ingress": {
                "role": "listener",
                "ready": listener_ready,
                "app_id_configured": listener_app_id_configured,
                "app_secret_configured": listener_app_secret_configured,
                "issues": listener_issues,
            },
            "agent_worker": {
                "role": "agent",
                "ready": agent_ready,
                "app_id_configured": agent_app_id_configured,
                "app_secret_configured": agent_app_secret_configured,
                "issues": agent_issues,
            },
            "issues": credential_issues,
        },
        "sdk_available": sdk_available,
        "local_inboxes": {
            "holdings": OperationStateStore.inspect_holding_event_status(),
            "cash_flow": OperationStateStore.inspect_cash_flow_event_status(),
        },
        "remote_subscription_verified": False,
        "listener_connection_verified": False,
        "note": "local/config status only; no Feishu request was made",
    }
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_events_subscribe(args):
    from src.app.feishu_events_ops import (
        classify_target_config_error,
        enrich_subscription_result,
        format_event_failure_summary,
        target_to_dict,
    )
    from src.storage import require_feishu_backend

    require_feishu_backend("feishu bitable event listener")
    if not bool(args.confirm):
        raise SystemExit("events subscribe requires --confirm")
    from src.feishu.bitable_event_adapter import FeishuBitableEventAdapter

    try:
        targets = _combined_event_targets()
    except Exception as exc:
        summary = format_event_failure_summary(
            stage="target",
            error_code="EVENT_TARGET_INVALID",
            exc=exc,
        )
        result = {
            "success": False,
            "code": summary["code"],
            "reason": summary["reason"],
            "exception_class": summary["exception_class"],
            "scope": "holdings-and-cash-flow",
            "subscription_granularity": "bitable_file",
            "error": classify_target_config_error(exc),
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    try:
        adapter = FeishuBitableEventAdapter(targets=targets)
    except Exception as exc:
        summary = format_event_failure_summary(
            stage="adapter_init",
            error_code="SUBSCRIPTION_FAILED",
            exc=exc,
            targets=targets,
        )
        result = {
            "success": False,
            "code": summary["code"],
            "reason": summary["reason"],
            "exception_class": summary["exception_class"],
            "scope": "holdings-and-cash-flow",
            "subscription_granularity": "bitable_file",
            "targets": [target_to_dict(t) for t in targets],
            "error": summary["error"],
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    extra_secrets = (
        getattr(adapter, "app_id", None),
        getattr(adapter, "app_secret", None),
    )
    try:
        raw = adapter.subscribe()
    except Exception as exc:
        summary = format_event_failure_summary(
            stage="subscribe_runtime",
            error_code="SUBSCRIPTION_FAILED",
            exc=exc,
            targets=targets,
            extra_secrets=extra_secrets,
        )
        result = {
            "success": False,
            "code": summary["code"],
            "reason": summary["reason"],
            "exception_class": summary["exception_class"],
            "scope": "holdings-and-cash-flow",
            "subscription_granularity": "bitable_file",
            "targets": [target_to_dict(t) for t in targets],
            "error": summary["error"],
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    result = enrich_subscription_result(
        raw,
        scope="holdings-and-cash-flow",
        targets=targets,
        extra_secrets=extra_secrets,
    )
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_events_listen(args):
    from src.app.feishu_events_ops import (
        ListenerAlreadyRunningError,
        acquire_listener_locks,
        classify_target_config_error,
        emit_listener_lifecycle,
        format_event_failure_summary,
        target_to_dict,
        utc_now_iso,
    )
    from src.storage import require_feishu_backend

    require_feishu_backend("feishu bitable event listener")
    if not bool(args.confirm):
        raise SystemExit("events listen requires --confirm")

    try:
        targets = _combined_event_targets()
    except Exception as exc:
        summary = format_event_failure_summary(
            stage="target",
            error_code="EVENT_TARGET_INVALID",
            exc=exc,
        )
        result = {
            "success": False,
            "code": summary["code"],
            "reason": summary["reason"],
            "exception_class": summary["exception_class"],
            "scope": "holdings-and-cash-flow",
            "status": "failed",
            "lifecycle": "failed",
            "error": classify_target_config_error(exc),
            "events_received_verified": False,
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    from src.app.cash_flow_event_completion_service import (
        CashFlowEventCompletionService,
    )
    from src.app.cash_flow_event_inbox_service import CashFlowEventInboxService
    from src.app.holding_event_inbox_service import HoldingEventInboxService
    from src.app.operation_state import OperationStateStore
    from src.feishu.bitable_event_adapter import FeishuBitableEventAdapter
    from src.service.application import PortfolioService

    target_dicts = [target_to_dict(t) for t in targets]
    try:
        holdings_target, cash_flow_target = targets
        storage = PortfolioService().storage
        store = OperationStateStore()
        holdings_inbox = HoldingEventInboxService(
            storage=storage,
            store=store,
            target=holdings_target,
        )
        completion = CashFlowEventCompletionService(
            storage=storage,
            operation_store=store,
        )
        cash_flow_inbox = CashFlowEventInboxService(
            store=store,
            record_handler=completion,
            terminal_failure_receipt_factory=completion.terminal_failure_receipts,
            target=cash_flow_target,
        )
        adapter = FeishuBitableEventAdapter(targets=targets)
    except Exception as exc:
        summary = format_event_failure_summary(
            stage="adapter_init",
            error_code="LISTENER_INIT_FAILED",
            exc=exc,
            targets=targets,
        )
        result = {
            "success": False,
            "code": summary["code"],
            "reason": summary["reason"],
            "exception_class": summary["exception_class"],
            "scope": "holdings-and-cash-flow",
            "status": "failed",
            "lifecycle": "failed",
            "targets": target_dicts,
            "error": summary["error"],
            "events_received_verified": False,
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    def accept(payload):
        outcomes = {
            "holdings": holdings_inbox.accept(payload),
            "cash_flow": cash_flow_inbox.accept(payload),
        }
        accepted_by = [
            name
            for name, outcome in outcomes.items()
            if bool(outcome.get("accepted"))
        ]
        if len(accepted_by) > 1:
            raise RuntimeError(
                "bitable event was accepted by multiple table handlers"
            )
        return {
            "success": all(outcome.get("success") for outcome in outcomes.values()),
            "accepted_by": accepted_by,
            "outcomes": outcomes,
        }

    started_at = utc_now_iso()
    failure_summary: dict[str, Any] | None = None
    try:
        with acquire_listener_locks(targets):
            stop_event = threading.Event()
            workers = [
                threading.Thread(
                    target=holdings_inbox.run_worker_loop,
                    kwargs={
                        "stop_event": stop_event,
                        "poll_seconds": float(args.poll_seconds),
                        "limit": int(args.limit),
                    },
                    name="holdings-event-worker",
                    daemon=True,
                ),
                threading.Thread(
                    target=cash_flow_inbox.run_worker_loop,
                    kwargs={
                        "stop_event": stop_event,
                        "poll_seconds": float(args.poll_seconds),
                        "limit": int(args.limit),
                    },
                    name="cash-flow-event-worker",
                    daemon=True,
                ),
            ]
            started_workers = []
            monitor_worker = None
            emit_listener_lifecycle(
                "started",
                scope="holdings-and-cash-flow",
                targets=target_dicts,
                timestamp_utc=started_at,
            )
            try:
                for worker in workers:
                    worker.start()
                    started_workers.append(worker)
                monitor_worker = _holding_monitor_worker(
                    storage, store, stop_event, target=(holdings_target.file_token, holdings_target.table_id),
                )
                adapter.start(accept)
            except Exception as exc:
                failure_summary = format_event_failure_summary(
                    stage="listen_runtime",
                    error_code="LISTENER_RUNTIME_ERROR",
                    exc=exc,
                )
            finally:
                stop_event.set()
                for worker in started_workers:
                    worker.join(timeout=10)
                if monitor_worker is not None:
                    monitor_worker.join()
    except ListenerAlreadyRunningError as exc:
        result = {
            "success": False,
            "code": "LISTENER_ALREADY_RUNNING",
            "scope": "holdings-and-cash-flow",
            "status": "failed",
            "lifecycle": "failed",
            "targets": target_dicts,
            "lock_key": exc.lock_key,
            "error": str(exc),
            "events_received_verified": False,
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result
    except Exception as exc:
        summary = format_event_failure_summary(
            stage="lock",
            error_code="LISTENER_LOCK_ERROR",
            exc=exc,
        )
        result = {
            "success": False,
            "code": summary["code"],
            "reason": summary["reason"],
            "exception_class": summary["exception_class"],
            "scope": "holdings-and-cash-flow",
            "status": "failed",
            "lifecycle": "failed",
            "targets": target_dicts,
            "error": summary["error"],
            "events_received_verified": False,
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result
    exited_at = utc_now_iso()
    if failure_summary is not None:
        emit_listener_lifecycle(
            "failed",
            scope="holdings-and-cash-flow",
            targets=target_dicts,
            timestamp_utc=exited_at,
            failure_summary=failure_summary,
        )
        result = {
            "success": False,
            "code": failure_summary["code"],
            "reason": failure_summary["reason"],
            "exception_class": failure_summary["exception_class"],
            "scope": "holdings-and-cash-flow",
            "status": "failed",
            "lifecycle": "failed",
            "lifecycle_events": ["started", "failed"],
            "targets": target_dicts,
            "started_at_utc": started_at,
            "exited_at_utc": exited_at,
            "error": failure_summary["error"],
            "events_received_verified": False,
            "note": "combined listener exited with an error; process start does not prove event arrival or remote subscription",
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result
    emit_listener_lifecycle(
        "stopped",
        scope="holdings-and-cash-flow",
        targets=target_dicts,
        timestamp_utc=exited_at,
    )
    result = {
        "success": True,
        "scope": "holdings-and-cash-flow",
        "status": "stopped",
        "lifecycle": "stopped",
        "lifecycle_events": ["started", "stopped"],
        "targets": target_dicts,
        "started_at_utc": started_at,
        "exited_at_utc": exited_at,
        "events_received_verified": False,
        "note": "combined listener stopped; process start does not prove event arrival or remote subscription",
    }
    _dump(result, bool(getattr(args, "json", False)))
    return result


def cmd_admin_events_status(args):
    from src.app.feishu_events_ops import resolve_event_scope

    scope = resolve_event_scope(getattr(args, "scope", None))
    if scope == "holdings":
        res = cmd_holdings_events_status(args)
    else:
        res = cmd_events_status(args)
    if isinstance(res, dict):
        res = {**res, "scope": scope}
    return res


def cmd_admin_events_subscribe(args):
    from src.app.feishu_events_ops import resolve_event_scope

    scope = resolve_event_scope(getattr(args, "scope", None))
    if scope == "holdings":
        return cmd_holdings_events_subscribe(args)
    return cmd_events_subscribe(args)


def cmd_admin_events_listen(args):
    from src.app.feishu_events_ops import resolve_event_scope

    scope = resolve_event_scope(getattr(args, "scope", None))
    if scope == "holdings":
        return cmd_holdings_events_listen(args)
    return cmd_events_listen(args)


def cmd_futu_sync(args):
    from src import config

    raw_account = getattr(args, "account", None)
    account = str(raw_account or "").strip()
    if not account:
        result = {
            "success": False,
            "code": "INVALID_ARGUMENTS",
            "error": "--account is required for Futu sync",
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    scope = str(getattr(args, "scope", "all") or "all").strip().lower()
    if scope not in {"all", "cash-mmf"}:
        result = {
            "success": False,
            "code": "UNSUPPORTED_SYNC_SCOPE",
            "error": (
                f"unsupported Futu sync scope: {scope!r} "
                "(supported scopes: 'all', 'cash-mmf')"
            ),
            "scope": scope,
            "supported_scopes": ["all", "cash-mmf"],
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    raw_profiles = config.get("futu.profiles")
    if isinstance(raw_profiles, dict) and raw_profiles:
        try:
            config.validate_unique_futu_profile(account, require_real_env=False)
        except config.FutuProfileConflictError as exc:
            result = {
                "success": False,
                "code": "FUTU_PROFILE_CONFLICT",
                "error": str(exc),
                "account": account,
                "conflicting_account": exc.conflicting_account,
            }
            _dump(result, bool(getattr(args, "json", False)))
            return result
        except (ValueError, TypeError) as exc:
            result = {
                "success": False,
                "code": "FUTU_PROFILE_NOT_CONFIGURED",
                "error": str(exc),
                "account": account,
            }
            _dump(result, bool(getattr(args, "json", False)))
            return result

    if scope == "cash-mmf":
        if bool(getattr(args, "allow_empty_stock_snapshot", False)):
            result = {
                "success": False,
                "code": "INVALID_ARGUMENTS",
                "error": (
                    "--allow-empty-stock-snapshot is only valid with --scope all --write --confirm; "
                    "cash-mmf sync does not touch securities"
                ),
                "scope": "cash-mmf",
            }
            _dump(result, bool(getattr(args, "json", False)))
            return result
        if not bool(args.dry_run) and not bool(args.confirm):
            raise SystemExit(
                "Futu cash-mmf write requires --confirm. Re-run without --write for dry-run."
            )
        if bool(getattr(args, "require_service", False)) or bool(
            getattr(args, "service_url", None)
        ):
            result = {
                "success": False,
                "code": "UNSUPPORTED_SYNC_SCOPE",
                "error": (
                    "local HTTP service /api/v1/futu/holdings/sync only supports --scope all; "
                    "omit --require-service/--service-url or pass --no-service to run "
                    "--scope cash-mmf directly"
                ),
                "scope": "cash-mmf",
                "supported_service_scopes": ["all"],
            }
            _dump(result, bool(getattr(args, "json", False)))
            return result

        cash_kwargs = {
            "account": account,
            "dry_run": bool(args.dry_run),
            "confirm": bool(args.confirm),
        }

        def direct_cash_mmf():
            from src.service.application import PortfolioService

            return PortfolioService().sync_futu_cash_mmf(**cash_kwargs)

        result = _call_backend(args, direct_cash_mmf)
        _dump(result, bool(getattr(args, "json", False)))
        return result

    if not bool(args.dry_run) and not bool(args.confirm):
        raise SystemExit("Futu holdings write requires --confirm. Re-run without --write for dry-run.")
    if bool(args.allow_empty_stock_snapshot) and (bool(args.dry_run) or not bool(args.confirm)):
        result = {
            "success": False,
            "code": "EMPTY_SNAPSHOT_OVERWRITE_FORBIDDEN",
            "error": "--allow-empty-stock-snapshot is only permitted with --scope all --write --confirm",
            "account": account,
            "scope": "all",
            "dry_run": bool(args.dry_run),
        }
        _dump(result, bool(getattr(args, "json", False)))
        return result

    kwargs = {
        "account": account,
        "dry_run": bool(args.dry_run),
        "confirm": bool(args.confirm),
        "allow_empty_stock_snapshot": bool(args.allow_empty_stock_snapshot),
    }

    def via_service(client):
        return client.sync_futu_holdings(**kwargs)

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().sync_futu_holdings(**kwargs)

    result = _service_or_fallback(args, via_service, direct, allow_fallback=False)
    _dump(result, args.json)
    return result


def cmd_futu_mmf_receipt(args):
    from src.app.mmf_transit_service import reconcile_app_receipt, record_app_receipt

    account = _default_account(args.account)
    shared = {
        "snapshot_id": args.snapshot_id,
        "receipt_id": args.receipt_id,
        "confirm": args.confirm,
    }
    if args.futu_cmd == "mmf-record":
        result = record_app_receipt(
            account, **shared, direction=args.direction, currency=args.currency,
            amount=args.amount, source_debit=args.source_debit, target_credit=args.target_credit,
            request_date=args.request_date, cancelled=args.cancelled,
        )
    else:
        result = reconcile_app_receipt(
            account, **shared, clearing_date=args.clearing_date, flow_ids=args.flow_id,
        )
    _dump(result, args.json)
    return result


def cmd_futu_mmf_publish(args):
    from src.app.mmf_transit_service import publish_mmf_funding

    result = publish_mmf_funding(args.account, confirm=args.confirm)
    _dump(result, args.json)
    return result


def cmd_futu_accounts(args):
    from src.app import FutuOpenApiBalanceProvider

    try:
        result = _call_backend(
            args,
            lambda: FutuOpenApiBalanceProvider(
                trd_market=str(args.market).upper(),
                verify_account=False,
            ).discover_accounts(),
        )
    except Exception:
        result = {
            "success": False,
            "read_only": True,
            "reason_code": "FUTU_ACCOUNT_DISCOVERY_FAILED",
            "error": "Futu account discovery failed",
        }
    _dump(result, args.json)
    return result


def cmd_cash_flow_reconcile(args):
    if bool(args.apply) and not bool(args.confirm):
        raise SystemExit("cash-flow reconcile --apply requires --confirm. Re-run without --apply for dry-run.")
    manual_values = (
        getattr(args, "exchange_rate", None),
        getattr(args, "rate_date", None),
        getattr(args, "rate_source", None),
    )
    manual_evidence = any(value not in (None, "") for value in manual_values)
    if manual_evidence:
        from src.domain.cash_flow_contracts import normalize_cash_flow_rate_source

        if not getattr(args, "record_id", None):
            raise SystemExit("manual FX evidence requires --record-id")
        if any(value in (None, "") for value in manual_values):
            raise SystemExit(
                "manual FX evidence requires --exchange-rate, --rate-date, and --rate-source"
            )
        try:
            rate_date = date.fromisoformat(str(args.rate_date))
        except ValueError as exc:
            raise SystemExit("--rate-date must be YYYY-MM-DD") from exc
        try:
            normalize_cash_flow_rate_source(str(args.rate_source))
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    else:
        rate_date = None

    def direct():
        from contextlib import ExitStack
        from src.app.cash_flow_effect_service import CashFlowEffectService
        from src.app.operation_state import OperationStateStore
        from src.process_lock import cash_flow_record_lock_key, host_quiesce_shared, process_lock
        from src.storage import create_storage

        operation_store = None
        storage = create_storage()
        with ExitStack() as lock_stack:
            if manual_evidence and bool(args.apply) and getattr(args, "record_id", None):
                cleaned_rid = str(args.record_id).strip()
                lock_stack.enter_context(host_quiesce_shared())
                lock_stack.enter_context(
                    process_lock(cash_flow_record_lock_key(cleaned_rid))
                )
                # Preflight existing FX confirmation under the record lock BEFORE mutating primary storage
                # so a conflicting manual correction fails closed without altering primary DB amounts.
                preflight_store = None
                resolve_ro = getattr(OperationStateStore, "resolve_db_path_read_only", None)
                if callable(resolve_ro):
                    ro_path = resolve_ro()
                    if ro_path.exists():
                        preflight_store = OperationStateStore(db_path=ro_path, read_only=True)
                elif callable(getattr(OperationStateStore, "latest_fx_confirmation", None)):
                    operation_store = OperationStateStore()
                    preflight_store = operation_store
                if (
                    preflight_store is not None
                    and callable(getattr(preflight_store, "latest_fx_confirmation", None))
                    and callable(getattr(preflight_store, "check_fx_confirmation_compatible", None))
                ):
                    existing_fx = preflight_store.latest_fx_confirmation(cleaned_rid)
                    if existing_fx is not None:
                        preview = storage.reconcile_cash_flows(
                            account=getattr(args, "account", None),
                            dry_run=True,
                            record_id=cleaned_rid,
                            manual_exchange_rate=getattr(args, "exchange_rate", None),
                            rate_date=rate_date,
                            rate_source=getattr(args, "rate_source", None),
                        )
                        if preview.get("success") is False:
                            return preview
                        preview_rows = [
                            row
                            for row in preview.get("rows") or []
                            if row.get("record_id") == cleaned_rid
                            and row.get("status") != "error"
                        ]
                        if len(preview_rows) != 1:
                            raise RuntimeError(
                                "manual FX confirmation requires exactly one valid cash_flow row"
                            )
                        prow = preview_rows[0]
                        pevid = dict(prow.get("fx_evidence") or {})
                        pfp = str(
                            prow.get("generated_fingerprint")
                            or prow.get("expected_generated_fingerprint")
                            or ""
                        ).strip()
                        if (
                            pevid.get("exchange_rate_evidence_type") != "manual_supplement"
                            or not pfp
                        ):
                            raise RuntimeError("manual FX confirmation lacks local evidence payload")
                        preflight_row_dict = {
                            "record_id": str(prow["record_id"]),
                            "flow_date": str(prow.get("flow_date") or pevid["exchange_rate_date"]),
                            "exchange_rate": str(prow["exchange_rate"]),
                            "cny_amount": str(prow["cny_amount"]),
                            "generated_fingerprint": pfp,
                        }
                        preflight_store.check_fx_confirmation_compatible(
                            record_id=str(prow["record_id"]),
                            row=preflight_row_dict,
                            source_hash=pfp,
                            exchange_rate=str(prow["exchange_rate"]),
                            exchange_rate_date=str(pevid["exchange_rate_date"]),
                            exchange_rate_source=str(pevid["exchange_rate_source"]),
                            exchange_rate_evidence_type=str(pevid["exchange_rate_evidence_type"]),
                            cny_amount=str(prow["cny_amount"]),
                        )
            result = storage.reconcile_cash_flows(
                account=getattr(args, "account", None),
                dry_run=not bool(args.apply),
                record_id=getattr(args, "record_id", None),
                manual_exchange_rate=getattr(args, "exchange_rate", None),
                rate_date=rate_date,
                rate_source=getattr(args, "rate_source", None),
            )
            if manual_evidence and bool(args.apply):
                if result.get("success") is False:
                    return result
                rows = [
                    row
                    for row in result.get("rows") or []
                    if row.get("record_id") == args.record_id
                    and row.get("status") != "error"
                ]
                if len(rows) != 1:
                    raise RuntimeError(
                        "manual FX confirmation requires exactly one valid cash_flow row"
                    )
                row = rows[0]
                evidence = dict(row.get("fx_evidence") or {})
                if evidence.get("exchange_rate_evidence_type") != "manual_supplement":
                    raise RuntimeError("manual FX confirmation lacks local evidence payload")
                generated_fingerprint = str(
                    row.get("generated_fingerprint") or ""
                ).strip()
                if (
                    row.get("completion_state") != "completed"
                    or not bool(row.get("readback_verified"))
                    or not generated_fingerprint
                ):
                    raise RuntimeError(
                        "manual FX confirmation refused: Feishu readback does not "
                        "match the applied reconciliation"
                    )
                fx_row_dict = {
                    "record_id": str(row["record_id"]),
                    "flow_date": str(row.get("flow_date") or evidence["exchange_rate_date"]),
                    "exchange_rate": str(row["exchange_rate"]),
                    "cny_amount": str(row["cny_amount"]),
                    "generated_fingerprint": generated_fingerprint,
                }
                if operation_store is None:
                    operation_store = OperationStateStore()
                atomic_record = getattr(
                    operation_store,
                    "record_fx_confirmation_if_absent_or_matching",
                    None,
                )
                if callable(atomic_record):
                    fx_res = atomic_record(
                        confirmation_id=uuid4().hex,
                        record_id=str(row["record_id"]),
                        row=fx_row_dict,
                        source_hash=generated_fingerprint,
                        exchange_rate=str(row["exchange_rate"]),
                        exchange_rate_date=str(evidence["exchange_rate_date"]),
                        exchange_rate_source=str(evidence["exchange_rate_source"]),
                        exchange_rate_evidence_type=str(evidence["exchange_rate_evidence_type"]),
                        cny_amount=str(row["cny_amount"]),
                        confirmation=CashFlowEffectService._operator_context(),
                    )
                    confirmation_id = fx_res["confirmation_id"]
                else:
                    confirmation_id = operation_store.record_fx_confirmation(
                        confirmation_id=uuid4().hex,
                        record_id=str(row["record_id"]),
                        source_hash=generated_fingerprint,
                        exchange_rate=str(row["exchange_rate"]),
                        exchange_rate_date=str(evidence["exchange_rate_date"]),
                        exchange_rate_source=str(evidence["exchange_rate_source"]),
                        exchange_rate_evidence_type=str(evidence["exchange_rate_evidence_type"]),
                        cny_amount=str(row["cny_amount"]),
                        confirmation=CashFlowEffectService._operator_context(),
                    )
                result = dict(result)
                result["fx_confirmation_id"] = confirmation_id
        return result

    res = _call_backend(args, direct)
    _emit_cash_flow_reconcile(res, args.json)
    return res


def cmd_cash_flow_duplicates(args):
    """Fresh read-only expected-key duplicate audit."""

    def direct():
        from src.storage import create_storage

        return create_storage().audit_cash_flow_duplicates(
            account=getattr(args, "account", None),
        )

    result = _call_backend(args, direct)
    _dump(result, bool(getattr(args, "json", False)))
    return result


def _cash_flow_effect_components():
    from src import config
    from src.app.cash_flow_effect_service import CashFlowEffectService
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    from src.storage import create_storage

    store = CashFlowEffectStore()
    store.assert_cutover(config.get("cash_flow.effects.cutover_date"))
    storage = create_storage()
    return storage, store, CashFlowEffectService(storage=storage, store=store)


def cmd_cash_flow_effects_init(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow effects init requires --confirm")

    def direct():
        from src import config
        from src.app.cash_flow_effect_service import CashFlowEffectService
        from src.app.cash_flow_effect_store import CashFlowEffectStore, parse_strict_iso_date
        from src.storage import create_storage

        path = CashFlowEffectStore.resolve_db_path()
        if path.exists():
            raise RuntimeError(
                f"cash-flow effect database already exists; init cannot rebaseline: {path}"
            )
        configured = config.get("cash_flow.effects.cutover_date")
        if not configured:
            raise RuntimeError(
                "set cash_flow.effects.cutover_date in the unified config "
                "before initialization"
            )
        if parse_strict_iso_date(
            configured,
            label="configured cash_flow.effects.cutover_date",
        ) != parse_strict_iso_date(args.cutover_date, label="cutover_date"):
            raise RuntimeError(
                "configured cash_flow.effects.cutover_date differs from init argument"
            )
        storage = create_storage()
        flows = CashFlowEffectService.load_authoritative_cash_flows(storage)
        holdings = storage.get_cash_holdings_fresh()
        store = CashFlowEffectStore.initialize(
            cutover_date=args.cutover_date,
            db_path=path,
        )
        service = CashFlowEffectService(storage=storage, store=store)
        initialized = service.initialize_from_snapshot(
            flows=flows,
            holdings=holdings,
        )
        return {
            "success": True,
            "integrity": store.integrity_check(),
            **initialized,
        }

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_review(args):
    def direct():
        _, _, service = _cash_flow_effect_components()
        return service.review(account=getattr(args, "account", None))

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_scan(args):
    def direct():
        from src import config
        from src.app.operation_state import OperationStateStore

        # Preflight before effects-store construction, locks, and the FX retry handler.
        if config.get_storage_backend() == "sqlite":
            path = OperationStateStore.resolve_db_path_read_only(data_dir=config.peek_data_dir())
            OperationStateStore.assert_no_unmigrated_legacy_db(path)
        storage, store, service = _cash_flow_effect_components()
        fx_backfill = None
        if getattr(storage, "backend_name", None) == "sqlite":
            from src.app.cash_flow_api_service import CashFlowApiError, CashFlowApiService
            from src.app.operation_state._base import LegacyMigrationRequiredError

            api = CashFlowApiService(storage=storage, effect_store=store, effect_service=service)
            api._preflight_operation_store_ready()
            try:
                fx_backfill = api.reconcile_pending_fx(
                    account=getattr(args, "account", None), actor="mino_effects_scan", run_scan=False,
                )
            except CashFlowApiError as exc:
                if exc.code != "ACCOUNT_ARCHIVED":
                    raise
                logging.getLogger(__name__).warning("Pending FX backfill skipped for archived account")
            except (LegacyMigrationRequiredError, config.ConfigEnvConflictError, ValueError):
                raise
            except Exception:
                logging.getLogger(__name__).warning("Pending FX backfill deferred", exc_info=True)
        try:
            result = service.scan(
                account=getattr(args, "account", None),
                enqueue_receipts=True,
            )
        except Exception:
            try:
                _dispatch_effect_receipts(store)
            except Exception:
                logging.getLogger(__name__).exception("Cash Flow error receipt dispatch failed")
            raise
        result = dict(result)
        if fx_backfill:
            result["fx_backfill"] = fx_backfill
        result["receipts"] = _dispatch_effect_receipts(store)
        return result

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def _admin_build_futu_posting(args):
    ref = getattr(args, "futu_entry_ref", None)
    at = getattr(args, "futu_posted_at", None)
    posted_date = getattr(args, "posted_date", None)
    arrival_confirmed = bool(getattr(args, "arrival_confirmed", False))

    if at is not None:
        if posted_date is not None:
            raise ValueError("--futu-posted-at and --posted-date cannot be combined")
        if not str(ref or "").strip() or not str(at).strip():
            raise ValueError("--futu-entry-ref and --futu-posted-at must be provided together as non-empty values")
        return {"reference": str(ref).strip(), "posted_at": str(at).strip()}
    if posted_date is not None:
        date.fromisoformat(str(posted_date).strip())
        payload: dict[str, Any] = {
            "posted_date": str(posted_date).strip(),
            "arrival_confirmed": arrival_confirmed,
        }
        if ref is not None and str(ref).strip():
            payload["reference"] = str(ref).strip()
        return payload
    if arrival_confirmed:
        raise ValueError("--arrival-confirmed requires --posted-date")
    if ref is not None:
        raise ValueError("--futu-entry-ref requires --futu-posted-at or --posted-date")
    return None


def _admin_resolve_external_action(args):
    raw = getattr(args, "external_action", None)
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        raise ValueError(
            "--external-action cannot be empty; omit it for pure Futu effects or provide a valid action"
        )
    allowed = {"accept_current", "restore", "apply_delta", "already_reflected"}
    if cleaned not in allowed:
        raise ValueError(f"unsupported --external-action {raw!r}")
    return cleaned


def _verify_admin_effect_account(
    store,
    effect_id: str,
    expected_account: str | None,
    *,
    require_account: bool = False,
) -> tuple[dict[str, Any], bool]:
    if require_account and not str(expected_account or "").strip():
        raise ValueError("--account is required to verify cash-flow effect ownership before preview or confirm")
    effect = store.get_effect(effect_id)
    if not effect:
        raise KeyError(f"cash-flow effect not found: {effect_id}")
    if expected_account is not None:
        cleaned = str(expected_account).strip()
        if not cleaned or str(effect.get("account") or "") != cleaned:
            raise KeyError(f"cash-flow effect not found in account {cleaned!r}: {effect_id}")
        return effect, True
    return effect, False


def _pending_effect_receipts_status(store) -> dict[str, Any]:
    pending_count = 0
    try:
        pending_count = len(store.list_pending_receipts(limit=1000))
    except Exception:
        pending_count = 0
    return {
        "dispatched": False,
        "pending_count": pending_count,
        "dispatch_command": "mino admin audit receipts dispatch --confirm",
        "note": "single-effect action does not dispatch receipts; run batch dispatch or scan with separate authorization",
    }


def _enrich_admin_effect_preview(preview: dict[str, Any], *, account_verified: bool) -> dict[str, Any]:
    from src.cli.commands.cash_flow import _build_effect_target_changes

    target_changes, actual_delta = _build_effect_target_changes(preview)
    enriched = dict(preview)
    enriched["account_verified"] = account_verified
    enriched["target_changes"] = target_changes
    enriched["actual_delta"] = actual_delta
    if not account_verified:
        warnings = list(enriched.get("warnings") or [])
        warnings.append(
            "account ownership was not verified because --account was omitted; pass --account A to verify ownership"
        )
        enriched["warnings"] = warnings
    return enriched


def cmd_cash_flow_effects_list(args):
    def direct():
        from src import config
        from src.app.cash_flow_effect_service import CashFlowEffectService
        from src.app.cash_flow_effect_store import CashFlowEffectStore
        from src.domain.incidents import sanitize_error_reason, sanitize_scan_scope

        raw_account = getattr(args, "account", None)
        use_all = bool(getattr(args, "all_accounts", False))
        if raw_account is not None and use_all:
            raise ValueError("--account and --all are mutually exclusive")
        if raw_account is None and not use_all:
            raise ValueError("cash-flow effects list requires --account ID or explicit --all")
        if raw_account is not None and not str(raw_account).strip():
            raise ValueError("--account must be a non-empty account ID")
        req_account = None if use_all else str(raw_account).strip()
        scope = "all" if use_all else "account"

        db_path = CashFlowEffectStore.resolve_db_path()
        if not db_path.exists():
            return {
                "success": True,
                "scope": scope,
                "account": req_account,
                "effects": [],
                "scan_runs": [],
            }
        store = CashFlowEffectStore(db_path=db_path, read_only=True)
        configured_cutover = config.get("cash_flow.effects.cutover_date")
        if configured_cutover not in (None, ""):
            store.assert_cutover(configured_cutover)
        service = CashFlowEffectService(storage=None, store=store)
        effects, warnings = service.list_effects_offline_readonly(
            account=req_account,
            latest_only=not bool(args.all_versions),
        )
        scan_runs = [
            {
                "scan_run_id": row.get("scan_run_id"),
                "scope": sanitize_scan_scope(row.get("scope")),
                "status": row.get("status"),
                "started_at": row.get("started_at"),
                "completed_at": row.get("completed_at"),
                "error_reason": sanitize_error_reason(row.get("error")),
            }
            for row in store.list_recent_scans(limit=10, account=req_account)
        ]
        payload: dict[str, Any] = {
            "success": True,
            "scope": scope,
            "account": req_account,
            "effects": effects,
            "scan_runs": scan_runs,
        }
        if warnings:
            payload["warnings"] = warnings
        return payload

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_show(args):
    def direct():
        _, store, _ = _cash_flow_effect_components()
        effect, account_verified = _verify_admin_effect_account(
            store,
            args.effect_id,
            getattr(args, "account", None),
        )
        payload: dict[str, Any] = {
            "success": True,
            "account_verified": account_verified,
            "effect": effect,
            "events": store.list_events(args.effect_id),
        }
        if not account_verified:
            payload["warnings"] = [
                "account ownership was not verified because --account was omitted; pass --account A to verify ownership"
            ]
        return payload

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_preview(args):
    def direct():
        _, store, service = _cash_flow_effect_components()
        _, account_verified = _verify_admin_effect_account(
            store,
            args.effect_id,
            getattr(args, "account", None),
            require_account=True,
        )
        action = _admin_resolve_external_action(args)
        futu_posting = _admin_build_futu_posting(args)
        preview = service.preview(
            args.effect_id,
            external_action=action,
            historical_apply=bool(args.historical_apply),
            require_explicit_manual_action=True,
            entry_surface="admin",
            **({"futu_posting": futu_posting} if futu_posting is not None else {}),
        )
        return _enrich_admin_effect_preview(preview, account_verified=account_verified)

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def _dispatch_effect_receipts(store):
    from src.app.cash_flow_effect_receipt_service import (
        CashFlowEffectReceiptService,
    )

    return CashFlowEffectReceiptService(store=store).dispatch_pending()


def cmd_cash_flow_effects_confirm(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow effects confirm requires --confirm")

    def direct():
        _, store, service = _cash_flow_effect_components()
        _, account_verified = _verify_admin_effect_account(
            store,
            args.effect_id,
            getattr(args, "account", None),
            require_account=True,
        )
        action = _admin_resolve_external_action(args)
        futu_posting = _admin_build_futu_posting(args)
        result = service.confirm(
            args.effect_id,
            preview_hash=args.preview_hash,
            confirm=True,
            external_action=action,
            historical_apply=bool(args.historical_apply),
            require_explicit_manual_action=True,
            entry_surface="admin",
            **({"futu_posting": futu_posting} if futu_posting is not None else {}),
        )
        result = dict(result)
        result["account_verified"] = account_verified
        result["receipts"] = _pending_effect_receipts_status(store)
        return result

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_record_only(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow effects record-only requires --confirm")

    def direct():
        _, store, service = _cash_flow_effect_components()
        result = service.record_only(args.effect_id, confirm=True)
        result = dict(result)
        result["receipts"] = _pending_effect_receipts_status(store)
        return result

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_retry(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow effects retry requires --confirm")

    def direct():
        _, store, service = _cash_flow_effect_components()
        result = service.retry(args.effect_id, confirm=True)
        result = dict(result)
        result["receipts"] = _pending_effect_receipts_status(store)
        return result

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_audit(args):
    def direct():
        _, _, service = _cash_flow_effect_components()
        return service.audit(account=args.account)

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_recover(args):
    is_apply = bool(getattr(args, "apply", False))
    is_confirm = bool(getattr(args, "confirm", False))
    if is_apply and not is_confirm:
        raise SystemExit("cash-flow effects recover --apply requires --confirm")

    def direct():
        _, _, service = _cash_flow_effect_components()
        return service.recover(
            args.effect_id,
            dry_run=not is_apply,
            confirm=is_confirm,
        )

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_resolve_legacy_applying(args):
    is_confirm = bool(getattr(args, "confirm", False))
    is_dry_run = bool(getattr(args, "dry_run", False)) or not is_confirm

    def direct():
        _, _, service = _cash_flow_effect_components()
        return service.resolve_legacy_applying(
            args.effect_id,
            decision=args.decision,
            reason=args.reason,
            observed_snapshot_digest=getattr(args, "observed_snapshot_digest", None),
            observed_balance=getattr(args, "observed_balance", None),
            dry_run=is_dry_run,
            confirm=is_confirm and not bool(getattr(args, "dry_run", False)),
        )

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_backup(args):
    if not bool(args.confirm):
        raise SystemExit("cash-flow effects backup requires --confirm")

    def direct():
        _, store, _ = _cash_flow_effect_components()
        return store.backup(args.output)

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_cash_flow_effects_audit_timestamp(args):
    """Explicit local maintenance; never use service fallback or a scan."""
    if not bool(getattr(args, "no_service", False)):
        raise SystemExit("audit-timestamp requires explicit --no-service on the deployment host")
    if args.apply and (not args.confirm or not args.backup):
        raise SystemExit("audit-timestamp --apply requires --confirm and --backup")
    if not args.apply and (args.confirm or args.backup):
        raise SystemExit("--confirm/--backup are only valid with --apply")

    def direct():
        from src.maintenance.cash_flow_audit_timestamp import CashFlowAuditTimestampRecovery
        from src.storage import create_storage

        recovery = CashFlowAuditTimestampRecovery(storage=create_storage())
        if args.apply:
            return recovery.apply(
                account=args.account, plan=json.loads(Path(args.plan_file).read_text()),
                confirm=True, backup=args.backup,
            )
        plan = recovery.plan(account=args.account)
        # Plans contain private record identities. Never overwrite an approved
        # plan, and do not expose it through ordinary CLI stdout.
        descriptor = os.open(args.plan_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(plan, stream, ensure_ascii=False, indent=2)
            stream.write(chr(10))
        return {"success": True, "plan_file": args.plan_file,
                "plan_digest": plan["plan_digest"],
                "eligible": len(plan["candidates"]), "skipped": len(plan["skipped"]),
                "workflow_writes": 0}

    result = _call_backend(args, direct)
    _dump(result, args.json)
    return result


def cmd_compensation_list(args):
    from src.app.compensation_service import CompensationService

    try:
        service = CompensationService(read_only=True)
    except TypeError:
        service = CompensationService()
    tasks = service.list_tasks(include_resolved=bool(args.include_resolved))
    result = {"success": True, "count": len(tasks), "tasks": tasks}
    _dump(result, args.json)
    return result


def cmd_compensation_retry(args):
    if not bool(args.confirm):
        raise SystemExit("compensation retry requires --confirm")
    from src.service.application import PortfolioService

    result = _call_backend(
        args,
        lambda: PortfolioService().portfolio.compensation.retry(args.task_id, confirm=True),
    )
    _dump(result, args.json)
    return result


def _apply_execution_mode(args):
    """Resolve --execution service|direct, legacy service flags, and --price-timeout."""
    from src import config

    execution = getattr(args, "execution", None)
    explicit_no_service = bool(getattr(args, "no_service", False))
    explicit_require_service = bool(getattr(args, "require_service", False))
    if execution is not None:
        if execution == "direct" and explicit_require_service:
            raise ValueError("--execution direct conflicts with --require-service")
        if execution == "service" and explicit_no_service:
            raise ValueError("--execution service conflicts with --no-service")
        args.no_service = execution == "direct"
        args.require_service = execution == "service"
    elif not explicit_no_service and not explicit_require_service:
        cfg_exec = str(config.get("service.execution") or config.get("cli.execution") or "").strip().lower()
        if cfg_exec == "direct":
            args.no_service = True
            args.require_service = False
        elif cfg_exec == "service":
            args.no_service = False
            args.require_service = True

    if getattr(args, "service_timeout", None) is None:
        args.service_timeout = config.get_float("service.timeout", 0.5) or 0.5
    price_timeout = getattr(args, "price_timeout", None)
    if price_timeout is not None:
        args.timeout = int(price_timeout)
    elif getattr(args, "timeout", None) is None:
        args.timeout = 30
    return args


def _validate_single_account_flag(raw_account: Any, *, flag_name: str = "--account") -> str:
    text = str(raw_account or "").strip()
    if not text:
        raise ValueError(f"{flag_name} is required")
    if "," in text:
        raise ValueError(f"{flag_name} must specify a single account ID, got {raw_account!r}")
    return text


def _validate_explicit_nav_date(raw_date: Any) -> str:
    text = str(raw_date or "").strip()
    if not text or text == "auto":
        raise ValueError("--nav-date (YYYY-MM-DD) is required")
    date.fromisoformat(text)
    return text


def cmd_nav_summary(args):
    _apply_execution_mode(args)
    account = _validate_single_account_flag(getattr(args, "account", None))
    nav_date = getattr(args, "nav_date", None)
    if nav_date is not None:
        nav_date = _validate_explicit_nav_date(nav_date)

    from src.time_utils import bj_today

    effective_nav_date = nav_date or bj_today().isoformat()

    def bundle_kwargs():
        kwargs = {
            "account": account,
            "nav_date": effective_nav_date,
            "price_timeout": int(args.timeout),
            "dry_run": True,
            "confirm": False,
            "overwrite_existing": True,
            "use_bulk_persist": False,
        }
        if getattr(args, "run_id", None):
            kwargs["run_id"] = args.run_id
        return kwargs

    def via_service(client):
        return _daily_parts_from_bundle(client.daily_report_bundle(**bundle_kwargs()))

    def direct():
        from src.service.application import PortfolioService

        return _daily_parts_from_bundle(PortfolioService().daily_report_bundle(**bundle_kwargs()))

    nav_result, distribution_result = _service_or_fallback(
        args,
        via_service,
        direct,
        allow_fallback=not bool(getattr(args, "require_service", False)),
    )
    success = bool(nav_result.get("success")) and bool(distribution_result.get("success"))
    payload = {
        "success": success,
        "read_only": True,
        "command": "nav-summary",
        "account": account,
        "dry_run": True,
        "nav": nav_result,
        "distribution": distribution_result,
    }
    payload_run_id = nav_result.get("run_id") or getattr(args, "run_id", None)
    if payload_run_id:
        payload["run_id"] = payload_run_id
    if not success:
        payload["status"] = "failed"
    _emit_daily(payload, args.json)
    return payload


def cmd_nav_record(args):
    _apply_execution_mode(args)
    if not bool(args.dry_run) and not bool(args.confirm):
        raise SystemExit("nav record write requires --confirm. Re-run without --write for dry-run.")

    raw_account = getattr(args, "account", None)
    account_omitted = not str(raw_account or "").strip()
    if bool(args.overwrite):
        if account_omitted:
            return {
                "success": False,
                "status": "failed",
                "error_code": "NAV_OVERWRITE_SCOPE_INVALID",
                "error": "NAV overwrite requires one explicit --account and one explicit --nav-date",
            }
        account = _validate_single_account_flag(raw_account)
        nav_date_val = getattr(args, "nav_date", None)
        if not str(nav_date_val or "").strip() or str(nav_date_val).strip() == "auto":
            return {
                "success": False,
                "status": "failed",
                "error_code": "NAV_OVERWRITE_SCOPE_INVALID",
                "error": "NAV overwrite requires one explicit --account and one explicit --nav-date",
            }
        _validate_explicit_nav_date(nav_date_val)
        if not bool(args.dry_run) and not str(getattr(args, "expected_plan_sha256", None) or "").strip():
            return {
                "success": False,
                "status": "failed",
                "error_code": "NAV_OVERWRITE_PLAN_REQUIRED",
                "error": "NAV overwrite write requires --expected-plan-sha256 from overwrite preview",
            }
    else:
        if not account_omitted:
            account = _validate_single_account_flag(raw_account)
        else:
            account = _default_account(None)

    def _build_kwargs(acct):
        kwargs = {
            "account": acct,
            "price_timeout": int(args.timeout),
            "dry_run": bool(args.dry_run),
            "confirm": bool(args.confirm),
            "overwrite_existing": bool(args.overwrite),
            "use_bulk_persist": bool(getattr(args, "use_bulk_persist", False)),
        }
        if getattr(args, "nav_date", None):
            kwargs["nav_date"] = args.nav_date
        if getattr(args, "run_id", None):
            kwargs["run_id"] = args.run_id
        if getattr(args, "reason", None) is not None:
            kwargs["reason"] = args.reason
        if getattr(args, "expected_plan_sha256", None) is not None:
            kwargs["expected_plan_sha256"] = args.expected_plan_sha256
        return kwargs

    def via_service(client):
        return client.record_nav(**_build_kwargs(account))

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().record_nav(**_build_kwargs(None if account_omitted else account))

    res = _service_or_fallback(args, via_service, direct, allow_fallback=False)
    if account_omitted and isinstance(res, dict):
        res = dict(res)
        res["resolved_default_account"] = True
        res["resolved_account"] = account
        warnings = list(res.get("warnings") or [])
        warnings.append(
            f"account omitted; resolved default account '{account}'; "
            f"please migrate to explicit `--account {account}`"
        )
        res["warnings"] = warnings
    _dump(res, args.json)
    return res


def cmd_daily(args):
    _apply_execution_mode(args)
    if not bool(args.dry_run) and not bool(args.confirm):
        raise SystemExit("daily write requires --confirm. Re-run without --write for dry-run.")

    from src import config

    raw_account = getattr(args, "account", None)
    if bool(args.overwrite):
        if not str(raw_account or "").strip() or "," in str(raw_account):
            return {
                "success": False,
                "status": "failed",
                "error_code": "NAV_OVERWRITE_SCOPE_INVALID",
                "error": "NAV overwrite requires one explicit --account and one explicit --nav-date",
            }
        nav_date_val = getattr(args, "nav_date", None)
        if not str(nav_date_val or "").strip() or str(nav_date_val).strip() == "auto":
            return {
                "success": False,
                "status": "failed",
                "error_code": "NAV_OVERWRITE_SCOPE_INVALID",
                "error": "NAV overwrite requires one explicit --account and one explicit --nav-date",
            }
        _validate_explicit_nav_date(nav_date_val)
        if not bool(args.dry_run) and not str(getattr(args, "expected_plan_sha256", None) or "").strip():
            return {
                "success": False,
                "status": "failed",
                "error_code": "NAV_OVERWRITE_PLAN_REQUIRED",
                "error": "NAV overwrite write requires --expected-plan-sha256 from overwrite preview",
            }

    account = raw_account or config.get_account()

    def _bundle_kwargs():
        bundle_kwargs = {
            "account": account,
            "price_timeout": int(args.timeout),
            "dry_run": bool(args.dry_run),
            "confirm": bool(args.confirm),
            "overwrite_existing": bool(args.overwrite),
            "use_bulk_persist": bool(getattr(args, "use_bulk_persist", False)),
        }
        if getattr(args, "nav_date", None):
            bundle_kwargs["nav_date"] = args.nav_date
        if getattr(args, "run_id", None):
            bundle_kwargs["run_id"] = args.run_id
        if getattr(args, "reason", None) is not None:
            bundle_kwargs["reason"] = args.reason
        if getattr(args, "expected_plan_sha256", None) is not None:
            bundle_kwargs["expected_plan_sha256"] = args.expected_plan_sha256
        return bundle_kwargs

    def via_service(client):
        return _daily_parts_from_bundle(client.daily_report_bundle(**_bundle_kwargs()))

    def direct():
        from src.service.application import PortfolioService

        return _daily_parts_from_bundle(PortfolioService().daily_report_bundle(**_bundle_kwargs()))

    nav_result, distribution_result = _service_or_fallback(
        args, via_service, direct, allow_fallback=False
    )
    success = bool(nav_result.get("success")) and bool(distribution_result.get("success"))
    payload = {
        "success": success,
        "command": "daily",
        "account": account,
        "dry_run": bool(args.dry_run),
        "nav": nav_result,
        "distribution": distribution_result,
    }
    payload_run_id = nav_result.get("run_id") or getattr(args, "run_id", None)
    if payload_run_id:
        payload["run_id"] = payload_run_id
    if not success:
        payload["status"] = "failed"
    _emit_daily(payload, args.json)
    return payload


def cmd_nav_close(args):
    _apply_execution_mode(args)
    from src.app.account_service import normalize_accounts
    from src.app.nav_account_scope import resolve_nav_accounts

    raw_account = getattr(args, "account", None)
    use_all = bool(getattr(args, "all_accounts", False))
    if raw_account is not None and use_all:
        return {
            "success": False,
            "status": "failed",
            "error_code": "INVALID_SCOPE",
            "error": "--account and --all are mutually exclusive",
            "items": [],
        }
    if raw_account is None and not use_all:
        return {
            "success": False,
            "status": "failed",
            "error_code": "INVALID_SCOPE",
            "error": "nav-close requires either --account ID[,ID...] or --all",
            "items": [],
        }

    selected_accounts = None
    single_account = None
    if raw_account is not None:
        parsed = normalize_accounts(raw_account)
        if not parsed:
            return {
                "success": False,
                "status": "failed",
                "error_code": "INVALID_SCOPE",
                "error": "--account must contain at least one non-empty account ID",
                "items": [],
            }
        if len(parsed) == 1:
            single_account = parsed[0]
        else:
            selected_accounts = parsed

    try:
        resolve_nav_accounts(selected_accounts, account=single_account)
    except ValueError as exc:
        result = {
            "success": False,
            "status": "invalid_account_scope",
            "error_code": "NAV_ACCOUNT_SCOPE_REJECTED",
            "error": str(exc),
            "items": [],
        }
        _dump(result, bool(args.json))
        return result

    nav_date = getattr(args, "nav_date", None)
    allow_non_bday = bool(getattr(args, "allow_non_business_day", False))
    if allow_non_bday and (not str(nav_date or "").strip() or str(nav_date).strip() == "auto"):
        return {
            "success": False,
            "status": "failed",
            "error_code": "INVALID_ARGUMENTS",
            "error": "--allow-non-business-day requires an explicit --nav-date",
            "items": [],
        }
    if nav_date is not None:
        nav_date = _validate_explicit_nav_date(nav_date)

    valuation_ref = getattr(args, "valuation_ref", None)
    if valuation_ref is not None:
        if use_all or single_account is None or not nav_date:
            return {
                "success": False,
                "status": "failed",
                "error_code": "INVALID_ARGUMENTS",
                "error": "--valuation-ref requires one explicit --account and one explicit --nav-date",
                "items": [],
            }

    if bool(args.overwrite):
        if use_all or single_account is None or not nav_date:
            return {
                "success": False,
                "status": "failed",
                "error_code": "NAV_OVERWRITE_SCOPE_INVALID",
                "error": "NAV overwrite requires one explicit --account and one explicit --nav-date",
                "items": [],
            }
        if not bool(args.dry_run) and not str(getattr(args, "expected_plan_sha256", None) or "").strip():
            return {
                "success": False,
                "status": "failed",
                "error_code": "NAV_OVERWRITE_PLAN_REQUIRED",
                "error": "NAV overwrite write requires --expected-plan-sha256 from overwrite preview",
                "items": [],
            }

    if not bool(args.dry_run) and not bool(args.confirm):
        raise SystemExit("nav-close write requires --confirm. Re-run without --write for dry-run.")

    def job_kwargs():
        kwargs = {
            "account": single_account,
            "accounts": selected_accounts,
            "nav_date": nav_date,
            "price_timeout": int(args.timeout),
            "dry_run": bool(args.dry_run),
            "confirm": bool(args.confirm),
            "overwrite_existing": bool(args.overwrite),
            "use_bulk_persist": False,
            "sync_futu_cash_mmf": False,
            "force_non_business_day": allow_non_bday,
            "run_id": getattr(args, "run_id", None),
            "valuation_ref": valuation_ref,
            "reason": getattr(args, "reason", None),
            "expected_plan_sha256": getattr(args, "expected_plan_sha256", None),
        }
        if raw_account is not None:
            kwargs["allow_named_nav_disabled"] = True
        return {key: value for key, value in kwargs.items() if value is not None}

    def via_service(client):
        return client.daily_nav_job(**job_kwargs())

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().daily_nav_job(**job_kwargs())

    res = _service_or_fallback(args, via_service, direct, allow_fallback=False)
    if args.json:
        _dump(res, True)
    else:
        _print_daily_job(res)
    return res


def cmd_daily_job(args):
    _apply_execution_mode(args)
    from src.app.account_service import normalize_accounts
    from src.app.nav_account_scope import resolve_nav_accounts

    try:
        resolve_nav_accounts(getattr(args, "accounts", None), account=getattr(args, "account", None))
    except ValueError as exc:
        result = {"success": False, "status": "invalid_account_scope",
                  "error_code": "NAV_ACCOUNT_SCOPE_REJECTED", "error": str(exc), "items": []}
        _dump(result, bool(args.json))
        return result
    if bool(args.overwrite):
        explicit_raw = getattr(args, "accounts", None)
        if explicit_raw is None:
            explicit_raw = getattr(args, "account", None)
        explicit_accounts = normalize_accounts(explicit_raw)
        nav_date_val = getattr(args, "nav_date", None)
        if (
            not explicit_accounts
            or len(explicit_accounts) != 1
            or not str(nav_date_val or "").strip()
            or str(nav_date_val).strip() == "auto"
        ):
            result = {
                "success": False,
                "status": "failed",
                "error_code": "NAV_OVERWRITE_SCOPE_INVALID",
                "error": (
                    "NAV overwrite requires exactly one explicit account and one explicit nav_date; "
                    "batch or implicit-date overwrite is forbidden"
                ),
                "items": [],
            }
            _dump(result, bool(args.json))
            return result
        if not bool(args.dry_run) and not str(getattr(args, "expected_plan_sha256", None) or "").strip():
            result = {
                "success": False,
                "status": "failed",
                "error_code": "NAV_OVERWRITE_PLAN_REQUIRED",
                "error": "NAV overwrite write requires --expected-plan-sha256 from overwrite preview",
                "items": [],
            }
            _dump(result, bool(args.json))
            return result
    if not bool(args.dry_run) and not bool(args.confirm):
        raise SystemExit("daily-job write requires --confirm. Re-run without --write for dry-run.")
    if not bool(args.dry_run) and (
        getattr(args, "now_utc", None) is not None or getattr(args, "run_date", None) is not None
    ):
        raise SystemExit("daily-job write refuses external clock override (--now-utc/--run-date).")

    def job_kwargs():
        kwargs = {
            "account": getattr(args, "account", None),
            "accounts": getattr(args, "accounts", None),
            "nav_date": getattr(args, "nav_date", None),
            "run_date": getattr(args, "run_date", None),
            "price_timeout": int(args.timeout),
            "dry_run": bool(args.dry_run),
            "confirm": bool(args.confirm),
            "overwrite_existing": bool(args.overwrite),
            "use_bulk_persist": bool(args.use_bulk_persist),
            "sync_futu_cash_mmf": bool(args.sync_futu_cash_mmf),
            "force_non_business_day": bool(args.force_non_business_day),
            "run_id": getattr(args, "run_id", None),
            "valuation_ref": getattr(args, "valuation_ref", None),
            "reason": getattr(args, "reason", None),
            "expected_plan_sha256": getattr(args, "expected_plan_sha256", None),
        }
        if bool(getattr(args, "include_disabled_accounts", False)):
            kwargs["include_disabled_accounts"] = True
        if getattr(args, "sync_futu_dry_run", None) is not None:
            kwargs["sync_futu_dry_run"] = bool(args.sync_futu_dry_run)
        if bool(getattr(args, "scheduled_morning", False)) or os.environ.get("MINO_SCHEDULED_MORNING") == "1":
            kwargs["scheduled_morning"] = True
        if getattr(args, "futu_sync_accounts", None):
            kwargs["futu_sync_accounts"] = getattr(args, "futu_sync_accounts")
        env_failed_futu = os.environ.get("MINO_FAILED_FUTU_ACCOUNTS", "").strip()
        if env_failed_futu:
            kwargs["pre_failed_futu_accounts"] = [a.strip() for a in env_failed_futu.split(",") if a.strip()]
        if getattr(args, "now_utc", None):
            kwargs["now_utc"] = getattr(args, "now_utc")
        return {key: value for key, value in kwargs.items() if value is not None}

    def via_service(client):
        return client.daily_nav_job(**job_kwargs())

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().daily_nav_job(**job_kwargs())

    res = _service_or_fallback(args, via_service, direct, allow_fallback=False)
    if args.json:
        _dump(res, True)
    else:
        _print_daily_job(res)
    return res


def cmd_nav_duplicates(args):
    def via_service(client):
        return client.audit_nav_history_duplicates(account=getattr(args, "account", None))

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().audit_nav_history_duplicates(account=getattr(args, "account", None))

    res = _service_or_fallback(
        args,
        via_service,
        direct,
        allow_fallback=True,
        bypass_on_local_storage_override=True,
    )
    _dump(res, args.json)
    return res


def cmd_nav_coverage(args):
    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().get_nav_coverage(
            account=getattr(args, "account", None),
            accounts=getattr(args, "accounts", None),
            run_date=getattr(args, "run_date", None),
            now_utc=getattr(args, "now_utc", None),
        )

    res = _call_backend(args, direct)
    _dump(res, bool(getattr(args, "json", False)))
    return res


def cmd_nav_holdings_evidence(args):
    action = getattr(args, "evidence_cmd", None)
    account = getattr(args, "account", None)

    def direct():
        from src.service.application import PortfolioService

        svc = PortfolioService()
        if action == "list":
            return svc.list_historical_holdings_evidence(account=account)
        if action == "inspect":
            return svc.inspect_historical_holdings_evidence(
                account=account,
                digest=str(getattr(args, "digest", "")),
            )
        if action == "submit":
            file_path = Path(str(getattr(args, "file", ""))).expanduser()
            payload = json.loads(file_path.read_text(encoding="utf-8"))
            apply_mode = bool(getattr(args, "apply", False))
            confirm = bool(getattr(args, "confirm", False))
            return svc.submit_historical_holdings_evidence(
                account=account,
                payload=payload,
                dry_run=not apply_mode,
                confirm=confirm,
            )
        return {"success": False, "error": f"unknown action: {action}"}

    res = _call_backend(args, direct)
    _dump(res, bool(getattr(args, "json", False)))
    return res


def cmd_nav_recover(args):
    dry_run = bool(getattr(args, "dry_run", True))
    confirm = bool(getattr(args, "confirm", False))
    if not dry_run and not confirm:
        raise SystemExit("nav-recover write requires --confirm. Re-run without --write for dry-run.")
    if not dry_run and (
        getattr(args, "now_utc", None) is not None or getattr(args, "run_date", None) is not None
    ):
        raise SystemExit("nav-recover write refuses external clock override (--now-utc/--run-date).")

    def direct():
        from src.service.application import PortfolioService

        raw_dates = getattr(args, "date", None)
        target_dates = [raw_dates] if isinstance(raw_dates, str) else list(raw_dates or [])
        return PortfolioService().recover_nav_gaps(
            account=str(args.account),
            dry_run=dry_run,
            confirm=confirm,
            automatic=bool(getattr(args, "automatic", False)),
            target_dates=target_dates or None,
            max_days_per_batch=getattr(args, "max_days_per_batch", None),
            allow_agent_supplement=not bool(getattr(args, "no_agent_supplement", False)),
            run_date=getattr(args, "run_date", None),
            now_utc=getattr(args, "now_utc", None),
        )

    res = _call_backend(args, direct)
    _dump(res, bool(getattr(args, "json", False)))
    return res


def cmd_nav_recovery_policy(args):
    action = getattr(args, "recovery_policy_cmd", "status")
    account = str(args.account)

    if action == "set-coverage-start":
        apply_mode = bool(getattr(args, "apply", False))
        confirm = bool(getattr(args, "confirm", False))
        if confirm and not apply_mode:
            return {
                "success": False,
                "status": "invalid_arguments",
                "code": "INVALID_ARGUMENTS",
                "error": "--confirm requires --apply; omit both for dry-run preview",
            }
        if apply_mode and not confirm:
            raise SystemExit(
                "nav-recovery set-coverage-start write requires --confirm. "
                "Re-run without --apply for dry-run."
            )

    def direct():
        from src.service.application import PortfolioService

        svc = PortfolioService()
        if action == "status":
            return svc.get_account_recovery_policy(account=account)
        if action in {"enable", "disable"}:
            return svc.set_account_recovery_policy(
                account=account,
                enabled=(action == "enable"),
                actor="mino_cli",
                reason=getattr(args, "reason", None),
            )
        if action == "set-coverage-start":
            apply_mode = bool(getattr(args, "apply", False))
            confirm = bool(getattr(args, "confirm", False))
            return svc.set_account_coverage_start_date(
                account=account,
                coverage_start_date=getattr(args, "date", None),
                clear=bool(getattr(args, "clear", False)),
                dry_run=not apply_mode,
                confirm=confirm,
                actor="mino_cli",
                reason=getattr(args, "reason", None),
            )
        return {"success": False, "error": f"unknown nav-recovery action: {action}"}

    res = _call_backend(args, direct)
    _dump(res, bool(getattr(args, "json", False)))
    return res


def cmd_schedule(args):
    action = getattr(args, "schedule_cmd", "status")

    def direct():
        from src.service.application import PortfolioService

        svc = PortfolioService()
        if action == "status":
            return svc.get_schedule_status(persist_state=False)
        if action == "enable":
            return svc.enable_daily_nav_schedule()
        if action == "disable":
            return svc.disable_daily_nav_schedule()
        return {"success": False, "error": f"unknown schedule action: {action}"}

    res = _call_backend(args, direct)
    _dump(res, bool(getattr(args, "json", False)))
    return res


def cmd_nav_evidence_prepare_historical(args):
    if bool(args.write) and (
        not bool(args.confirm) or not str(args.expected_digest or "").strip()
    ):
        raise SystemExit(
            "historical evidence write requires --confirm and --expected-digest"
        )
    source_valuation_ref = (
        str(getattr(args, "source_valuation_ref", None) or "").strip() or None
    )
    if source_valuation_ref is None:
        missing_flags = [
            flag
            for flag, attr in (
                ("--source-run-id", "source_run_id"),
                ("--expected-holdings-digest", "expected_holdings_digest"),
                ("--expected-cash-flow-fingerprint", "expected_cash_flow_fingerprint"),
                ("--source-effect-store-revision", "source_effect_store_revision"),
                ("--valuation-as-of", "valuation_as_of"),
                ("--usdcny", "usdcny"),
                ("--hkdcny", "hkdcny"),
            )
            if not str(getattr(args, attr, None) or "").strip()
        ]
        if missing_flags:
            raise SystemExit(
                "missing required arguments when --source-valuation-ref is not provided: "
                + ", ".join(missing_flags)
            )
    raw_lookback = getattr(args, "allow_prior_fund_nav_days", 0)
    allow_prior_fund_nav_days = 0 if raw_lookback is None else int(raw_lookback)

    from src.service.application import PortfolioService

    result = _call_backend(
        args,
        lambda: PortfolioService().prepare_historical_nav_valuation_evidence(
            account=args.account,
            nav_date=args.nav_date,
            source_run_id=args.source_run_id,
            expected_holdings_digest=args.expected_holdings_digest,
            expected_cash_flow_fingerprint=(
                args.expected_cash_flow_fingerprint
            ),
            source_effect_store_revision=args.source_effect_store_revision,
            valuation_as_of=args.valuation_as_of,
            usdcny=args.usdcny,
            hkdcny=args.hkdcny,
            source_valuation_ref=source_valuation_ref,
            allow_prior_fund_nav_days=allow_prior_fund_nav_days,
            write=bool(args.write),
            confirm=bool(args.confirm),
            expected_digest=args.expected_digest,
        ),
    )
    _dump(result, bool(args.json))
    return result


def cmd_config_inspect(args):
    from src import config

    raw_key = getattr(args, "key", None)
    raw_keys = getattr(args, "keys", None)
    include_all = bool(getattr(args, "all_keys", False))

    provided = [
        flag
        for flag, active in (
            ("--key", raw_key is not None),
            ("--keys", raw_keys is not None),
            ("--all", include_all),
        )
        if active
    ]
    if len(provided) > 1:
        return {
            "success": False,
            "code": "INVALID_ARGUMENTS",
            "error": f"options are mutually exclusive: {', '.join(provided)}",
        }

    migration_warnings: list[dict[str, Any]] = []
    keys = None
    if raw_key is not None:
        keys = [item.strip() for item in str(raw_key).split(",") if item.strip()]
    elif raw_keys is not None:
        keys = [item.strip() for item in str(raw_keys).split(",") if item.strip()]
        migration_warnings.append(
            {
                "code": "DEPRECATED_FLAG",
                "flag": "--keys",
                "replacement": "--key",
                "message": "--keys is a compatibility alias; migrate to --key K[,K...]",
            }
        )

    res = config.inspect_config(keys=keys, include_all=include_all, redact=True)
    if migration_warnings and isinstance(res, dict):
        res = dict(res)
        res["warnings"] = [*list(res.get("warnings") or ()), *migration_warnings]
    _dump(res, args.json)
    return res


def cmd_instance(args):
    """Offline local instance identity and resolved paths (never infers service online)."""
    import socket
    from src import config
    import yaml

    issues: list[dict[str, Any]] = []
    try:
        version_text = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip() or "unknown"
    except OSError:
        version_text = "unknown"

    try:
        hostname = socket.gethostname() or "unknown"
    except OSError:
        hostname = "unknown"

    install_dir = str(REPO_ROOT)

    try:
        config_file_path = config.get_config_file()
        config_file_str = str(config_file_path)
        config_file_exists = config_file_path.exists()
    except config.ConfigEnvConflictError as exc:
        return {
            "success": False,
            "code": exc.code,
            "error": str(exc),
            "version": version_text,
            "hostname": hostname,
            "install_dir": install_dir,
            "config_file": "unknown",
            "issues": [exc.as_issue()],
        }

    if config_file_exists:
        try:
            config._load_structured_config(config_file_path)
        except (OSError, ValueError, json.JSONDecodeError, yaml.YAMLError):
            return {
                "success": False,
                "code": "INVALID_CONFIG_FILE",
                "error": "config file is unreadable or invalid",
                "config_file": config_file_str,
            }

    data_dir_str: str = "unknown"
    data_dir_ok = False
    try:
        data_dir_str = str(config.peek_data_dir())
        data_dir_ok = True
    except (ValueError, config.ConfigEnvConflictError) as exc:
        issues.append({"key": "data.dir", "error": str(exc)})

    backend_str: str = "unknown"
    backend_ok = False
    try:
        backend_str = config.get_storage_backend()
        backend_ok = True
    except (ValueError, config.ConfigEnvConflictError) as exc:
        issues.append({"key": "storage.backend", "error": str(exc)})

    db_path_val: Any = "unknown"
    if backend_ok:
        if backend_str == "sqlite":
            if data_dir_ok or config._key_explicitly_set("storage.sqlite.path"):
                try:
                    db_path_val = str(config.get_sqlite_db_path())
                except (ValueError, config.ConfigEnvConflictError) as exc:
                    db_path_val = "unknown"
                    issues.append({"key": "storage.sqlite.path", "error": str(exc)})
            else:
                db_path_val = "unknown"
        else:
            db_path_val = None

    default_account: str = "unknown"
    default_account_source: str = "unknown"
    try:
        acct_val, acct_src = config.get_with_source("account", "default")
        default_account = str(acct_val) if acct_val not in (None, "") else "unknown"
        default_account_source = str(acct_src)
    except (ValueError, config.ConfigEnvConflictError) as exc:
        issues.append({"key": "account", "error": str(exc)})

    result = {
        "success": True,
        "read_only": True,
        "offline": True,
        "service_online_inferred": False,
        "version": version_text,
        "hostname": hostname,
        "install_dir": install_dir,
        "config_file": config_file_str,
        "config_file_exists": config_file_exists,
        "data_dir": data_dir_str,
        "storage_backend": backend_str,
        "db_path": db_path_val,
        "default_account": default_account,
        "default_account_source": default_account_source,
        "issues": issues,
    }
    _dump(result, args.json)
    return result


def _futu_sdk():
    for module in ("futu", "moomoo"):
        try:
            return __import__(module)
        except Exception:
            pass
    return None


def cmd_ls(args):
    from src import config
    import yaml

    config_file = config.get_config_file()
    if config_file.exists():
        try:
            config._load_structured_config(config_file)
        except (OSError, ValueError, json.JSONDecodeError, yaml.YAMLError):
            result = {
                "success": False,
                "config_file": str(config_file),
                "error": "config file is unreadable or invalid",
            }
            _dump(result, args.json)
            return result
    account, account_source = config.get_with_source("account", "default")
    quality_accounts, quality_source = config.get_with_source("quality.accounts", [])
    profiles, profiles_source = config.get_with_source("futu.profiles", {})
    if isinstance(quality_accounts, str):
        quality_accounts = quality_accounts.split(",")
    if not isinstance(quality_accounts, (list, tuple)):
        quality_accounts = []
    quality_names = [str(item).strip() for item in quality_accounts if str(item).strip()]
    futu_names = sorted(str(item) for item in profiles) if isinstance(profiles, dict) else []
    sdk = _call_backend(args, _futu_sdk) if futu_names else None
    next_steps = ["mino admin config doctor"]
    if not config_file.exists():
        next_steps.insert(0, "mino admin config init")
    if quality_names:
        next_steps.append("mino admin config quality-preflight")
    if futu_names:
        next_steps.append("mino admin config futu-preflight")
    result = {
        "success": True,
        "config_file": str(config_file),
        "config_file_exists": config_file.exists(),
        "account": {"value": account, "source": account_source},
        "quality_accounts": {"values": quality_names, "source": quality_source},
        "futu_accounts": {"values": futu_names, "source": profiles_source},
        "futu_sdk": {
            "importable": sdk is not None if futu_names else None,
            "module": sdk.__name__ if sdk else None,
            "version": str(getattr(sdk, "__version__", "unknown")) if sdk else None,
        },
        "next_steps": next_steps,
    }
    if args.json:
        _dump(result, True)
    else:
        print(f"Config: {config_file} ({'present' if config_file.exists() else 'missing'})")
        print(f"Account: {account} ({account_source})")
        print(f"Quality accounts: {', '.join(quality_names) or 'none'} ({quality_source})")
        print(f"Futu accounts: {', '.join(futu_names) or 'none'} ({profiles_source})")
        if futu_names:
            print(f"Futu SDK: {sdk.__name__} {getattr(sdk, '__version__', 'unknown')}" if sdk else "Futu SDK: unavailable in this Python")
        print("Next: " + " → ".join(next_steps))
    return result


def _anchor_cli_path(raw: str | Path) -> Path:
    """Anchor a CLI path against caller CWD resolving symlink/.. in parent without dereferencing leaf."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    if path.name and path.name not in (".", ".."):
        return path.parent.resolve(strict=False) / path.name
    return path.resolve(strict=False)


def _resolve_repo_path(raw: str | Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path.resolve(strict=False)


def _beijing_today_iso() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


_INHERITED_ENV_ALIAS_PAIRS = (
    ("MINO_CONFIG_FILE", "PORTFOLIO_CONFIG_FILE"),
    ("MINO_DATA_DIR", "PM_DATA_DIR"),
    ("MINO_SQLITE_DB_PATH", "PM_SQLITE_DB_PATH"),
    ("MINO_CASH_FLOW_EFFECTS_DB_PATH", "PM_CASH_FLOW_EFFECTS_DB_PATH"),
    ("MINO_OPERATION_STATE_DB_PATH", "PM_OPERATION_STATE_DB_PATH"),
    ("MINO_WEB_STATE_DIR", "PM_WEB_STATE_DIR"),
)


def _check_inherited_env_alias_conflicts(base_env: dict[str, str] | os._Environ) -> str | None:
    """Enforce the exact raw-value MINO_*/PM_* dual-alias conflict rule from src/config.py."""
    for canonical_key, legacy_key in _INHERITED_ENV_ALIAS_PAIRS:
        c_val = base_env.get(canonical_key)
        l_val = base_env.get(legacy_key)
        if c_val not in (None, "") and l_val not in (None, "") and c_val != l_val:
            return (
                f"Conflicting environment variables {canonical_key}={c_val!r} and "
                f"{legacy_key}={l_val!r}; unset the legacy alias or align both values exactly."
            )
    return None


def _env_pair_raw(base_env: dict[str, str] | os._Environ, canonical_key: str, legacy_key: str) -> str:
    c_val = base_env.get(canonical_key)
    if c_val not in (None, ""):
        return str(c_val)
    l_val = base_env.get(legacy_key)
    if l_val not in (None, ""):
        return str(l_val)
    return ""


def _build_personal_config_contents(
    *,
    account: str,
    cutover_date: str | None,
    manual_only: bool,
    data_dir: str | None,
    web_state_dir: str | None,
    web_port: int | None,
    cli_db_path: str | None = None,
    inherited_env: dict[str, str] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    import yaml
    from src.app.account_group_service import validate_account_slug
    from src.app.cash_flow_effect_store import parse_strict_iso_date
    from src.web.config import DEFAULT_PORT

    slug = validate_account_slug(account)
    if cutover_date is not None and str(cutover_date).strip() != "":
        parsed_date = parse_strict_iso_date(cutover_date, label="cutover_date")
    else:
        parsed_date = parse_strict_iso_date(_beijing_today_iso(), label="cutover_date")
    parsed_cutover = parsed_date.isoformat()
    start_year = parsed_date.year

    # Evaluate against the caller's inherited environment (which remains active after this CLI exits),
    # preserving exact raw path strings (including trailing spaces and symlink/.. traversal semantics).
    base_env = os.environ if inherited_env is None else inherited_env
    env_data_dir = _env_pair_raw(base_env, "MINO_DATA_DIR", "PM_DATA_DIR")
    env_web_state = _env_pair_raw(base_env, "MINO_WEB_STATE_DIR", "PM_WEB_STATE_DIR")

    cli_data_dir = str(data_dir) if data_dir not in (None, "") else ""
    cli_web_state = str(web_state_dir) if web_state_dir not in (None, "") else ""

    raw_data_dir = cli_data_dir if cli_data_dir != "" else env_data_dir
    raw_web_state = cli_web_state if cli_web_state != "" else env_web_state

    if raw_data_dir != "":
        anchored_data = _resolve_repo_path(raw_data_dir)
        yaml_data_dir = str(anchored_data)
        custom_data_dir: str | None = str(anchored_data)
    else:
        anchored_data = _anchor_cli_path("~/.mino/data")
        yaml_data_dir = "~/.mino/data"
        custom_data_dir = None

    if raw_web_state != "":
        anchored_web = _resolve_repo_path(raw_web_state)
        yaml_web_state = str(anchored_web)
        custom_web_state_dir: str | None = str(anchored_web)
    else:
        anchored_web = _anchor_cli_path("~/.mino/web")
        yaml_web_state = "~/.mino/web"
        custom_web_state_dir = None

    resolved_data = anchored_data.resolve(strict=False)
    resolved_web = anchored_web.resolve(strict=False)
    if resolved_web == resolved_data or resolved_data in resolved_web.parents:
        raise ValueError("web.state_dir 不得等于或位于业务数据目录 data.dir 内部")

    eff_port = DEFAULT_PORT if web_port is None else int(web_port)
    if isinstance(web_port, bool) or not (1 <= eff_port <= 65535):
        raise ValueError("web.port 必须为 1..65535 的整数")

    env_db_overrides: dict[str, str] = {}
    override_conflicts: list[str] = []

    # Active MINO_DATA_DIR / PM_DATA_DIR / MINO_WEB_STATE_DIR / PM_WEB_STATE_DIR in inherited env
    # remain active after config init exits and override YAML data.dir / web.state_dir at runtime!
    effective_runtime_data = anchored_data
    if env_data_dir != "":
        resolved_env_data = _resolve_repo_path(env_data_dir)
        effective_runtime_data = resolved_env_data
        if cli_data_dir != "" and resolved_env_data != resolved_data:
            env_db_overrides["data_dir"] = str(resolved_env_data)
            override_conflicts.append(
                f"当前环境变量 MINO_DATA_DIR/PM_DATA_DIR={resolved_env_data} 会覆盖写入 config.yaml 的 data.dir={anchored_data}；"
                "请先清理该环境变量或改用一致目录，避免新配置仍命中旧数据目录"
            )
    if env_web_state != "":
        resolved_env_web = _resolve_repo_path(env_web_state)
        if cli_web_state != "" and resolved_env_web != resolved_web:
            env_db_overrides["web_state_dir"] = str(resolved_env_web)
            override_conflicts.append(
                f"当前环境变量 MINO_WEB_STATE_DIR/PM_WEB_STATE_DIR={resolved_env_web} 会覆盖写入 config.yaml 的 web.state_dir={anchored_web}；"
                "请先清理该环境变量或改用一致目录"
            )

    # Resolve actual effective 3-DB paths honoring inherited env DB overrides against effective_runtime_data
    env_sqlite = _env_pair_raw(base_env, "MINO_SQLITE_DB_PATH", "PM_SQLITE_DB_PATH")
    env_effects = _env_pair_raw(base_env, "MINO_CASH_FLOW_EFFECTS_DB_PATH", "PM_CASH_FLOW_EFFECTS_DB_PATH")
    env_op = _env_pair_raw(base_env, "MINO_OPERATION_STATE_DB_PATH", "PM_OPERATION_STATE_DB_PATH")

    eff_sqlite_path = _resolve_repo_path(env_sqlite) if env_sqlite != "" else (effective_runtime_data / "portfolio.sqlite3")
    if env_effects != "":
        eff_cand = Path(env_effects).expanduser()
        eff_effects_path = (
            eff_cand.resolve(strict=False)
            if eff_cand.is_absolute()
            else (effective_runtime_data / eff_cand).resolve(strict=False)
        )
    else:
        eff_effects_path = effective_runtime_data / "cash_flow_effects.sqlite3"
    eff_op_path = _resolve_repo_path(env_op) if env_op != "" else (effective_runtime_data / "mino_operation_state.sqlite3")

    if env_sqlite != "":
        env_db_overrides["sqlite_db_path"] = str(eff_sqlite_path)
        if eff_sqlite_path != (anchored_data / "portfolio.sqlite3").resolve(strict=False):
            override_conflicts.append(
                f"检测到外部主库覆盖 MINO_SQLITE_DB_PATH/PM_SQLITE_DB_PATH={eff_sqlite_path}，与待写入配置目录 {anchored_data} 不一致"
            )
    if cli_db_path not in (None, ""):
        resolved_cli_db = _resolve_repo_path(str(cli_db_path))
        if resolved_cli_db != (anchored_data / "portfolio.sqlite3").resolve(strict=False):
            if env_sqlite == "":
                eff_sqlite_path = resolved_cli_db
            env_db_overrides["cli_db_path"] = str(resolved_cli_db)
            override_conflicts.append(
                f"全局 --db-path={resolved_cli_db} 与待写入配置默认主库 {anchored_data / 'portfolio.sqlite3'} 不一致；请移除 --db-path 或保持路径一致"
            )
    if env_effects != "":
        env_db_overrides["effects_db_path"] = str(eff_effects_path)
        if eff_effects_path != (anchored_data / "cash_flow_effects.sqlite3").resolve(strict=False):
            override_conflicts.append(
                f"检测到外部 effects 库覆盖 MINO_CASH_FLOW_EFFECTS_DB_PATH/PM_CASH_FLOW_EFFECTS_DB_PATH={eff_effects_path}，与待写入配置目录 {anchored_data} 不一致"
            )
    if env_op != "":
        env_db_overrides["operation_state_db_path"] = str(eff_op_path)
        if eff_op_path != (anchored_data / "mino_operation_state.sqlite3").resolve(strict=False):
            override_conflicts.append(
                f"检测到无法持久化到 config.yaml 的覆盖 MINO_OPERATION_STATE_DB_PATH/PM_OPERATION_STATE_DB_PATH={eff_op_path}；请先清理该环境变量或改用统一 data_dir"
            )

    payload: dict[str, Any] = {
        "account": slug,
        "initial_value": 0,
        "start_year": start_year,
        "data": {"dir": yaml_data_dir},
        "storage": {
            "backend": "sqlite",
            "sqlite": {"path": ""},
        },
        "notifications": {
            "feishu": {"enabled": False},
        },
        "nav": {
            "accounts": [slug],
            "disable_runtime_validation": False,
        },
        "service": {
            "host": "127.0.0.1",
            "port": 8765,
            "url": "",
            "backup_quiesce": {"enabled": False},
            "lynx_api": {
                "enabled": False,
                "bind_host": "",
                "bind_port": 8766,
                "allowed_cidrs": [
                    "127.0.0.1/32",
                    "::1/128",
                    "100.64.0.0/10",
                ],
            },
        },
        "quality": {
            "read_token": "",
            "instance_id": "mino-local",
            "accounts": [slug],
            "onboarded": False,
        },
        "report": {
            "account_label": slug,
            "reports_dir": "reports",
            "publish_root": "../prototypes",
            "sync_futu_cash_mmf": False,
            "sync_futu_dry_run": True,
            "disable_nav_runtime_validation": False,
        },
        "futu": {
            "listener": {"mode": "off"},
            "profiles": {},
        },
        "holdings": {
            "change_monitor": {
                "enabled": False,
                "accounts": [],
                "coalesce_seconds": 2,
                "reconcile_interval_seconds": 60,
                "stale_seconds": 120,
            },
        },
        "cash_flow": {
            "effects": {
                "cutover_date": parsed_cutover,
                "db_path": "cash_flow_effects.sqlite3",
            },
        },
        "web": {
            "listen_host": "127.0.0.1",
            "port": eff_port,
            "allowed_cidrs": ["127.0.0.1/32", "::1/128"],
            "state_dir": yaml_web_state,
            "visible_accounts": [slug],
            "default_account": slug,
        },
        "finnhub_api_key": "",
        "feishu": {
            "agent": {"app_id": "", "open_id": ""},
            "listener": {"app_id": ""},
            "app_token": "",
            "connect_timeout": 5,
            "read_timeout": 30,
            "tables": {
                "holdings": "",
                "transactions": "",
                "nav_history": "",
                "cash_flow": "",
                "holdings_snapshot": "",
                "compensation_tasks": "",
                "schema_version": "",
            },
        },
    }
    rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True).encode("utf-8")
    summary = {
        "account": slug,
        "cutover_date": parsed_cutover,
        "manual_only": bool(manual_only or True),
        "storage_backend": "sqlite",
        "data_dir": str(anchored_data),
        "custom_data_dir": custom_data_dir,
        "sqlite_db_path": str(eff_sqlite_path),
        "effects_db_path": str(eff_effects_path),
        "operation_state_db_path": str(eff_op_path),
        "web_state_dir": str(anchored_web),
        "custom_web_state_dir": custom_web_state_dir,
        "web_visible_accounts": [slug],
        "web_default_account": slug,
        "web_port": eff_port,
        "futu_profiles": {},
        "env_db_overrides": env_db_overrides,
        "override_conflicts": override_conflicts,
    }
    return rendered, summary


def cmd_config_init(args):
    import shlex
    from src import config

    try:
        target = _anchor_cli_path(config.get_config_file())
    except config.ConfigEnvConflictError as exc:
        result = {"success": False, "code": exc.code, "status": "env_conflict", "error": str(exc)}
        _dump(result, args.json)
        return result

    inherited_env = getattr(args, "_inherited_path_env", None)
    alias_conflict = _check_inherited_env_alias_conflicts(
        os.environ if inherited_env is None else inherited_env
    )
    if alias_conflict is not None:
        result = {
            "success": False,
            "code": "CONFLICTING_ENV_CONFIGURATION",
            "status": "env_conflict",
            "config_file": str(target),
            "error": alias_conflict,
        }
        _dump(result, args.json)
        return result

    template = REPO_ROOT / "config.example.yaml"
    account_opt = getattr(args, "account", None)
    cutover_opt = getattr(args, "cutover_date", None)
    manual_only = bool(getattr(args, "manual_only", False))
    data_dir_opt = getattr(args, "init_data_dir", None)
    global_data_dir_opt = getattr(args, "data_dir", None)
    global_db_path_opt = getattr(args, "db_path", None)
    web_state_opt = getattr(args, "web_state_dir", None)
    web_port_opt = getattr(args, "web_port", None)

    if data_dir_opt and global_data_dir_opt:
        if _resolve_repo_path(data_dir_opt).resolve(strict=False) != _resolve_repo_path(global_data_dir_opt).resolve(strict=False):
            result = {
                "success": False,
                "code": "INVALID_CONFIG_INIT_ARGS",
                "status": "invalid_arguments",
                "config_file": str(target),
                "error": (
                    f"同时传入了不一致的 --init-data-dir={data_dir_opt!r} 与全局 --data-dir={global_data_dir_opt!r}；"
                    "请只传一个或保持两者一致"
                ),
            }
            _dump(result, args.json)
            return result

    parameterized = any(
        val is not None and val is not False
        for val in (
            account_opt,
            cutover_opt,
            manual_only,
            data_dir_opt,
            global_data_dir_opt,
            global_db_path_opt,
            web_state_opt,
            web_port_opt,
        )
    )

    planned_summary: dict[str, Any] | None = None
    rendered_contents: bytes | None = None
    if parameterized:
        try:
            rendered_contents, planned_summary = _build_personal_config_contents(
                account=str(account_opt or "main"),
                cutover_date=cutover_opt,
                manual_only=manual_only,
                data_dir=data_dir_opt or global_data_dir_opt,
                web_state_dir=web_state_opt,
                web_port=web_port_opt,
                cli_db_path=global_db_path_opt,
                inherited_env=inherited_env,
            )
        except Exception as exc:
            result = {
                "success": False,
                "code": getattr(exc, "code", "INVALID_CONFIG_INIT_ARGS"),
                "status": "invalid_arguments",
                "config_file": str(target),
                "error": str(exc),
            }
            _dump(result, args.json)
            return result

    default_personal_cfg = _anchor_cli_path("~/.mino/config.yaml")
    include_config_flag = bool(
        getattr(args, "config", None)
        or os.environ.get("MINO_CONFIG_FILE")
        or os.environ.get("PORTFOLIO_CONFIG_FILE")
        or target.resolve(strict=False) != default_personal_cfg.resolve(strict=False)
    )

    def _inspect_effective_existing_state(summary: dict[str, Any]) -> dict[str, Any]:
        eff_triplet = (
            ("portfolio_db", Path(summary["sqlite_db_path"])),
            ("effects_db", Path(summary["effects_db_path"])),
            ("operation_db", Path(summary["operation_state_db_path"])),
        )
        existing_dbs = [str(p) for _, p in eff_triplet if p.exists()]
        existing_labels = [label for label, p in eff_triplet if p.exists()]
        data_dir_path = Path(summary["data_dir"])
        legacy_op = (data_dir_path / "pm_operation_state.sqlite3").exists()
        conflicts = list(summary.get("override_conflicts") or ())
        return {
            "existing_dbs": existing_dbs,
            "existing_db_roles": existing_labels,
            "existing_ledger_detected": bool(existing_dbs),
            "partial_sqlite_state": bool(existing_dbs) and len(existing_dbs) < 3,
            "legacy_operation_state_db_detected": legacy_op,
            "env_db_overrides": dict(summary.get("env_db_overrides") or {}),
            "override_conflict": bool(conflicts),
            "conflict_reasons": conflicts,
        }

    _INTERNAL_SUMMARY_KEYS = {
        "custom_data_dir",
        "custom_web_state_dir",
        "env_db_overrides",
        "override_conflicts",
    }

    if target.exists() or target.is_symlink():
        result = {"success": True, "status": "unchanged", "config_file": str(target)}
    elif not args.apply:
        base_parts = ["mino"]
        if include_config_flag:
            base_parts.extend(["--config", str(target)])
        base_parts.extend(["admin", "config", "init"])
        if planned_summary is not None:
            existing_state = _inspect_effective_existing_state(planned_summary)
            cmd_parts = list(base_parts)
            cmd_parts.extend(["--account", str(planned_summary["account"])])
            cmd_parts.extend(["--cutover-date", str(planned_summary["cutover_date"])])
            if manual_only:
                cmd_parts.append("--manual-only")
            if planned_summary.get("custom_data_dir"):
                cmd_parts.extend(["--init-data-dir", str(planned_summary["custom_data_dir"])])
            if planned_summary.get("custom_web_state_dir"):
                cmd_parts.extend(["--web-state-dir", str(planned_summary["custom_web_state_dir"])])
            if web_port_opt is not None:
                cmd_parts.extend(["--web-port", str(planned_summary["web_port"])])
            cmd_parts.extend(["--apply", "--confirm"])
            public_planned = {
                k: v for k, v in planned_summary.items()
                if k not in _INTERNAL_SUMMARY_KEYS
            }
            result = {
                "success": not existing_state["override_conflict"],
                "status": "override_conflict" if existing_state["override_conflict"] else "preview",
                "config_file": str(target),
                "template": str(template),
                "next_step": " ".join(shlex.quote(p) for p in cmd_parts),
                "planned": public_planned,
                "logs_dir": str(_resolve_repo_path(config.peek_logs_dir())),
                "existing_state": existing_state,
            }
            if existing_state["override_conflict"]:
                result["code"] = "DB_OVERRIDE_CONFLICT"
                result["error"] = "; ".join(existing_state["conflict_reasons"])
        else:
            base_parts.extend(["--apply", "--confirm"])
            result = {
                "success": True,
                "status": "preview",
                "config_file": str(target),
                "template": str(template),
                "next_step": " ".join(shlex.quote(p) for p in base_parts),
            }
    elif not args.confirm:
        result = {"success": False, "status": "confirmation_required", "config_file": str(target)}
    elif planned_summary is not None and planned_summary.get("override_conflicts"):
        existing_state = _inspect_effective_existing_state(planned_summary)
        result = {
            "success": False,
            "code": "DB_OVERRIDE_CONFLICT",
            "status": "override_conflict",
            "config_file": str(target),
            "existing_state": existing_state,
            "error": "; ".join(existing_state["conflict_reasons"]),
        }
    else:
        temporary = None
        try:
            contents = rendered_contents if rendered_contents is not None else template.read_bytes()
            target.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
            with os.fdopen(descriptor, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(contents)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, target)
            except FileExistsError:
                result = {"success": False, "status": "already_exists", "config_file": str(target)}
                _dump(result, args.json)
                return result
            config.reload_config()
            doctor_parts = ["mino"]
            if include_config_flag:
                doctor_parts.extend(["--config", str(target)])
            doctor_parts.extend(["admin", "config", "doctor"])
            result = {
                "success": target.read_bytes() == contents,
                "status": "created",
                "config_file": str(target),
                "next_step": " ".join(shlex.quote(p) for p in doctor_parts),
            }
            if planned_summary is not None:
                result["planned"] = {
                    k: v for k, v in planned_summary.items()
                    if k not in _INTERNAL_SUMMARY_KEYS
                }
        except OSError as exc:
            result = {"success": False, "status": "write_failed", "config_file": str(target), "error": exc.strerror}
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
    _dump(result, args.json)
    return result


def cmd_config_doctor(args):
    from src import config

    res = config.validate_deploy_config(
        require_futu=bool(args.require_futu),
        require_quality=bool(args.require_quality),
        require_secure_feishu=bool(args.require_secure_feishu),
    )
    _dump(res, args.json)
    return res


def cmd_config_quality_preflight(args):
    from src import config

    issues = []
    try:
        token = config.get("quality.read_token")
    except config.FeishuCredentialConfigError as exc:
        issues.append(exc.as_issue())
        token = None
    if not token and not issues:
        issues.append({"key": "quality.read_token", "error": "missing quality read token"})
    try:
        qa_accounts, qa_source = config.resolve_quality_accounts_with_source()
    except (ValueError, config.ConfigEnvConflictError) as exc:
        issues.append({"key": "quality.accounts", "error": str(exc)})
    else:
        if qa_source.startswith("fallback:") or not qa_accounts:
            issues.append({"key": "quality.accounts", "error": "at least one quality account is required"})
    result = {"success": not issues, "issues": issues}
    _dump(result, args.json)
    return result


_SCHEDULED_ACCOUNT_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def resolve_scheduled_scope() -> dict[str, Any]:
    """Resolve explicit scheduled NAV and Futu account scopes without network or writes.

    NAV selection (``nav.accounts``) and Futu sync scope (``futu.profiles``) are
    resolved independently and never guess legacy private account names or expand
    to all database accounts.
    """
    from src import config
    import yaml

    config_file = config.get_config_file()
    config_file_exists = config_file.exists()
    if config_file_exists:
        try:
            config._load_structured_config(config_file)
        except (OSError, ValueError, json.JSONDecodeError, yaml.YAMLError) as exc:
            return {
                "success": False,
                "code": "INVALID_CONFIG_FILE",
                "error": f"config file is unreadable or invalid: {type(exc).__name__}",
                "read_only": True,
                "config_file": str(config_file),
                "config_file_exists": True,
                "nav_configured": False,
                "nav_accounts": [],
                "futu_configured": False,
                "futu_accounts": [],
                "issues": [{"key": "config.file", "error": "config file is unreadable or invalid"}],
            }

    issues: list[dict[str, str]] = []
    invalid_config = False

    nav_list, nav_err = config.parse_explicit_nav_accounts(config.get("nav.accounts"))
    if nav_err in ("missing", "empty"):
        issues.append({
            "key": "nav.accounts",
            "error": "nav.accounts is not explicitly configured",
        })
    elif nav_err == "invalid":
        invalid_config = True
        issues.append({
            "key": "nav.accounts",
            "error": "nav.accounts must be a non-empty list of non-blank account name strings",
        })
    else:
        bad_nav = [acct for acct in nav_list if not _SCHEDULED_ACCOUNT_SLUG_RE.match(acct)]
        if bad_nav:
            invalid_config = True
            issues.append({
                "key": "nav.accounts",
                "error": f"invalid account identifier(s) in nav.accounts: {', '.join(bad_nav)}",
            })

    raw_profiles = config.get("futu.profiles")
    futu_list: list[str] = []
    if raw_profiles is None:
        pass
    elif not isinstance(raw_profiles, dict):
        invalid_config = True
        issues.append({
            "key": "futu.profiles",
            "error": "futu.profiles must be a mapping keyed by account",
        })
    else:
        seen_futu: set[str] = set()
        for raw_key, entry in sorted(raw_profiles.items(), key=lambda item: str(item[0])):
            if (
                not isinstance(raw_key, str)
                or raw_key != raw_key.strip()
                or not _SCHEDULED_ACCOUNT_SLUG_RE.match(raw_key)
            ):
                invalid_config = True
                issues.append({
                    "key": f"futu.profiles.{raw_key!r}",
                    "error": f"invalid account identifier in futu.profiles: {raw_key!r}",
                })
                continue
            if not isinstance(entry, dict):
                invalid_config = True
                issues.append({
                    "key": f"futu.profiles.{raw_key}",
                    "error": f"futu.profiles.{raw_key} must be a mapping",
                })
                continue
            if raw_key not in seen_futu:
                seen_futu.add(raw_key)
                futu_list.append(raw_key)

    if invalid_config:
        return {
            "success": False,
            "code": "INVALID_SCHEDULED_SCOPE",
            "error": "; ".join(item["error"] for item in issues),
            "read_only": True,
            "config_file": str(config_file),
            "config_file_exists": config_file_exists,
            "nav_configured": False,
            "nav_accounts": [],
            "futu_configured": False,
            "futu_accounts": [],
            "issues": issues,
        }

    return {
        "success": True,
        "read_only": True,
        "config_file": str(config_file),
        "config_file_exists": config_file_exists,
        "nav_configured": bool(nav_list),
        "nav_accounts": nav_list,
        "futu_configured": bool(futu_list),
        "futu_accounts": futu_list,
        "issues": issues,
    }


def cmd_config_futu_preflight(args):
    """Read-only gate for all explicitly configured Futu profiles and OpenD endpoints."""
    from src import config

    issues = []
    sdk = _futu_sdk()
    if sdk is None:
        issues.append({"key": "futu.sdk", "error": "SDK is not importable in this interpreter"})

    raw_profiles = config.get("futu.profiles")
    profiles = {}
    if not isinstance(raw_profiles, dict) or not raw_profiles:
        issues.append({"key": "futu.profiles", "error": "no Futu profiles configured"})
    else:
        for account in sorted(str(key) for key in raw_profiles):
            try:
                profiles[account] = config.get_futu_account_settings(account)
            except (TypeError, ValueError):
                issues.append({"key": f"futu.profiles.{account}", "error": "invalid account mapping"})
        seen_acc_ids: dict[int, str] = {}
        duplicate_reported = False
        for account in sorted(profiles):
            acc_id = profiles[account]["acc_id"]
            if acc_id in seen_acc_ids:
                if not duplicate_reported:
                    issues.append({"key": "futu.profiles", "error": "duplicate broker account"})
                    duplicate_reported = True
            else:
                seen_acc_ids[acc_id] = account

    opend = []
    if sdk is not None and not issues:
        for host, port in sorted({(item["host"], item["port"]) for item in profiles.values()}):
            context = None
            try:
                context = sdk.OpenQuoteContext(host=host, port=port)
                code, state = context.get_global_state()
                ready = (
                    code == sdk.RET_OK
                    and isinstance(state, dict)
                    and state.get("program_status_type") == "READY"
                    and state.get("qot_logined") in (True, 1, "1")
                    and state.get("trd_logined") in (True, 1, "1")
                )
            except Exception:
                ready = False
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        ready = False
            opend.append({"host": host, "port": port, "ready": ready})
            if not ready:
                issues.append({"key": "futu.opend", "error": "OpenD is not login-ready"})

    result = {
        "success": not issues,
        "read_only": True,
        "sdk_version": str(getattr(sdk, "__version__", "unknown")) if sdk else None,
        "accounts": sorted(profiles),
        "opend": opend,
        "issues": issues,
    }
    _dump(result, args.json)
    return result


def cmd_quality_refresh(args):
    from src import config
    from src.service.application import PortfolioService

    try:
        configured_accounts, accounts_source = config.resolve_quality_accounts_with_source()
    except (ValueError, config.ConfigEnvConflictError) as exc:
        return {
            "success": False,
            "code": "INVALID_QUALITY_CONFIG",
            "error": str(exc),
        }
    warnings: list[dict[str, Any]] = [
        {
            "code": "DEPRECATED_COMMAND",
            "message": "mino admin job quality-refresh is a compatibility entrypoint; migrate to `mino quality refresh`",
        }
    ]
    raw_accounts = getattr(args, "accounts", None)
    if raw_accounts is not None:
        parsed = [item.strip().lower() for item in str(raw_accounts).split(",") if item.strip()]
        passed = list(dict.fromkeys(parsed))
        if not passed:
            return {
                "success": False,
                "code": "INVALID_ARGUMENTS",
                "error": "--accounts cannot be empty or delimiter-only",
            }
        if set(passed) != set(configured_accounts):
            return {
                "success": False,
                "code": "QUALITY_REFRESH_SCOPE_MISMATCH",
                "error": (
                    f"--accounts ({', '.join(passed)}) must match the full configured quality.accounts "
                    f"set ({', '.join(configured_accounts)}) to prevent replacing the report with an incomplete subset"
                ),
                "requested_accounts": passed,
                "configured_accounts": configured_accounts,
                "accounts_source": accounts_source,
            }
        target_accounts = passed
    else:
        target_accounts = configured_accounts

    result = _call_backend(
        args,
        lambda: PortfolioService().refresh_quality_status(accounts=target_accounts),
    )
    if isinstance(result, dict):
        result = dict(result)
        result["accounts_source"] = accounts_source
        existing_warnings = list(result.get("warnings") or [])
        result["warnings"] = [*existing_warnings, *warnings]
    _dump(result, args.json)
    return result


def cmd_report(args):
    if not bool(args.preview):
        raise SystemExit(
            "pm report is preview-only. Re-run with --preview, or use "
            "scripts/publish_daily_report.py for the official daily report."
        )

    def via_service(client):
        return client.generate_report(
            account=_default_account(args.account),
            report_type=args.type,
            price_timeout=args.timeout,
        )

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().generate_report(
            account=args.account,
            report_type=args.type,
            price_timeout=args.timeout,
        )

    res = _service_or_fallback(args, via_service, direct, allow_fallback=True)
    if isinstance(res, dict):
        res.setdefault("preview_only", True)
        res.setdefault("canonical_entrypoint", "scripts/publish_daily_report.py")
    _dump(res, args.json)
    return res


def cmd_init_nav(args):
    if not bool(args.confirm) and not bool(args.dry_run):
        raise SystemExit("init-nav write requires --confirm. Re-run with --dry-run or add --confirm.")

    def direct():
        from src.service.application import PortfolioService

        return PortfolioService().init_nav_history(
            date_str=args.date,
            price_timeout=args.timeout,
            dry_run=bool(args.dry_run),
            confirm=bool(args.confirm),
            use_bulk_persist=bool(args.use_bulk_persist),
            account=args.account,
        )

    res = _call_backend(args, direct)
    _dump(res, args.json)
    return res


def cmd_receipts_dispatch(args):
    if not bool(args.confirm):
        raise SystemExit("receipts dispatch requires --confirm")
    from src.app.nav_receipt_outbox_service import NavReceiptOutboxService
    from src.app.operation_receipt_outbox_service import OperationReceiptOutboxService
    from src.app.cash_flow_effect_receipt_service import CashFlowEffectReceiptService
    from src.app.cash_flow_effect_store import CashFlowEffectStore

    def dispatch_cash_effects():
        path = CashFlowEffectStore.resolve_db_path()
        if not path.exists():
            return {"success": True, "status": "not_activated", "attempted": 0}
        return CashFlowEffectReceiptService(store=CashFlowEffectStore(path)).dispatch_pending(
            limit=int(args.limit),
        )

    branches = {}
    for name, dispatch in (
        ("nav", lambda: NavReceiptOutboxService().dispatch_pending(limit=int(args.limit))),
        (
            "operations",
            lambda: OperationReceiptOutboxService().dispatch_pending(limit=int(args.limit)),
        ),
        ("cash_flow_effects", dispatch_cash_effects),
    ):
        try:
            branches[name] = dispatch()
        except Exception as exc:
            branches[name] = {
                "success": False,
                "error": str(exc) or exc.__class__.__name__,
            }
    result = {
        "success": all(bool(item.get("success")) for item in branches.values()),
        "branches": branches,
    }
    _dump(result, bool(args.json))
    return result


def cmd_receipts_resolve(args):
    if not bool(args.confirm):
        raise SystemExit("receipts resolve requires --confirm")
    from src.app.holdings_workflow_service import operator_context
    from src.app.operation_receipt_outbox_service import OperationReceiptOutboxService

    result = OperationReceiptOutboxService().resolve_unknown(
        receipt_key=args.receipt_key,
        decision=args.decision,
        operator_context=operator_context(command_mode="receipts_resolve"),
    )
    _dump(result, bool(args.json))
    return result


def cmd_storage_init(args):
    from src.storage.sqlite.backup import init_sqlite_storage

    backend = str(args.backend or "").strip().lower()
    if backend != "sqlite":
        res = {
            "success": False,
            "code": "UNSUPPORTED_STORAGE_BACKEND",
            "error": f"mino admin storage init only supports --backend sqlite, got {args.backend!r}",
        }
        _dump(res, bool(args.json))
        return res
    try:
        res = init_sqlite_storage(
            cutover_date=args.cutover_date,
            confirm=bool(args.confirm),
            require_configured_cutover=True,
        )
    except Exception as exc:
        res = {
            "success": False,
            "code": getattr(exc, "code", None) or type(exc).__name__,
            "error": str(exc),
        }
    _dump(res, bool(args.json))
    return res


def cmd_storage_export_readonly(args):
    from src.storage.sqlite.backup import export_readonly

    try:
        res = export_readonly(out_path=args.out)
    except Exception as exc:
        res = {
            "success": False,
            "code": getattr(exc, "code", None) or type(exc).__name__,
            "error": str(exc),
        }
    _dump(res, bool(args.json))
    return res


def _parse_finite_non_negative_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(
            f"timeout must be a finite non-negative number, got {raw!r}"
        )
    return value


def cmd_storage_backup(args):
    from src.storage.sqlite.backup import backup_consistent_recovery

    if args.mode != "consistent-recovery":
        res = {
            "success": False,
            "code": "UNSUPPORTED_BACKUP_MODE",
            "error": f"unsupported backup mode: {args.mode!r}",
        }
        _dump(res, bool(args.json))
        return res
    try:
        timeout = float(args.timeout)
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError(f"timeout must be a finite non-negative number, got {args.timeout!r}")
        res = backup_consistent_recovery(
            out_dir=args.out,
            quiesce_mode=args.quiesce_mode,
            timeout=timeout,
        )
    except Exception as exc:
        res = {
            "success": False,
            "code": getattr(exc, "code", None) or type(exc).__name__,
            "error": str(exc),
        }
    _dump(res, bool(args.json))
    return res


def cmd_storage_restore(args):
    from src.storage.sqlite.backup import restore_consistent_recovery

    verify_only = not bool(args.apply)
    try:
        res = restore_consistent_recovery(
            from_dir=args.from_dir,
            target_data_dir=args.target_data_dir,
            verify_only=verify_only,
            confirm=bool(args.confirm),
            expected_manifest_sha256=getattr(args, "expected_manifest_sha256", None),
        )
    except Exception as exc:
        res = {
            "success": False,
            "code": getattr(exc, "code", None) or type(exc).__name__,
            "error": str(exc),
        }
    _dump(res, bool(args.json))
    return res
