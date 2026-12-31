"""Shared Feishu Bitable event scope, file-subscription guard, allowlisted failure summaries, and SDK isolation (Items 11-13)."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
import hashlib
import json
import logging
import os
import re
import sys
from typing import Any, Iterable, Iterator, Optional

from src.process_lock import process_lock


VALID_EVENT_SCOPES: tuple[str, ...] = ("holdings", "holdings-and-cash-flow")

_SENSITIVE_FIELD_KEYS: frozenset[str] = frozenset({
    "app_id",
    "app_secret",
    "client_secret",
    "access_token",
    "tenant_access_token",
    "app_access_token",
    "user_access_token",
    "refresh_token",
    "authorization",
    "secret",
    "token",
    "password",
})

_SAFE_SCALAR_META_KEYS: frozenset[str] = frozenset({
    "kind",
    "file_token",
    "table_id",
    "event_type",
    "file_type",
    "subscription_event_type",
    "scope",
    "status",
    "lifecycle",
    "timestamp_utc",
    "started_at_utc",
    "exited_at_utc",
    "subscription_granularity",
    "shared_file_token",
    "holdings_table_id",
    "cash_flow_table_id",
    "exception_class",
    "reason",
})

_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9._:@+-]{1,128}$")
_SAFE_LOG_ID_SCALAR_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_ERROR_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_SAFE_EXCEPTION_CLASS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

_FORBIDDEN_TOKEN_PREFIXES: tuple[str, ...] = (
    "cli_",
    "t-",
    "u-",
    "sk-",
    "eyj",
    "bearer",
    "token",
    "secret",
)
_FORBIDDEN_TOKEN_SUBSTRINGS: tuple[str, ...] = (
    "bearer",
    "token",
    "secret",
    "app_id",
    "password",
)

_STAGE_FIXED_REASONS: dict[str, str] = {
    "config": "Feishu event configuration invalid",
    "target": "Feishu event target or credential configuration invalid",
    "adapter_init": "Feishu event adapter initialization failed",
    "lock": "Feishu event listener lock acquisition failed",
    "subscribe_response": "Feishu Bitable file subscription rejected by upstream API",
    "subscribe_runtime": "Feishu Bitable file subscription failed",
    "listen_runtime": "Feishu event listener exited with runtime error",
    "worker_cycle": "Feishu event background worker cycle failed",
    "monitor_worker": "Holdings change monitor worker cycle failed",
}

_STATIC_TARGET_ERROR_ALLOWLIST: frozenset[str] = frozenset({
    "missing holdings table reference",
    "missing cash_flow table reference",
    "bitable event target collision: app_id/file_token/table_id must be distinct",
    "bitable event targets must use one Feishu app_id",
    "bitable event listener requires at least one target",
    "bitable event target requires app_id/file_token/table_id",
    "missing feishu.listener.app_id",
    "missing feishu.listener.app_secret",
    "missing feishu.listener.app_secret for holdings event listener",
    "missing feishu.listener.app_secret for bitable event listener",
})


class ListenerAlreadyRunningError(RuntimeError):
    """Raised when an overlapping Feishu event listener already holds the target lock."""

    def __init__(self, *, lock_key: str) -> None:
        self.lock_key = lock_key
        super().__init__(
            f"LISTENER_ALREADY_RUNNING: overlapping Feishu event listener already holds {lock_key}; "
            "stop the existing listener instead of stacking overlapping listeners"
        )


class _DenyAllLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:  # noqa: ARG002
        return False


def _is_lark_logger_name(name: str) -> bool:
    lower = name.strip().lower()
    return (
        lower in {"lark", "lark_oapi", "lark-oapi"}
        or lower.startswith("lark.")
        or lower.startswith("lark_oapi.")
        or lower.startswith("lark-oapi.")
    )


@contextmanager
def suppress_lark_sdk_loggers(*, sdk_module: Any = None) -> Iterator[None]:
    """Isolate and silence all lark-oapi / Lark loggers (including ERROR and stderr handlers), restoring on exit."""
    target_names: set[str] = {"Lark", "lark", "lark_oapi", "lark_oapi.ws", "lark_oapi.core", "lark-oapi"}
    for existing_name in list(logging.Logger.manager.loggerDict.keys()):
        if isinstance(existing_name, str) and _is_lark_logger_name(existing_name):
            target_names.add(existing_name)

    loggers: list[logging.Logger] = [logging.getLogger(name) for name in sorted(target_names)]
    sdk_logger = getattr(sdk_module, "logger", None) if sdk_module is not None else None
    if isinstance(sdk_logger, logging.Logger) and sdk_logger not in loggers:
        loggers.append(sdk_logger)

    deny_filter = _DenyAllLogFilter()
    saved: list[tuple[logging.Logger, bool, bool, int, list[logging.Handler], list[Any]]] = []
    for lg in loggers:
        saved.append((lg, lg.disabled, lg.propagate, lg.level, list(lg.handlers), list(lg.filters)))
        lg.disabled = True
        lg.propagate = False
        lg.handlers = [logging.NullHandler()]
        lg.addFilter(deny_filter)

    try:
        yield
    finally:
        # Also silence any child lark logger newly created during SDK execution before restoring saved ones.
        saved_set = {lg for lg, *_ in saved}
        for existing_name in list(logging.Logger.manager.loggerDict.keys()):
            if isinstance(existing_name, str) and _is_lark_logger_name(existing_name):
                lg = logging.getLogger(existing_name)
                if lg not in saved_set:
                    lg.handlers = []
        for lg, disabled, propagate, level, handlers, filters in saved:
            lg.disabled = disabled
            lg.propagate = propagate
            lg.level = level
            lg.handlers = handlers
            lg.filters = filters


def resolve_event_scope(raw_scope: Any) -> str:
    """Strictly validate explicit event scope; never default, allow 'all', or guess from config."""
    text = str(raw_scope or "").strip().lower()
    if not text:
        raise ValueError(
            "--scope is required and must be one of: holdings, holdings-and-cash-flow"
        )
    if text not in VALID_EVENT_SCOPES:
        raise ValueError(
            f"unsupported event --scope {raw_scope!r}; expected one of: "
            f"{', '.join(VALID_EVENT_SCOPES)} (no default, no 'all', no cash-flow-only mode)"
        )
    return text


def _raw_target_fields(target: Any) -> dict[str, Any]:
    as_dict = getattr(target, "as_dict", None)
    base = dict(as_dict()) if callable(as_dict) else {}
    for field in ("app_id", "file_token", "table_id", "event_type"):
        if field not in base or base[field] in (None, ""):
            val = getattr(target, field, None)
            if val not in (None, ""):
                base[field] = str(val)
    return base


def collect_sensitive_event_values(
    *,
    targets: Iterable[Any] = (),
    extra_secrets: Iterable[Any] = (),
) -> tuple[list[str], set[str]]:
    """Collect configured/target/env secret strings (longest-first) and known safe target identifiers."""
    secrets: set[str] = set()
    safe_ids: set[str] = set()

    for target in targets:
        raw = _raw_target_fields(target)
        for key in ("app_id", "app_secret"):
            val = str(raw.get(key) or "").strip()
            if val and val != "***":
                secrets.add(val)
        for key in ("file_token", "table_id", "event_type"):
            val = str(raw.get(key) or "").strip()
            if val:
                safe_ids.add(val)

    for item in extra_secrets:
        val = str(item or "").strip()
        if val and val != "***":
            secrets.add(val)

    try:
        from src import config

        for cfg_key in (
            "feishu.listener.app_id",
            "feishu.listener.app_secret",
            "feishu.app_id",
            "feishu.app_secret",
            "feishu.user_access_token",
            "feishu.tenant_access_token",
        ):
            val = str(config.get(cfg_key, "") or "").strip()
            if val and val != "***":
                secrets.add(val)
    except Exception:
        pass

    for env_key, env_val in os.environ.items():
        upper_key = env_key.upper()
        if "FEISHU" in upper_key and any(
            marker in upper_key for marker in ("APP_ID", "SECRET", "TOKEN")
        ):
            val = str(env_val or "").strip()
            if val and val != "***":
                secrets.add(val)

    return sorted(secrets, key=len, reverse=True), safe_ids


def _overlaps_any_secret_slice(candidate: str, secrets: Iterable[str], *, min_len: int = 4) -> bool:
    """Return True if candidate matches or contains any full or >=min_len contiguous slice of any secret."""
    if not candidate:
        return False
    cand_lower = candidate.lower()
    for secret in secrets:
        if not secret:
            continue
        sec_lower = secret.lower()
        if sec_lower in cand_lower or cand_lower in sec_lower:
            return True
        if len(sec_lower) >= min_len:
            for idx in range(len(sec_lower) - min_len + 1):
                if sec_lower[idx : idx + min_len] in cand_lower:
                    return True
    return False


def safe_exception_class(exc: Optional[BaseException]) -> str:
    """Return an allowlisted safe exception class name without any exception message text."""
    if exc is None:
        return "Exception"
    name = str(type(exc).__name__ or "").strip()
    return name if _SAFE_EXCEPTION_CLASS_RE.fullmatch(name) else "Exception"


def validate_safe_response_code(value: Any) -> Optional[int]:
    """Accept ONLY a strict integer response code (non-bool, non-string, non-nested)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if -10**12 <= value <= 10**12:
        return int(value)
    return None


def validate_safe_log_id(
    value: Any,
    *,
    targets: Iterable[Any] = (),
    extra_secrets: Iterable[Any] = (),
    _precomputed_secrets: Optional[list[str]] = None,
) -> Optional[str]:
    """Validate an explicit log_id scalar strictly; omit on any token pattern, symbol, or secret slice overlap."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text != value:
        return None
    if not _SAFE_LOG_ID_SCALAR_RE.fullmatch(text):
        return None
    lower = text.lower()
    if lower.startswith(_FORBIDDEN_TOKEN_PREFIXES):
        return None
    if any(marker in lower for marker in _FORBIDDEN_TOKEN_SUBSTRINGS):
        return None
    secrets = (
        _precomputed_secrets
        if _precomputed_secrets is not None
        else collect_sensitive_event_values(targets=targets, extra_secrets=extra_secrets)[0]
    )
    if _overlaps_any_secret_slice(text, secrets, min_len=4):
        return None
    return text


def _validate_safe_scalar_meta(
    key: str,
    value: Any,
    *,
    secrets: list[str],
    safe_ids: set[str],
) -> Optional[str]:
    """Strictly validate an allowlisted metadata scalar string (never accepts nested dicts/lists or unsafe text)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text != value:
        return None
    if key in {"file_token", "table_id", "event_type", "shared_file_token", "holdings_table_id", "cash_flow_table_id"}:
        if text in safe_ids and _SAFE_IDENTIFIER_RE.fullmatch(text):
            return text
    if not _SAFE_IDENTIFIER_RE.fullmatch(text):
        if key == "reason" and text in set(_STAGE_FIXED_REASONS.values()):
            return text
        return None
    lower = text.lower()
    if lower.startswith(_FORBIDDEN_TOKEN_PREFIXES) or any(m in lower for m in _FORBIDDEN_TOKEN_SUBSTRINGS):
        return None
    if _overlaps_any_secret_slice(text, secrets, min_len=4):
        return None
    return text


def format_event_failure_summary(
    *,
    stage: str,
    error_code: str,
    exc: Optional[BaseException] = None,
    response_code: Any = None,
    log_id: Any = None,
    targets: Iterable[Any] = (),
    extra_secrets: Iterable[Any] = (),
) -> dict[str, Any]:
    """Build a strictly fixed-reason failure payload; NEVER emits upstream exception text or response.msg."""
    norm_code = (
        str(error_code).strip().upper()
        if isinstance(error_code, str) and _SAFE_ERROR_CODE_RE.fullmatch(str(error_code).strip().upper())
        else "EVENT_OPERATION_FAILED"
    )
    reason = _STAGE_FIXED_REASONS.get(stage, "Feishu event operation failed")
    safe_code = validate_safe_response_code(response_code)
    safe_lid = validate_safe_log_id(
        log_id,
        targets=targets,
        extra_secrets=extra_secrets,
    )
    exc_class = safe_exception_class(exc) if exc is not None else None

    parts: list[str] = []
    if safe_code is not None:
        parts.append(f"code={safe_code}")
    if safe_lid is not None:
        parts.append(f"log_id={safe_lid}")
    if exc_class is not None:
        parts.append(f"exception={exc_class}")
    error_text = f"{reason} ({', '.join(parts)})" if parts else reason

    out: dict[str, Any] = {
        "stage": stage,
        "code": norm_code,
        "reason": reason,
        "error": error_text,
    }
    if safe_code is not None:
        out["response_code"] = safe_code
    if safe_lid is not None:
        out["log_id"] = safe_lid
    if exc_class is not None:
        out["exception_class"] = exc_class
    return out


def classify_target_config_error(exc: BaseException) -> str:
    """Return an allowlisted static target-config error label or a fixed safe summary (never raw str(exc))."""
    from src.configuration.feishu_credentials import FeishuCredentialConfigError

    if isinstance(exc, FeishuCredentialConfigError):
        code = str(getattr(exc, "code", "") or "").strip()
        if _SAFE_ERROR_CODE_RE.fullmatch(code):
            return code
    raw = str(exc or "").strip()
    if raw in _STATIC_TARGET_ERROR_ALLOWLIST:
        return raw
    return format_event_failure_summary(
        stage="target",
        error_code="EVENT_TARGET_INVALID",
        exc=exc,
    )["error"]


def redact_target_payload(
    value: Any,
    *,
    targets: Iterable[Any] = (),
    extra_secrets: Iterable[Any] = (),
    _precomputed: tuple[list[str], set[str]] | None = None,
) -> Any:
    """Recursively redact sensitive fields and strictly validate safe-key scalars (no blind passthrough)."""
    precomputed = _precomputed
    if precomputed is None and (targets or extra_secrets):
        precomputed = collect_sensitive_event_values(
            targets=targets,
            extra_secrets=extra_secrets,
        )
    secrets, safe_ids = precomputed if precomputed is not None else ([], set())

    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            k_lower = str(k).lower()
            if k_lower == "app_id":
                configured = isinstance(v, str) and bool(v.strip())
                out["app_id"] = "***" if configured else None
                out.setdefault("app_id_configured", configured)
            elif k_lower in _SENSITIVE_FIELD_KEYS:
                out[k] = "***" if bool(v) else None
            elif k_lower == "code":
                valid_int = validate_safe_response_code(v)
                if valid_int is not None:
                    out[k] = valid_int
                elif isinstance(v, str) and _SAFE_ERROR_CODE_RE.fullmatch(v.strip()):
                    out[k] = v.strip()
                else:
                    out[k] = None
            elif k_lower == "response_code":
                out[k] = validate_safe_response_code(v)
            elif k_lower == "log_id":
                out[k] = validate_safe_log_id(
                    v,
                    targets=targets,
                    extra_secrets=extra_secrets,
                    _precomputed_secrets=secrets if precomputed is not None else None,
                )
            elif k_lower in _SAFE_SCALAR_META_KEYS:
                out[k] = _validate_safe_scalar_meta(
                    k_lower,
                    v,
                    secrets=secrets,
                    safe_ids=safe_ids,
                )
            else:
                out[k] = redact_target_payload(
                    v,
                    targets=targets,
                    extra_secrets=extra_secrets,
                    _precomputed=precomputed,
                )
        return out
    if isinstance(value, list):
        return [
            redact_target_payload(
                item,
                targets=targets,
                extra_secrets=extra_secrets,
                _precomputed=precomputed,
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return [
            redact_target_payload(
                item,
                targets=targets,
                extra_secrets=extra_secrets,
                _precomputed=precomputed,
            )
            for item in value
        ]
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped in safe_ids:
            return value
        lower = stripped.lower()
        if (
            lower.startswith(_FORBIDDEN_TOKEN_PREFIXES)
            or any(marker in lower for marker in _FORBIDDEN_TOKEN_SUBSTRINGS)
            or (secrets and _overlaps_any_secret_slice(stripped, secrets, min_len=4))
        ):
            return "***"
    return value


def target_to_dict(target: Any) -> dict[str, Any]:
    """Serialize an event target with sensitive app_id redacted (never reads extra config keys)."""
    raw = _raw_target_fields(target)
    safe_ids = {
        str(raw.get(k) or "").strip()
        for k in ("file_token", "table_id", "event_type")
        if str(raw.get(k) or "").strip()
    }
    raw_app_id = str(raw.get("app_id") or "").strip()
    secrets = [raw_app_id] if raw_app_id and raw_app_id != "***" else []
    redacted = redact_target_payload(raw, _precomputed=(secrets, safe_ids))
    if "app_id" not in redacted:
        redacted["app_id"] = None
        redacted["app_id_configured"] = False
    return redacted


def listener_lock_keys(targets: Iterable[Any]) -> list[str]:
    """Deterministic per-target lock keys with hashed app_id so overlapping listeners cannot stack or leak app_id."""
    keys: set[str] = set()
    for target in targets:
        raw = _raw_target_fields(target)
        app_id = str(raw.get("app_id") or "").strip()
        file_token = str(raw.get("file_token") or "").strip()
        table_id = str(raw.get("table_id") or "").strip()
        if app_id and file_token and table_id:
            app_fp = hashlib.sha256(app_id.encode("utf-8")).hexdigest()[:12]
            keys.add(f"feishu-events-listen:app_{app_fp}:{file_token}:{table_id}")
    return sorted(keys)


@contextmanager
def acquire_listener_locks(targets: Iterable[Any], *, data_dir: Any = None) -> Iterator[list[str]]:
    """Acquire exclusive non-blocking locks for all listener targets to prevent overlapping listeners."""
    keys = listener_lock_keys(targets)
    lock_kwargs = {"data_dir": data_dir} if data_dir is not None else {}
    with ExitStack() as stack:
        for key in keys:
            try:
                stack.enter_context(process_lock(key, blocking=False, quiesce=False, **lock_kwargs))
            except BlockingIOError as exc:
                raise ListenerAlreadyRunningError(lock_key=key) from exc
        yield keys


def _cash_flow_table_is_unconfigured() -> bool:
    """Return True ONLY when config file is valid and feishu.tables.cash_flow is genuinely absent/empty."""
    from src import config

    try:
        cfg_file = config.get_config_file()
        if cfg_file.exists():
            config._load_structured_config(cfg_file)
    except Exception:
        return False
    try:
        val, source = config.get_with_source("feishu.tables.cash_flow", None)
    except Exception:
        return False
    return source == "default" or not str(val or "").strip()


def check_holdings_file_subscription_scope(holdings_target: Any) -> Optional[dict[str, Any]]:
    """Verify whether subscribing the holdings Base file exceeds holdings-only authorization or collides.

    Blocks (with zero remote calls) when:
    1. `cash_flow` target is configured or config is malformed/unparseable -> fail closed.
    2. `cash_flow` and `holdings` share the same Base file (`file_token`) and the same `table_id` -> table collision.
    3. `cash_flow` and `holdings` share the same Base file (`file_token`) with different `table_id` -> exceeds holdings-only scope.
    Allows only when `cash_flow` is genuinely unconfigured or resides in a distinct Base file (`file_token`).
    """
    from src.app.cash_flow_event_service import CashFlowEventTarget

    try:
        cf_target = CashFlowEventTarget.from_config()
    except Exception as exc:
        if _cash_flow_table_is_unconfigured():
            return None
        exc_cls = safe_exception_class(exc)
        return {
            "code": "CASH_FLOW_TARGET_CONFIG_INVALID",
            "reason": "cash_flow_target_unparseable",
            "exception_class": exc_cls,
            "error": (
                "holdings-only subscription blocked: configured cash_flow event target could not be "
                f"resolved cleanly (exception={exc_cls}); fix cash_flow target config before subscribing"
            ),
            "holdings_target": target_to_dict(holdings_target),
        }

    h_raw = _raw_target_fields(holdings_target)
    cf_raw = _raw_target_fields(cf_target)
    h_token = str(h_raw.get("file_token") or "").strip()
    h_table = str(h_raw.get("table_id") or "").strip()
    cf_token = str(cf_raw.get("file_token") or "").strip()
    cf_table = str(cf_raw.get("table_id") or "").strip()

    if h_token and cf_token and h_token == cf_token:
        if h_table == cf_table:
            return {
                "code": "BITABLE_TARGET_COLLISION",
                "reason": "bitable_target_collision",
                "shared_file_token": h_token,
                "holdings_table_id": h_table,
                "cash_flow_table_id": cf_table,
                "holdings_target": target_to_dict(holdings_target),
                "cash_flow_target": target_to_dict(cf_target),
                "error": (
                    "holdings-only subscription blocked: holdings and cash_flow targets collide on "
                    f"file_token={h_token} table_id={h_table}; fix duplicate table configuration"
                ),
            }
        return {
            "code": "SUBSCRIPTION_SCOPE_EXCEEDS_AUTHORIZATION",
            "reason": "shared_base_file_exceeds_holdings_scope",
            "shared_file_token": h_token,
            "holdings_table_id": h_table,
            "cash_flow_table_id": cf_table,
            "holdings_target": target_to_dict(holdings_target),
            "cash_flow_target": target_to_dict(cf_target),
            "error": (
                "holdings-only subscription blocked: Feishu Drive Bitable subscription is file-level "
                f"and file_token={h_token} is shared with the configured cash_flow table; "
                "authorize combined scope (holdings-and-cash-flow) or separate Base files"
            ),
        }
    return None


def _sanitize_subscription_item(
    item: dict[str, Any],
    *,
    file_token: str,
    targets: list[Any],
    extra_secrets: Iterable[Any],
    secrets: list[str],
    safe_ids: set[str],
) -> dict[str, Any]:
    """Rebuild a subscription result item strictly from allowlisted fields (never echoes raw error text)."""
    succeeded = bool(item.get("success"))
    if succeeded:
        safe_resp = redact_target_payload(
            item.get("response"),
            targets=targets,
            extra_secrets=extra_secrets,
            _precomputed=(secrets, safe_ids),
        )
        return {
            "success": True,
            "file_token": file_token,
            "response": safe_resp,
        }

    raw_resp_code = item.get("response_code") if "response_code" in item else item.get("code")
    safe_resp_code = validate_safe_response_code(raw_resp_code)
    safe_lid = validate_safe_log_id(
        item.get("log_id"),
        targets=targets,
        extra_secrets=extra_secrets,
        _precomputed_secrets=secrets,
    )
    raw_exc_cls = item.get("exception_class")
    exc_cls = (
        raw_exc_cls.strip()
        if isinstance(raw_exc_cls, str) and _SAFE_EXCEPTION_CLASS_RE.fullmatch(raw_exc_cls.strip())
        else None
    )
    stage = "subscribe_response" if safe_resp_code is not None else "subscribe_runtime"
    summary = format_event_failure_summary(
        stage=stage,
        error_code="SUBSCRIPTION_FAILED",
        response_code=safe_resp_code,
        log_id=safe_lid,
        targets=targets,
        extra_secrets=extra_secrets,
    )
    if exc_cls is not None and "exception_class" not in summary:
        summary["exception_class"] = exc_cls
        if f"exception={exc_cls}" not in summary["error"]:
            if summary["error"].endswith(")"):
                summary["error"] = summary["error"][:-1] + f", exception={exc_cls})"
            else:
                summary["error"] = f"{summary['error']} (exception={exc_cls})"

    out: dict[str, Any] = {
        "success": False,
        "file_token": file_token,
        "code": summary["code"],
        "reason": summary["reason"],
        "error": summary["error"],
    }
    if "response_code" in summary:
        out["response_code"] = summary["response_code"]
    if "log_id" in summary:
        out["log_id"] = summary["log_id"]
    if "exception_class" in summary:
        out["exception_class"] = summary["exception_class"]
    return out


def enrich_subscription_result(
    raw_result: dict[str, Any],
    *,
    scope: str,
    targets: Iterable[Any],
    extra_secrets: Iterable[Any] = (),
) -> dict[str, Any]:
    """Attach explicit file-level granularity disclosure and rebuild per-target results strictly from allowlisted fields."""
    target_list = list(targets)
    target_dicts = [target_to_dict(t) for t in target_list]
    by_token: dict[str, list[dict[str, Any]]] = {}
    for td in target_dicts:
        tok = str(td.get("file_token") or "")
        by_token.setdefault(tok, []).append(td)
    shared_tokens = sorted(tok for tok, items in by_token.items() if tok and len(items) > 1)
    secrets, safe_ids = collect_sensitive_event_values(
        targets=target_list,
        extra_secrets=extra_secrets,
    )

    sanitized_results_by_token: dict[str, dict[str, Any]] = {}
    sanitized_results_list: list[dict[str, Any]] = []
    if isinstance(raw_result.get("results"), list):
        for item in raw_result["results"]:
            if not isinstance(item, dict):
                continue
            tok = str(item.get("file_token") or "").strip()
            if not tok:
                continue
            clean_item = _sanitize_subscription_item(
                item,
                file_token=tok,
                targets=target_list,
                extra_secrets=extra_secrets,
                secrets=secrets,
                safe_ids=safe_ids,
            )
            sanitized_results_by_token[tok] = clean_item
            sanitized_results_list.append(clean_item)
    elif target_dicts:
        tok = str(target_dicts[0].get("file_token") or "")
        clean_item = _sanitize_subscription_item(
            dict(raw_result),
            file_token=tok,
            targets=target_list,
            extra_secrets=extra_secrets,
            secrets=secrets,
            safe_ids=safe_ids,
        )
        sanitized_results_by_token[tok] = clean_item
        sanitized_results_list.append(clean_item)

    overall_success = (
        all(bool(item.get("success")) for item in sanitized_results_list)
        if sanitized_results_list
        else bool(raw_result.get("success"))
    )

    target_results: list[dict[str, Any]] = []
    for td in target_dicts:
        tok = str(td.get("file_token") or "")
        tok_res = sanitized_results_by_token.get(tok) or {}
        entry: dict[str, Any] = {
            "target": td,
            "file_token": tok,
            "shared_file_subscription": tok in shared_tokens,
            "success": bool(tok_res.get("success", overall_success)),
        }
        for safe_field in ("code", "reason", "response_code", "log_id", "exception_class", "error"):
            if safe_field in tok_res and tok_res[safe_field] is not None:
                entry[safe_field] = tok_res[safe_field]
        target_results.append(entry)

    enriched: dict[str, Any] = {
        "success": overall_success,
        "scope": scope,
        "subscription_granularity": "bitable_file",
        "shared_file_tokens": shared_tokens,
        "targets": target_dicts,
        "target_results": target_results,
        "note": (
            "Feishu Drive Bitable subscriptions are file-level; tables sharing a Base file share the file subscription."
        ),
    }
    if isinstance(raw_result.get("results"), list):
        enriched["results"] = sanitized_results_list
    elif target_dicts:
        enriched["target"] = target_dicts[0]
        if overall_success and "response" in sanitized_results_by_token.get(str(target_dicts[0].get("file_token") or ""), {}):
            enriched["response"] = sanitized_results_by_token[str(target_dicts[0].get("file_token") or "")]["response"]
    for meta_key in ("file_type", "subscription_event_type"):
        safe_meta = _validate_safe_scalar_meta(
            meta_key,
            raw_result.get(meta_key),
            secrets=secrets,
            safe_ids=safe_ids,
        )
        if safe_meta is not None:
            enriched[meta_key] = safe_meta
    if not overall_success:
        enriched["code"] = "SUBSCRIPTION_FAILED"
        failed_errors = [
            str(item["error"])
            for item in target_results
            if item.get("error")
        ]
        enriched["error"] = (
            "; ".join(dict.fromkeys(failed_errors))
            if failed_errors
            else format_event_failure_summary(
                stage="subscribe_runtime",
                error_code="SUBSCRIPTION_FAILED",
            )["error"]
        )
    return enriched


def emit_listener_lifecycle(
    event: str,
    *,
    scope: str,
    targets: list[dict[str, Any]],
    timestamp_utc: str,
    failure_summary: Optional[dict[str, Any]] = None,
) -> None:
    """Emit structured listener lifecycle telemetry to stderr using fixed safe summaries only."""
    payload: dict[str, Any] = {
        "event": f"feishu_events_listener_{event}",
        "lifecycle": event,
        "scope": scope,
        "targets": targets,
        "timestamp_utc": timestamp_utc,
        "events_received_verified": False,
    }
    if failure_summary:
        for safe_field in ("code", "reason", "exception_class", "error"):
            if failure_summary.get(safe_field) is not None:
                payload[safe_field] = failure_summary[safe_field]
    try:
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr, flush=True)
    except Exception:
        pass


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


__all__ = [
    "ListenerAlreadyRunningError",
    "VALID_EVENT_SCOPES",
    "acquire_listener_locks",
    "check_holdings_file_subscription_scope",
    "classify_target_config_error",
    "collect_sensitive_event_values",
    "emit_listener_lifecycle",
    "enrich_subscription_result",
    "format_event_failure_summary",
    "listener_lock_keys",
    "redact_target_payload",
    "resolve_event_scope",
    "safe_exception_class",
    "suppress_lark_sdk_loggers",
    "target_to_dict",
    "utc_now_iso",
    "validate_safe_log_id",
    "validate_safe_response_code",
]
