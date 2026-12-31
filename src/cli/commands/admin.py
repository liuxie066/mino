"""`mino admin` resource commands: operational, deployment, backup, migration, job, audit, and auth."""
from __future__ import annotations

import argparse
import getpass
import os
from pathlib import Path
import sys
from typing import Any, Callable

from src.maintenance.legacy_migration import (
    apply_legacy_migration,
    preview_legacy_migration,
    rollback_legacy_migration,
)

from .. import admin_ops
from ..formatting import render_key_values, render_table
from ..runtime import CliError
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import StrictChoiceAction
from . import CommandResult


REPO_ROOT = Path(__file__).resolve().parents[3]


def _normalize_legacy_args(args: argparse.Namespace) -> argparse.Namespace:
    """Build a Namespace carrying defaults expected by extracted admin_ops handlers."""
    data = {k: v for k, v in vars(args).items() if not k.startswith("_strict_seen_")}
    data["json"] = False  # Always let Mino CLI format the unified 1.0 envelope
    data.setdefault("account", None)
    data.setdefault("service_url", None)
    data.setdefault("service_timeout", None)
    data.setdefault("no_service", False)
    data.setdefault("require_service", False)
    data["debug_internal"] = bool(getattr(args, "debug", False))
    return argparse.Namespace(**data)


def _wrap_admin_op(
    op_fn: Callable[[argparse.Namespace], Any],
    *,
    command_label: str,
    suppress_debug_traceback: bool = False,
) -> Callable[[argparse.Namespace, Any], CommandResult]:
    def _handler(args: argparse.Namespace, _service: Any) -> CommandResult:
        ns = _normalize_legacy_args(args)
        try:
            res = op_fn(ns)
        except SystemExit as exc:
            msg = str(exc) if exc.code not in (None, 0) else ""
            if exc.code in (None, 0):
                return CommandResult(
                    data={"completed": True},
                    meta={"command": command_label, "admin_only": True},
                )
            code = "CONFIRMATION_REQUIRED" if "confirm" in msg.lower() else "ADMIN_OPERATION_FAILED"
            if suppress_debug_traceback:
                raise CliError(code, msg or "admin operation aborted", exit_code=1) from None
            raise CliError(code, msg or "admin operation aborted", exit_code=1) from exc
        except Exception as exc:
            if not suppress_debug_traceback:
                raise
            from src.storage.protocol import UnsupportedStorageOperationError

            if isinstance(exc, (CliError, UnsupportedStorageOperationError)):
                raise
            from src.app.feishu_events_ops import format_event_failure_summary

            summary = format_event_failure_summary(
                stage="config",
                error_code="EVENT_OPERATION_FAILED",
                exc=exc,
            )
            raise CliError(
                summary["code"],
                summary["error"],
                exit_code=1,
                details={
                    "reason": summary["reason"],
                    "exception_class": summary["exception_class"],
                },
            ) from None

        if isinstance(res, dict):
            if res.get("success") is False:
                err_code = str(
                    res.get("code")
                    or res.get("error_code")
                    or (
                        "CONFIRMATION_REQUIRED"
                        if str(res.get("status") or "").lower() == "confirmation_required"
                        else "ADMIN_OPERATION_FAILED"
                    )
                )
                err_msg = str(
                    res.get("error")
                    or res.get("message")
                    or res.get("status")
                    or "admin operation failed"
                )
                details = {
                    k: v
                    for k, v in res.items()
                    if k not in {"success", "error", "error_code", "code"}
                }
                if suppress_debug_traceback:
                    raise CliError(err_code, err_msg, exit_code=1, details=details or None) from None
                raise CliError(err_code, err_msg, exit_code=1, details=details or None)
            payload = {k: v for k, v in res.items() if k != "success"}
            return CommandResult(
                data=payload,
                meta={"command": command_label, "admin_only": True},
            )
        if isinstance(res, int) and res != 0:
            raise CliError("ADMIN_OPERATION_FAILED", f"admin operation exited with code {res}", exit_code=res) from None
        return CommandResult(
            data={"result": res},
            meta={"command": command_label, "admin_only": True},
        )

    return _handler


def _cmd_admin_instance(args: argparse.Namespace, _service: Any) -> CommandResult:
    ns = _normalize_legacy_args(args)
    res = admin_ops.cmd_instance(ns)
    if isinstance(res, dict) and res.get("success") is False:
        err_code = str(res.get("code") or "INVALID_CONFIG_FILE")
        err_msg = str(res.get("error") or "failed to resolve instance metadata")
        details = {k: v for k, v in res.items() if k not in {"success", "error", "code"}}
        raise CliError(err_code, err_msg, exit_code=1, details=details or None)
    payload = {k: v for k, v in res.items() if k != "success"}
    status = "partial" if payload.get("issues") else "ok"

    def _render_instance(env_obj: dict[str, Any]) -> str:
        d = env_obj.get("data") or {}
        return render_key_values([
            ("version", d.get("version")),
            ("hostname", d.get("hostname")),
            ("install_dir", d.get("install_dir")),
            ("config_file", d.get("config_file")),
            ("config_file_exists", d.get("config_file_exists")),
            ("data_dir", d.get("data_dir")),
            ("storage_backend", d.get("storage_backend")),
            ("db_path", d.get("db_path")),
            ("default_account", d.get("default_account")),
            ("default_account_source", d.get("default_account_source")),
            ("service_online_inferred", d.get("service_online_inferred")),
        ])

    return CommandResult(
        data=payload,
        meta={"command": "mino admin instance", "admin_only": True, "offline": True},
        status=status,
        table_renderer=_render_instance,
    )


def _cmd_admin_config_inspect(args: argparse.Namespace, _service: Any) -> CommandResult:
    ns = _normalize_legacy_args(args)
    res = admin_ops.cmd_config_inspect(ns)
    if isinstance(res, dict) and res.get("code") in {
        "INVALID_CONFIG_FILE",
        "UNKNOWN_CONFIG_KEY",
        "INVALID_ARGUMENTS",
        "CONFLICTING_ENV_CONFIGURATION",
    }:
        err_code = str(res["code"])
        exit_code = 2 if err_code in {"UNKNOWN_CONFIG_KEY", "INVALID_ARGUMENTS"} else 1
        details = {k: v for k, v in res.items() if k not in {"success", "error", "code"}}
        raise CliError(err_code, str(res.get("error") or err_code), exit_code=exit_code, details=details or None)

    payload = {k: v for k, v in res.items() if k != "success"}
    warnings = tuple(payload.get("warnings") or ())
    status = "partial" if payload.get("issues") else "ok"

    def _render_inspect_table(env_obj: dict[str, Any]) -> str:
        vals = (env_obj.get("data") or {}).get("values") or {}
        headers = ("KEY", "VALUE", "DEFAULT", "SOURCE", "STATUS", "OVERRIDDEN")
        rows = []
        for k, entry in vals.items():
            if entry.get("sensitive"):
                val_disp = "configured" if entry.get("configured") else "unset"
                def_disp = "—"
            else:
                v = entry.get("value")
                val_disp = "—" if v is None else v
                dv = entry.get("default")
                def_disp = "—" if dv is None else dv
            overridden = ",".join(entry.get("overridden_sources") or ()) or "—"
            rows.append([k, val_disp, def_disp, entry.get("source"), entry.get("status"), overridden])
        return render_table(headers, rows, empty_message="(no explicit config keys)")

    return CommandResult(
        data=payload,
        meta={"command": "mino admin config inspect", "admin_only": True, "scope": payload.get("scope")},
        warnings=warnings,
        status=status,
        table_renderer=_render_inspect_table,
    )


def _cmd_admin_auth_status(args: argparse.Namespace, _service: Any) -> CommandResult:
    """Read-only inspection of Mino Web authentication store status."""
    from src.web.auth import inspect_auth_store
    from src.web.config import detect_ambiguous_managed_web_state_dir, load_web_settings

    config_arg = Path(args.config).expanduser() if getattr(args, "config", None) else None
    env = dict(os.environ)
    if getattr(args, "state_dir", None):
        env["MINO_WEB_STATE_DIR"] = str(args.state_dir)
        env.pop("PM_WEB_STATE_DIR", None)
    if config_arg is not None:
        env["MINO_CONFIG_FILE"] = str(config_arg)
        env.pop("PORTFOLIO_CONFIG_FILE", None)
    if getattr(args, "data_dir", None):
        env["MINO_DATA_DIR"] = str(Path(args.data_dir).expanduser())
        env.pop("PM_DATA_DIR", None)
    if getattr(args, "db_path", None):
        env["MINO_SQLITE_DB_PATH"] = str(Path(args.db_path).expanduser())
        env.pop("PM_SQLITE_DB_PATH", None)

    ambiguous = detect_ambiguous_managed_web_state_dir(
        config_arg, environ=env, repo_root=REPO_ROOT
    )
    if ambiguous is not None:
        raise CliError(
            "AMBIGUOUS_MANAGED_STATE_DIR",
            f"检测到既有受管认证库 {ambiguous['legacy_auth_db_path']}，请显式传入 --state-dir 或配置 MINO_WEB_STATE_DIR / web.state_dir",
            exit_code=1,
            details=ambiguous,
        )

    settings = load_web_settings(config_arg, environ=env, repo_root=REPO_ROOT)
    info = inspect_auth_store(settings.auth_db_path)
    data = {
        **info,
        "state_dir": str(settings.state_dir),
        "auth_db_path": str(settings.auth_db_path),
    }
    if info["status"] in {"corrupted", "unsafe_path", "unsafe_permissions"}:
        code_map = {
            "corrupted": "AUTH_STORE_CORRUPTED",
            "unsafe_path": "AUTH_PATH_UNSAFE",
            "unsafe_permissions": "AUTH_PERMISSIONS_UNSAFE",
        }
        raise CliError(
            code_map[str(info["status"])],
            str(info.get("error") or "认证库异常"),
            exit_code=1,
            details=data,
        )

    return CommandResult(
        data=data,
        meta={"command": "mino admin auth status", "admin_only": True},
        table_renderer=lambda env_obj: render_key_values(list((env_obj.get("data") or {}).items())),
    )


def _cmd_admin_auth_init(args: argparse.Namespace, _service: Any) -> CommandResult:
    """Interactively initialize Mino auth credentials (0700 dirs, 0600 DB, refuses overwrite)."""
    from src.web.auth import (
        AuthStore,
        AuthStoreAlreadyInitializedError,
        InvalidPasswordError,
        inspect_auth_store,
    )
    from src.web.config import detect_ambiguous_managed_web_state_dir, load_web_settings

    config_arg = Path(args.config).expanduser() if getattr(args, "config", None) else None
    env = dict(os.environ)
    if getattr(args, "state_dir", None):
        env["MINO_WEB_STATE_DIR"] = str(args.state_dir)
        env.pop("PM_WEB_STATE_DIR", None)
    if config_arg is not None:
        env["MINO_CONFIG_FILE"] = str(config_arg)
        env.pop("PORTFOLIO_CONFIG_FILE", None)
    if getattr(args, "data_dir", None):
        env["MINO_DATA_DIR"] = str(Path(args.data_dir).expanduser())
        env.pop("PM_DATA_DIR", None)
    if getattr(args, "db_path", None):
        env["MINO_SQLITE_DB_PATH"] = str(Path(args.db_path).expanduser())
        env.pop("PM_SQLITE_DB_PATH", None)

    ambiguous = detect_ambiguous_managed_web_state_dir(
        config_arg, environ=env, repo_root=REPO_ROOT
    )
    if ambiguous is not None:
        raise CliError(
            "AMBIGUOUS_MANAGED_STATE_DIR",
            f"检测到既有受管认证库 {ambiguous['legacy_auth_db_path']}，请显式传入 --state-dir 或配置 MINO_WEB_STATE_DIR / web.state_dir",
            exit_code=1,
            details=ambiguous,
        )

    settings = load_web_settings(config_arg, environ=env, repo_root=REPO_ROOT)
    auth_path = settings.auth_db_path
    existing_info = inspect_auth_store(auth_path)
    if existing_info["status"] == "corrupted":
        raise CliError(
            "AUTH_STORE_CORRUPTED",
            str(existing_info.get("error") or "认证数据库已损坏，拒绝覆盖"),
            exit_code=1,
            details=existing_info,
        )
    if existing_info["status"] == "unsafe_path":
        raise CliError(
            "AUTH_PATH_UNSAFE",
            str(existing_info.get("error") or "认证路径不安全"),
            exit_code=1,
            details=existing_info,
        )
    if existing_info["status"] == "unsafe_permissions":
        raise CliError(
            "AUTH_PERMISSIONS_UNSAFE",
            str(existing_info.get("error") or "认证目录或文件权限不安全，拒绝修改或初始化"),
            exit_code=1,
            details=existing_info,
        )

    try:
        password = getpass.getpass("设置初始密码：", stream=sys.stderr)
        confirmation = getpass.getpass("再次输入密码：", stream=sys.stderr)
    except TypeError:
        password = getpass.getpass("设置初始密码：")
        confirmation = getpass.getpass("再次输入密码：")
    if password != confirmation:
        raise CliError("PASSWORD_MISMATCH", "两次输入的密码不一致", exit_code=1)

    try:
        store = AuthStore.initialize(auth_path, password, username=args.username)
    except AuthStoreAlreadyInitializedError as exc:
        raise CliError("AUTH_ALREADY_INITIALIZED", str(exc), exit_code=1) from exc
    except InvalidPasswordError as exc:
        raise CliError("INVALID_PASSWORD", str(exc), exit_code=2) from exc

    return CommandResult(
        data={
            "initialized": True,
            "username": str(args.username),
            "auth_db_path": str(store.path),
            "state_dir": str(settings.state_dir),
        },
        meta={"command": "mino admin auth init", "admin_only": True},
        table_renderer=lambda env_obj: render_key_values(list((env_obj.get("data") or {}).items())),
    )


def _cmd_admin_migrate_legacy(args: argparse.Namespace, _service: Any) -> CommandResult:
    """Preview, apply, or roll back legacy PM -> Mino installation migration."""
    explicit_preview = bool(getattr(args, "preview", False))
    explicit_apply = bool(getattr(args, "apply", False))
    explicit_rollback = bool(getattr(args, "rollback", False))

    active_modes = [
        flag
        for flag, enabled in (
            ("--preview", explicit_preview),
            ("--apply", explicit_apply),
            ("--rollback", explicit_rollback),
        )
        if enabled
    ]
    if len(active_modes) > 1:
        raise CliError(
            "INVALID_ARGUMENTS",
            f"modes are mutually exclusive: {', '.join(active_modes)}",
            exit_code=2,
        )

    systemd_dirs = [Path(p).expanduser() for p in args.systemd_dir] if args.systemd_dir else None
    launchd_dirs = [Path(p).expanduser() for p in args.launchd_dir] if args.launchd_dir else None
    lock_paths = [Path(p).expanduser() for p in args.lock_path] if args.lock_path else None

    if explicit_rollback:
        res = rollback_legacy_migration(
            confirm=bool(args.confirm),
            target_home=args.target_home,
            target_data_dir=args.target_data_dir,
        )
        return CommandResult(
            data=res,
            meta={"command": "mino admin migrate-legacy", "admin_only": True, "mode": "rollback"},
            table_renderer=lambda env_obj: render_key_values([
                ("mode", (env_obj.get("data") or {}).get("mode")),
                ("rolled_back", (env_obj.get("data") or {}).get("rolled_back")),
                ("source_untouched", (env_obj.get("data") or {}).get("source_untouched")),
                ("removed_files", len((env_obj.get("data") or {}).get("removed_files") or [])),
            ]),
        )

    common_kwargs = {
        "source_home": args.source_home,
        "source_config": args.source_config,
        "source_data_dir": args.source_data_dir,
        "source_web_state_dir": args.source_web_state_dir,
        "target_home": args.target_home,
        "target_config": args.target_config,
        "target_data_dir": args.target_data_dir,
        "target_web_state_dir": args.target_web_state_dir,
        "systemd_dirs": systemd_dirs,
        "launchd_dirs": launchd_dirs,
        "lock_paths": lock_paths,
    }

    if explicit_apply:
        res = apply_legacy_migration(confirm=bool(args.confirm), **common_kwargs)
        return CommandResult(
            data=res,
            meta={"command": "mino admin migrate-legacy", "admin_only": True, "mode": "apply"},
            warnings=tuple(res.get("warnings") or ()),
            table_renderer=lambda env_obj: render_key_values([
                ("mode", (env_obj.get("data") or {}).get("mode")),
                ("applied", (env_obj.get("data") or {}).get("applied")),
                ("idempotent_replay", (env_obj.get("data") or {}).get("idempotent_replay")),
                ("receipt_path", (env_obj.get("data") or {}).get("receipt_path")),
                ("migrated_files", len((env_obj.get("data") or {}).get("migrated_files") or [])),
            ]),
        )

    res = preview_legacy_migration(**common_kwargs)
    return CommandResult(
        data=res,
        meta={"command": "mino admin migrate-legacy", "admin_only": True, "mode": "preview"},
        warnings=tuple(res.get("warnings") or ()),
        status="ok" if res.get("can_apply") else "partial",
        table_renderer=lambda env_obj: render_key_values([
            ("mode", (env_obj.get("data") or {}).get("mode")),
            ("can_apply", (env_obj.get("data") or {}).get("can_apply")),
            ("databases", len((env_obj.get("data") or {}).get("databases") or [])),
            ("evidence_files", len((env_obj.get("data") or {}).get("evidence_files") or [])),
            ("blockers", len((env_obj.get("data") or {}).get("blockers") or [])),
        ]),
    )


def _cmd_admin_backup_shortcut(args: argparse.Namespace, service: Any) -> CommandResult:
    args.mode = "consistent-recovery"
    return _wrap_admin_op(admin_ops.cmd_storage_backup, command_label="mino admin backup")(args, service)


def _cmd_admin_restore_shortcut(args: argparse.Namespace, service: Any) -> CommandResult:
    return _wrap_admin_op(admin_ops.cmd_storage_restore, command_label="mino admin restore")(args, service)


def _cmd_admin_service_upgrade(args: argparse.Namespace, _service: Any) -> CommandResult:
    from src.maintenance.release_upgrade import cli

    rc = cli(list(getattr(args, "arguments", None) or ()))
    if rc != 0:
        raise CliError("UPGRADE_FAILED", f"service upgrade exited with code {rc}", exit_code=int(rc))
    return CommandResult(
        data={"status": "ok", "exit_code": 0},
        meta={"command": "mino admin service upgrade", "admin_only": True},
    )


def _cmd_admin_service_api(action: str) -> Callable[[argparse.Namespace, Any], CommandResult]:
    def _handler(args: argparse.Namespace, _service: Any) -> CommandResult:
        from src.maintenance import local_services

        try:
            if action == "start":
                res = local_services.api_start(
                    host=getattr(args, "host", None),
                    port=getattr(args, "port", None),
                    wait=float(getattr(args, "wait", 10.0)),
                    allow_remote=False,
                )
            elif action == "stop":
                res = local_services.api_stop(
                    host=getattr(args, "host", None),
                    port=getattr(args, "port", None),
                )
            elif action == "restart":
                res = local_services.api_restart(
                    host=getattr(args, "host", None),
                    port=getattr(args, "port", None),
                    wait=float(getattr(args, "wait", 10.0)),
                    allow_remote=False,
                )
            else:
                res = local_services.api_status(
                    host=getattr(args, "host", None),
                    port=getattr(args, "port", None),
                )
        except local_services.LocalServiceError as exc:
            raise CliError(exc.code, exc.message, exit_code=exc.exit_code, details=exc.details or None) from exc
        except ValueError as exc:
            raise CliError("INVALID_SERVICE_CONFIGURATION", str(exc), exit_code=2) from exc

        payload = {k: v for k, v in res.items() if k != "success"}
        status_label = "ok" if res.get("success") else "unavailable"
        return CommandResult(
            data=payload,
            status=status_label,
            meta={"command": f"mino admin service api {action}", "admin_only": True},
            table_renderer=lambda env_obj: render_key_values(list((env_obj.get("data") or {}).items())),
        )

    return _handler


def _cmd_admin_service_web(action: str) -> Callable[[argparse.Namespace, Any], CommandResult]:
    def _handler(args: argparse.Namespace, _service: Any) -> CommandResult:
        from src.maintenance import local_services

        cfg = Path(args.config).expanduser() if getattr(args, "config", None) else None
        try:
            if action == "start":
                res = local_services.web_start(
                    config_path=cfg,
                    host=getattr(args, "host", None),
                    port=getattr(args, "port", None),
                    state_dir=getattr(args, "state_dir", None),
                    check_account=getattr(args, "check_account", None),
                    wait=float(getattr(args, "wait", 10.0)),
                )
            elif action == "stop":
                res = local_services.web_stop(
                    config_path=cfg,
                    host=getattr(args, "host", None),
                    port=getattr(args, "port", None),
                    state_dir=getattr(args, "state_dir", None),
                )
            elif action == "restart":
                res = local_services.web_restart(
                    config_path=cfg,
                    host=getattr(args, "host", None),
                    port=getattr(args, "port", None),
                    state_dir=getattr(args, "state_dir", None),
                    check_account=getattr(args, "check_account", None),
                    wait=float(getattr(args, "wait", 10.0)),
                )
            else:
                res = local_services.web_status(
                    config_path=cfg,
                    host=getattr(args, "host", None),
                    port=getattr(args, "port", None),
                    state_dir=getattr(args, "state_dir", None),
                    check_account=getattr(args, "check_account", None),
                )
        except local_services.LocalServiceError as exc:
            raise CliError(exc.code, exc.message, exit_code=exc.exit_code, details=exc.details or None) from exc
        except (ValueError, FileNotFoundError) as exc:
            raise CliError("INVALID_WEB_CONFIGURATION", str(exc), exit_code=2) from exc

        payload = {k: v for k, v in res.items() if k != "success"}
        warnings = tuple(res.get("warnings") or ())
        status_label = "ok" if res.get("success") else "unavailable"
        return CommandResult(
            data=payload,
            status=status_label,
            warnings=warnings,
            meta={"command": f"mino admin service web {action}", "admin_only": True},
            table_renderer=lambda env_obj: render_key_values(list((env_obj.get("data") or {}).items())),
        )

    return _handler


def _cmd_admin_config_scheduled_scope(args: argparse.Namespace, _service: Any) -> CommandResult:
    """Resolve explicit scheduled NAV and Futu scopes (read-only, zero network/writes)."""
    shell_kv = bool(getattr(args, "shell_kv", False))
    if shell_kv and (bool(getattr(args, "json", False)) or getattr(args, "format", None) is not None):
        from ..formatting import FormatConflictError

        raise FormatConflictError(
            "--shell-kv conflicts with --json/--format; specify only one output format"
        )

    res = admin_ops.resolve_scheduled_scope()
    if res.get("success") is False:
        err_code = str(res.get("code") or "INVALID_SCHEDULED_SCOPE")
        err_msg = str(res.get("error") or "invalid scheduled scope configuration")
        details = {k: v for k, v in res.items() if k not in {"success", "error", "code"}}
        raise CliError(err_code, err_msg, exit_code=1, details=details or None)

    payload = {k: v for k, v in res.items() if k != "success"}

    def _render_shell_kv(env_obj: dict[str, Any]) -> str:
        data = env_obj.get("data") or {}
        nav_accts = ",".join(data.get("nav_accounts") or ())
        futu_accts = ",".join(data.get("futu_accounts") or ())
        return "\n".join([
            f"NAV_CONFIGURED={'true' if data.get('nav_configured') else 'false'}",
            f"NAV_ACCOUNTS={nav_accts}",
            f"FUTU_CONFIGURED={'true' if data.get('futu_configured') else 'false'}",
            f"FUTU_ACCOUNTS={futu_accts}",
        ])

    def _render_table(env_obj: dict[str, Any]) -> str:
        data = env_obj.get("data") or {}
        return render_key_values([
            ("config_file", data.get("config_file")),
            ("nav_configured", data.get("nav_configured")),
            ("nav_accounts", data.get("nav_accounts")),
            ("futu_configured", data.get("futu_configured")),
            ("futu_accounts", data.get("futu_accounts")),
            ("issues", len(data.get("issues") or ())),
        ])

    return CommandResult(
        data=payload,
        meta={"command": "mino admin config scheduled-scope", "admin_only": True},
        table_renderer=_render_shell_kv if shell_kv else _render_table,
    )


# ========== Helper Argument Groups ==========


def _add_service_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--service-url", default=argparse.SUPPRESS, help="Local HTTP service URL.")
    subparser.add_argument("--service-timeout", type=float, default=argparse.SUPPRESS, help="Local service timeout seconds.")
    subparser.add_argument("--no-service", action="store_true", default=argparse.SUPPRESS, help="Bypass local HTTP service.")
    subparser.add_argument("--require-service", action="store_true", default=argparse.SUPPRESS, help="Fail if local service is unavailable.")


def _add_nav_write_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--timeout", type=int, default=30, help="Price timeout seconds (default 30).")
    subparser.add_argument("--price-timeout", dest="price_timeout", type=int, default=None, help="Price timeout seconds (default 30).")
    subparser.add_argument("--execution", choices=("service", "direct"), default=None, help="Execution mode: service or direct.")
    subparser.add_argument("--nav-date", default=None, help="NAV date (YYYY-MM-DD).")
    subparser.add_argument("--dry-run", action="store_true", default=True, help="Preview only (default).")
    subparser.add_argument("--write", dest="dry_run", action="store_false", help="Write nav_history.")
    subparser.add_argument("--confirm", action="store_true", help="Required with --write.")
    overwrite_group = subparser.add_mutually_exclusive_group()
    overwrite_group.add_argument("--overwrite", action="store_true", default=False, help="Overwrite existing NAV row (requires single explicit --account and --nav-date).")
    overwrite_group.add_argument("--no-overwrite", dest="overwrite", action="store_false", help=argparse.SUPPRESS)
    subparser.add_argument("--expected-plan-sha256", default=None, help="SHA-256 hash from --overwrite preview required when writing an overwrite.")
    subparser.add_argument("--reason", default=None, help="Non-empty audit reason required when modifying an existing NAV record.")
    subparser.add_argument("--use-bulk-persist", action="store_true", help="Use bulk persist path.")
    subparser.add_argument("--run-id", default=None, help="Operator-supplied run ID.")
    subparser.add_argument("--account", default=None, help="Account ID.")


# ========== Schema Registration ==========


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource(
        "admin",
        "Admin-only operational, storage, migration, backup, job, audit, upgrade, and auth commands.",
        admin_only=True,
    )

    def _reg(action: str, desc: str, *, mutating: bool = False, confirm: bool = False, params: tuple[ParameterSpec, ...] = (), examples: tuple[str, ...] = ()) -> None:
        registry.register_command(
            CommandSchema(
                resource="admin",
                action=action,
                description=desc,
                mutating=mutating,
                requires_confirmation=confirm,
                admin_only=True,
                parameters=params,
                response_schema={"type": "object"},
                examples=examples,
            )
        )

    _reg("instance", "Show offline instance version, host, install/config/data paths, backend, DB path, and default account.", examples=("mino admin instance --json",))
    _reg("ls", "Show local configuration and environment summary (offline, zero network; legacy compat).", examples=("mino admin ls --json",))
    _reg(
        "config init",
        "Preview or create config.yaml without overwriting (byte-identical template when called without personal options; unified personal SQLite config when personal options are passed).",
        mutating=True,
        confirm=True,
        params=(
            ParameterSpec("account", ("--account",), "string", description="Initial portfolio account slug for personal SQLite config."),
            ParameterSpec("cutover_date", ("--cutover-date",), "date", description="Frozen Beijing cash-flow cutover date (YYYY-MM-DD)."),
            ParameterSpec("manual_only", ("--manual-only",), "boolean", default=False, description="Render manual-only SQLite config with empty futu.profiles and local loopback Web settings."),
            ParameterSpec("init_data_dir", ("--init-data-dir",), "string", description="Data directory written into config.yaml (default ~/.mino/data)."),
            ParameterSpec("web_state_dir", ("--web-state-dir",), "string", description="Web state directory written into config.yaml (default ~/.mino/web)."),
            ParameterSpec("web_port", ("--web-port",), "integer", description="Loopback Web port written into config.yaml (default 8767)."),
            ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Write config.yaml (requires --confirm)."),
            ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
        ),
        examples=(
            "mino admin config init --json",
            "mino admin config init --account main --cutover-date 2026-12-27 --manual-only --json",
            "mino admin config init --account main --cutover-date 2026-12-27 --manual-only --apply --confirm --json",
        ),
    )
    _reg(
        "config inspect",
        "Explain effective config values and sources (explicitly configured keys by default; pass --all for all supported keys; never discloses secrets).",
        params=(
            ParameterSpec("key", ("--key",), "string", description="Exact comma-separated config keys to inspect.", mutually_exclusive_group="inspect_scope"),
            ParameterSpec("all", ("--all",), "boolean", default=False, description="Inspect all supported config keys.", mutually_exclusive_group="inspect_scope"),
        ),
        examples=("mino admin config inspect --json", "mino admin config inspect --all --json", "mino admin config inspect --key account,nav.accounts --json"),
    )
    _reg("config doctor", "Validate deployment configuration.", examples=("mino admin config doctor --json",))
    _reg("config quality-preflight", "Validate quality token and account scope.", examples=("mino admin config quality-preflight --json",))
    _reg("config futu-preflight", "Read-only OpenD and Futu profile readiness check.", examples=("mino admin config futu-preflight --json",))
    _reg(
        "config scheduled-scope",
        "Resolve explicit scheduled NAV (nav.accounts) and Futu (futu.profiles) account scopes (read-only, offline).",
        params=(
            ParameterSpec(
                "shell_kv",
                ("--shell-kv",),
                "boolean",
                default=False,
                description="Output strict KEY=VALUE lines for shell consumption (mutually exclusive with --json/--format).",
            ),
        ),
        examples=(
            "mino admin config scheduled-scope --json",
            "mino admin config scheduled-scope --shell-kv",
        ),
    )

    _reg(
        "storage init",
        "Initialize empty SQLite primary and workflow databases (preview by default; pass --confirm to write).",
        mutating=True,
        confirm=True,
        params=(
            ParameterSpec("backend", ("--backend",), "string", required=True, enum=("sqlite",), description="Target storage backend."),
            ParameterSpec("cutover_date", ("--cutover-date",), "date", required=True, description="Immutable effects cutover date (YYYY-MM-DD)."),
            ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Execute initialization."),
        ),
        examples=("mino admin storage init --backend sqlite --cutover-date 2026-07-01 --json",),
    )
    _reg("storage export-readonly", "Export a verified read-only SQLite snapshot.", mutating=True)
    _reg("storage backup", "Create a host-quiesced consistent recovery set.", mutating=True)
    _reg("storage restore", "Verify or restore a consistent recovery set into an empty directory.", mutating=True, confirm=True)

    _reg("backup", "Create a host-quiesced consistent recovery set (shortcut for `admin storage backup --mode consistent-recovery`).", mutating=True)
    _reg("restore", "Verify or restore a consistent recovery set (shortcut for `admin storage restore`).", mutating=True, confirm=True)

    _reg(
        "migrate-legacy",
        "Preview, atomically migrate, or safely roll back a legacy PM installation into Mino without touching source files.",
        mutating=True,
        confirm=True,
        params=(
            ParameterSpec("source_home", ("--source-home",), "string", description="Legacy installation root directory."),
            ParameterSpec("source_config", ("--source-config",), "string", description="Legacy config.yaml path."),
            ParameterSpec("source_data_dir", ("--source-data-dir",), "string", description="Legacy data directory."),
            ParameterSpec("source_web_state_dir", ("--source-web-state-dir",), "string", description="Legacy web state directory containing auth/auth.sqlite3."),
            ParameterSpec("target_home", ("--target-home",), "string", description="Target Mino home directory (default ~/.mino)."),
            ParameterSpec("target_config", ("--target-config",), "string", description="Target Mino config.yaml path."),
            ParameterSpec("target_data_dir", ("--target-data-dir",), "string", description="Target Mino data directory."),
            ParameterSpec("target_web_state_dir", ("--target-web-state-dir",), "string", description="Target Mino web state directory."),
            ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview migration plan without writing (default).", mutually_exclusive_group="mode"),
            ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute atomic verified migration (requires --confirm).", mutually_exclusive_group="mode"),
            ParameterSpec("rollback", ("--rollback",), "boolean", default=False, description="Roll back unmodified migrated target files using receipt (requires --confirm).", mutually_exclusive_group="mode"),
            ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply or --rollback."),
        ),
        examples=(
            "mino admin migrate-legacy --preview --json",
            "mino admin migrate-legacy --source-data-dir /old/data --target-home ~/.mino --apply --confirm --json",
            "mino admin migrate-legacy --target-home ~/.mino --rollback --confirm --json",
        ),
    )

    _reg("service upgrade", "Preview or activate a prepared Linux release upgrade.", mutating=True, confirm=True)
    for svc_action, svc_desc, svc_mut in (
        ("start", "Start the detached loopback Mino HTTP API in the background (survives terminal close, manual start after reboot).", True),
        ("stop", "Stop the verified Mino HTTP API background process for this instance.", True),
        ("restart", "Restart the detached loopback Mino HTTP API for this instance.", True),
        ("status", "Inspect status, health, PID identity, and ledger binding of the local Mino HTTP API.", False),
    ):
        _reg(
            f"service api {svc_action}",
            svc_desc,
            mutating=svc_mut,
            confirm=False,
            params=(
                ParameterSpec("host", ("--host",), "string", description="Loopback bind/status host override."),
                ParameterSpec("port", ("--port",), "integer", description="Loopback bind/status port override."),
                *(
                    (ParameterSpec("wait", ("--wait",), "number", default=10.0, description="Seconds to wait for /health readiness."),)
                    if svc_action in {"start", "restart"}
                    else ()
                ),
            ),
            examples=(f"mino admin service api {svc_action} --json",),
        )
    for svc_action, svc_desc, svc_mut in (
        ("start", "Start the detached loopback Mino Web server in the background (requires initialized auth and readable ledger; survives terminal close).", True),
        ("stop", "Stop the verified Mino Web background process for this instance.", True),
        ("restart", "Restart the detached loopback Mino Web server for this instance.", True),
        ("status", "Inspect status, /login availability, auth readiness, visible accounts, and API ledger binding of local Mino Web.", False),
    ):
        _reg(
            f"service web {svc_action}",
            svc_desc,
            mutating=svc_mut,
            confirm=False,
            params=(
                ParameterSpec("host", ("--host",), "string", description="Loopback listen IP override."),
                ParameterSpec("port", ("--port",), "integer", description="Loopback listen port override."),
                ParameterSpec("state_dir", ("--state-dir",), "string", description="Override web state directory."),
                *(
                    (ParameterSpec("check_account", ("--check-account",), "string", description="Verify whether account_id is included in web.visible_accounts without modifying config."),)
                    if svc_action in {"start", "restart", "status"}
                    else ()
                ),
                *(
                    (ParameterSpec("wait", ("--wait",), "number", default=10.0, description="Seconds to wait for /login HTTP 200 readiness."),)
                    if svc_action in {"start", "restart"}
                    else ()
                ),
            ),
            examples=(f"mino admin service web {svc_action} --json",),
        )

    for job_act, desc, mut, conf in (
        ("nav-summary", "Read-only single-account NAV and position distribution summary.", False, False),
        ("nav-close", "Formal daily NAV settlement for explicit accounts or --all (dry-run by default).", True, True),
        ("daily", "Calculate daily NAV and position distribution (dry-run by default; legacy compat).", True, True),
        ("daily-job", "Run unified single/multi-account daily NAV job (dry-run by default; legacy compat).", True, True),
        ("init-nav", "Initialize first nav_history row for a new account (dry-run by default).", True, True),
        ("nav-record", "Calculate and record manual NAV (dry-run by default).", True, True),
        ("nav-duplicates", "Audit duplicate nav_history account/date rows.", False, False),
        ("nav-holdings-evidence", "Submit, list, or inspect local historical holdings evidence.", True, True),
        ("nav-coverage", "Read-only per-account daily NAV coverage audit.", False, False),
        ("nav-recover", "Preview or execute chronological historical NAV gap recovery.", True, True),
        ("quality-refresh", "Rebuild and atomically publish local quality artifact (legacy compat).", True, False),
        ("report", "Preview report data (read-only).", False, False),
    ):
        _reg(f"job {job_act}", desc, mutating=mut, confirm=conf)

    _reg(
        "job nav-evidence",
        "Prepare immutable historical NAV valuation evidence (preview by default; requires --write --confirm --expected-digest to persist).",
        mutating=True,
        confirm=True,
        params=(
            ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
            ParameterSpec("nav_date", ("--nav-date",), "date", required=True, description="Target NAV date (YYYY-MM-DD)."),
            ParameterSpec(
                "source_valuation_ref",
                ("--source-valuation-ref",),
                "string",
                description="Verified daily_pending_prior_gap valuation_ref to repair with historical closing prices (makes legacy scope/FX flags optional unless cross-checking).",
            ),
            ParameterSpec(
                "allow_prior_fund_nav_days",
                ("--allow-prior-fund-nav-days",),
                "integer",
                default=0,
                description="Bounded lookback window (0..15 days) for Eastmoney OTC fund NAV when exact nav-date is not yet published.",
            ),
            ParameterSpec(
                "source_run_id",
                ("--source-run-id",),
                "string",
                description="Original failed run ID (required when --source-valuation-ref is omitted; must match source artifact when supplied).",
            ),
            ParameterSpec(
                "expected_holdings_digest",
                ("--expected-holdings-digest",),
                "string",
                description="Expected normalized holdings sha256 digest (required when --source-valuation-ref is omitted; must match source artifact when supplied).",
            ),
            ParameterSpec(
                "expected_cash_flow_fingerprint",
                ("--expected-cash-flow-fingerprint",),
                "string",
                description="Expected cash-flow financial sha256 fingerprint (required when --source-valuation-ref is omitted; must match source artifact when supplied).",
            ),
            ParameterSpec(
                "source_effect_store_revision",
                ("--source-effect-store-revision",),
                "string",
                description="Source cash-flow effect store revision (required when --source-valuation-ref is omitted; must match source artifact when supplied).",
            ),
            ParameterSpec(
                "valuation_as_of",
                ("--valuation-as-of",),
                "string",
                description="Original valuation ISO-8601 timestamp (required when --source-valuation-ref is omitted; must match source artifact when supplied).",
            ),
            ParameterSpec(
                "usdcny",
                ("--usdcny",),
                "string",
                description="Verified USDCNY FX rate (required when --source-valuation-ref is omitted; must match archived FX when supplied).",
            ),
            ParameterSpec(
                "hkdcny",
                ("--hkdcny",),
                "string",
                description="Verified HKDCNY FX rate (required when --source-valuation-ref is omitted; must match archived FX when supplied).",
            ),
            ParameterSpec("write", ("--write",), "boolean", default=False, description="Persist artifact to local store (requires --confirm and non-empty --expected-digest)."),
            ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Confirm artifact write when --write is set."),
            ParameterSpec("expected_digest", ("--expected-digest",), "string", description="Preview artifact_digest CAS lock (required non-empty when --write is set)."),
        ),
        examples=(
            "mino admin job nav-evidence --account demo --nav-date 2026-12-30 --source-valuation-ref nav-valuation-evidence:v1:demo:2026-12-30:<DIGEST> --allow-prior-fund-nav-days 5 --json",
            "mino admin job nav-evidence --account demo --nav-date 2026-12-30 --source-valuation-ref nav-valuation-evidence:v1:demo:2026-12-30:<DIGEST> --allow-prior-fund-nav-days 5 --write --confirm --expected-digest <PREVIEW_DIGEST> --json",
        ),
    )

    _reg(
        "nav-recovery status",
        "Inspect per-account historical auto-recovery authorization and coverage start date (read-only).",
        mutating=False,
        confirm=False,
        params=(
            ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
        ),
        examples=("mino admin nav-recovery status --account demo --json",),
    )
    _reg(
        "nav-recovery enable",
        "Enable per-account historical auto-recovery authorization.",
        mutating=True,
        confirm=False,
        params=(
            ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
            ParameterSpec("reason", ("--reason",), "string", description="Optional audit reason."),
        ),
        examples=("mino admin nav-recovery enable --account demo --json",),
    )
    _reg(
        "nav-recovery disable",
        "Disable per-account historical auto-recovery authorization.",
        mutating=True,
        confirm=False,
        params=(
            ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
            ParameterSpec("reason", ("--reason",), "string", description="Optional audit reason."),
        ),
        examples=("mino admin nav-recovery disable --account demo --json",),
    )
    _reg(
        "nav-recovery set-coverage-start",
        "Preview or set/clear an account's explicit NAV daily coverage start date (dry-run by default; requires --apply --confirm to persist).",
        mutating=True,
        confirm=True,
        params=(
            ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
            ParameterSpec("date", ("--date",), "date", description="Coverage start date (YYYY-MM-DD, not later than Beijing today).", mutually_exclusive_group="coverage_start_target"),
            ParameterSpec("clear", ("--clear",), "boolean", default=False, description="Clear coverage_start_date to restore full-history auditing.", mutually_exclusive_group="coverage_start_target"),
            ParameterSpec("reason", ("--reason",), "string", description="Optional audit reason."),
            ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Persist the change (requires --confirm)."),
            ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
        ),
        examples=(
            "mino admin nav-recovery set-coverage-start --account demo --date 2026-12-29 --json",
            "mino admin nav-recovery set-coverage-start --account demo --date 2026-12-29 --apply --confirm --json",
            "mino admin nav-recovery set-coverage-start --account demo --clear --apply --confirm --json",
        ),
    )
    for sched_act, sched_desc, sched_mut in (
        ("status", "Inspect single-task daily NAV OS schedule status (read-only).", False),
        ("enable", "Enable single-task daily NAV OS schedule.", True),
        ("disable", "Disable single-task daily NAV OS schedule.", True),
    ):
        _reg(
            f"schedule {sched_act}",
            sched_desc,
            mutating=sched_mut,
            confirm=False,
            examples=(f"mino admin schedule {sched_act} --json",),
        )

    for aud_act, desc in (
        ("holdings", "Holdings workflow audit, reconcile, changes, cases, resolve, recover, and events."),
        ("cash-flow", "Cash-flow ledger audit: duplicates, reconcile, review, and effects."),
        ("receipts", "Durable notification receipt outbox dispatch and resolution."),
        ("events", "Combined Feishu Bitable event ingress status, subscribe, and listen."),
        ("compensation", "List and retry durable compensation tasks."),
        ("futu", "Futu operational commands: accounts, sync, mmf-record, mmf-reconcile, mmf-publish."),
    ):
        _reg(f"audit {aud_act}", desc, mutating=True, confirm=True)

    _reg(
        "events status",
        "Inspect local/config Feishu event ingress readiness for the selected scope (read-only, no Feishu request).",
        mutating=False,
        confirm=False,
        params=(
            ParameterSpec(
                "scope",
                ("--scope",),
                "string",
                required=True,
                enum=("holdings", "holdings-and-cash-flow"),
                description="Event ingress scope: holdings or holdings-and-cash-flow.",
            ),
        ),
        examples=(
            "mino admin events status --scope holdings --json",
            "mino admin events status --scope holdings-and-cash-flow --json",
        ),
    )
    _reg(
        "events subscribe",
        "Subscribe Feishu Bitable record-change events for the selected scope (requires --confirm).",
        mutating=True,
        confirm=True,
        params=(
            ParameterSpec(
                "scope",
                ("--scope",),
                "string",
                required=True,
                enum=("holdings", "holdings-and-cash-flow"),
                description="Event ingress scope: holdings or holdings-and-cash-flow.",
            ),
            ParameterSpec(
                "confirm",
                ("--confirm",),
                "boolean",
                default=False,
                description="Explicit confirmation required for Feishu subscription mutation.",
            ),
        ),
        examples=(
            "mino admin events subscribe --scope holdings --confirm --json",
            "mino admin events subscribe --scope holdings-and-cash-flow --confirm --json",
        ),
    )
    _reg(
        "events listen",
        "Run the Feishu event long-connection listener and worker loop for the selected scope (requires --confirm).",
        mutating=True,
        confirm=True,
        params=(
            ParameterSpec(
                "scope",
                ("--scope",),
                "string",
                required=True,
                enum=("holdings", "holdings-and-cash-flow"),
                description="Event ingress scope: holdings or holdings-and-cash-flow.",
            ),
            ParameterSpec(
                "confirm",
                ("--confirm",),
                "boolean",
                default=False,
                description="Explicit confirmation required to run listener workers.",
            ),
            ParameterSpec(
                "poll_seconds",
                ("--poll-seconds",),
                "number",
                default=1.0,
                description="Inbox worker poll interval in seconds (CLI-only, no config source).",
            ),
            ParameterSpec(
                "limit",
                ("--limit",),
                "integer",
                default=100,
                description="Maximum inbox items claimed per worker cycle (CLI-only, no config source).",
            ),
        ),
        examples=(
            "mino admin events listen --scope holdings --confirm --json",
            "mino admin events listen --scope holdings-and-cash-flow --poll-seconds 1.0 --limit 100 --confirm --json",
        ),
    )

    _reg(
        "auth init",
        "Interactively initialize login account credentials in auth.sqlite3 (0700 dirs / 0600 DB; refuses overwrite).",
        mutating=True,
        confirm=False,
        params=(
            ParameterSpec("username", ("--username",), "string", default="user", description="Login username (default: user)."),
            ParameterSpec("state_dir", ("--state-dir",), "string", description="Override web state directory."),
        ),
        examples=("mino admin auth init --username user --json",),
    )
    _reg(
        "auth status",
        "Read-only status check for auth.sqlite3 (not_initialized / ready / corrupted / unsafe_path).",
        mutating=False,
        confirm=False,
        params=(
            ParameterSpec("state_dir", ("--state-dir",), "string", description="Override web state directory."),
        ),
        examples=("mino admin auth status --json",),
    )


# ========== Parser Registration ==========


def register_admin_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)

    p_admin = subparsers.add_parser(
        "admin",
        parents=[shared_parent],
        help="Admin-only operations, storage, migration, backup, jobs, audit, and auth.",
    )
    admin_sub = p_admin.add_subparsers(dest="action", title="admin actions", metavar="<admin-action>")

    # 1. instance & legacy ls
    p_inst = admin_sub.add_parser("instance", parents=[shared_parent], help="Show offline instance identity, paths, backend, and default account.")
    p_inst.set_defaults(handler=_cmd_admin_instance, needs_service=False)

    p_ls = admin_sub.add_parser("ls", parents=[shared_parent], help="Local configuration and environment summary (offline; legacy compat).")
    p_ls.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_ls, command_label="mino admin ls"), needs_service=False)

    # 2. config {init, inspect, doctor, quality-preflight, futu-preflight, scheduled-scope}
    p_cfg = admin_sub.add_parser("config", parents=[shared_parent], help="Initialize, inspect, and validate deployment config.")
    cfg_sub = p_cfg.add_subparsers(dest="subaction", metavar="<config-action>")

    p_cfg_init = cfg_sub.add_parser("init", parents=[shared_parent], help="Preview or create config.yaml without overwriting.")
    p_cfg_init.add_argument("--account", default=None, help="Initial portfolio account slug for personal SQLite config.")
    p_cfg_init.add_argument("--cutover-date", default=None, help="Frozen Beijing cash-flow cutover date (YYYY-MM-DD).")
    p_cfg_init.add_argument("--manual-only", action="store_true", default=False, help="Render manual-only SQLite config with empty futu.profiles and local Web defaults.")
    p_cfg_init.add_argument("--init-data-dir", default=None, help="Data directory written into config.yaml (default ~/.mino/data).")
    p_cfg_init.add_argument("--web-state-dir", default=None, help="Web state directory written into config.yaml (default ~/.mino/web).")
    p_cfg_init.add_argument("--web-port", type=int, default=None, help="Loopback Web port written into config.yaml (default 8767).")
    p_cfg_init.add_argument("--apply", action="store_true")
    p_cfg_init.add_argument("--confirm", action="store_true")
    p_cfg_init.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_config_init, command_label="mino admin config init"), needs_service=False)

    p_cfg_insp = cfg_sub.add_parser("inspect", parents=[shared_parent], help="Explain effective config values and sources (explicit keys by default; --all for full table).")
    p_cfg_insp.add_argument("--key", default=None, help="Exact comma-separated config keys to inspect.")
    p_cfg_insp.add_argument("--keys", default=None, help=argparse.SUPPRESS)
    p_cfg_insp.add_argument("--all", dest="all_keys", action="store_true", default=False, help="List all supported config keys.")
    p_cfg_insp.set_defaults(handler=_cmd_admin_config_inspect, needs_service=False)

    p_cfg_doc = cfg_sub.add_parser("doctor", parents=[shared_parent], help="Validate deployment configuration.")
    p_cfg_doc.add_argument("--require-futu", action="store_true")
    p_cfg_doc.add_argument("--require-quality", action="store_true")
    p_cfg_doc.add_argument("--require-secure-feishu", action="store_true")
    p_cfg_doc.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_config_doctor, command_label="mino admin config doctor"), needs_service=False)

    p_cfg_q = cfg_sub.add_parser("quality-preflight", parents=[shared_parent], help="Check quality token and account scope.")
    p_cfg_q.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_config_quality_preflight, command_label="mino admin config quality-preflight"), needs_service=False)

    p_cfg_f = cfg_sub.add_parser("futu-preflight", parents=[shared_parent], help="Read-only Futu SDK/profile/OpenD readiness check.")
    p_cfg_f.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_config_futu_preflight, command_label="mino admin config futu-preflight"), needs_service=False)

    p_cfg_s = cfg_sub.add_parser("scheduled-scope", parents=[shared_parent], help="Resolve explicit scheduled NAV and Futu account scopes (read-only, offline).")
    p_cfg_s.add_argument("--shell-kv", action="store_true", default=False, help="Output strict KEY=VALUE lines for shell consumption.")
    p_cfg_s.set_defaults(handler=_cmd_admin_config_scheduled_scope, needs_service=False)

    # 3. storage {init, export-readonly, backup, restore}
    p_st = admin_sub.add_parser("storage", parents=[shared_parent], help="SQLite storage initialization, export, backup, and restore.")
    st_sub = p_st.add_subparsers(dest="subaction", metavar="<storage-action>")

    p_st_init = st_sub.add_parser("init", parents=[shared_parent], help="Initialize empty SQLite primary and workflow DBs.")
    p_st_init.add_argument("--backend", required=True, choices=["sqlite"])
    p_st_init.add_argument("--cutover-date", required=True)
    p_st_init.add_argument("--confirm", action="store_true")
    p_st_init.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_storage_init, command_label="mino admin storage init"), needs_service=False)

    p_st_exp = st_sub.add_parser("export-readonly", parents=[shared_parent], help="Export a verified read-only SQLite snapshot.")
    p_st_exp.add_argument("--out", required=True)
    p_st_exp.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_storage_export_readonly, command_label="mino admin storage export-readonly"), needs_service=False)

    p_st_bak = st_sub.add_parser("backup", parents=[shared_parent], help="Create a host-quiesced consistent recovery set.")
    p_st_bak.add_argument("--mode", default="consistent-recovery", choices=["consistent-recovery"])
    p_st_bak.add_argument("--out", required=True)
    p_st_bak.add_argument("--quiesce-mode", default="maintenance", choices=["maintenance", "online"])
    p_st_bak.add_argument("--timeout", type=admin_ops._parse_finite_non_negative_float, default=30.0)
    p_st_bak.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_storage_backup, command_label="mino admin storage backup"), needs_service=False)

    p_st_res = st_sub.add_parser("restore", parents=[shared_parent], help="Verify or restore a consistent recovery set.")
    p_st_res.add_argument("--from", dest="from_dir", required=True)
    p_st_res.add_argument("--target-data-dir", required=True)
    rmode = p_st_res.add_mutually_exclusive_group()
    rmode.add_argument("--verify-only", action="store_true", default=True)
    rmode.add_argument("--apply", action="store_true")
    p_st_res.add_argument("--confirm", action="store_true")
    p_st_res.add_argument("--expected-manifest-sha256", default=None)
    p_st_res.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_storage_restore, command_label="mino admin storage restore"), needs_service=False)

    # 4. backup & restore shortcuts
    p_bak = admin_sub.add_parser("backup", parents=[shared_parent], help="Create a consistent recovery set backup.")
    p_bak.add_argument("--out", required=True)
    p_bak.add_argument("--quiesce-mode", default="maintenance", choices=["maintenance", "online"])
    p_bak.add_argument("--timeout", type=admin_ops._parse_finite_non_negative_float, default=30.0)
    p_bak.set_defaults(handler=_cmd_admin_backup_shortcut, needs_service=False)

    p_res = admin_sub.add_parser("restore", parents=[shared_parent], help="Verify or restore a consistent recovery set.")
    p_res.add_argument("--from", dest="from_dir", required=True)
    p_res.add_argument("--target-data-dir", required=True)
    rmode2 = p_res.add_mutually_exclusive_group()
    rmode2.add_argument("--verify-only", action="store_true", default=True)
    rmode2.add_argument("--apply", action="store_true")
    p_res.add_argument("--confirm", action="store_true")
    p_res.add_argument("--expected-manifest-sha256", default=None)
    p_res.set_defaults(handler=_cmd_admin_restore_shortcut, needs_service=False)

    # 5. migrate-legacy
    p_leg = admin_sub.add_parser("migrate-legacy", parents=[shared_parent], help="Preview, migrate, or roll back legacy PM data into Mino.")
    p_leg.add_argument("--source-home", default=None, help="Legacy installation home directory.")
    p_leg.add_argument("--source-config", default=None, help="Legacy config.yaml path.")
    p_leg.add_argument("--source-data-dir", default=None, help="Legacy data directory.")
    p_leg.add_argument("--source-web-state-dir", default=None, help="Legacy web state directory.")
    p_leg.add_argument("--target-home", default=None, help="Target Mino home directory (default ~/.mino).")
    p_leg.add_argument("--target-config", default=None, help="Target Mino config.yaml path.")
    p_leg.add_argument("--target-data-dir", default=None, help="Target Mino data directory.")
    p_leg.add_argument("--target-web-state-dir", default=None, help="Target Mino web state directory.")
    p_leg.add_argument("--systemd-dir", action="append", default=None, help="Explicit systemd unit directory to inspect (repeatable).")
    p_leg.add_argument("--launchd-dir", action="append", default=None, help="Explicit launchd plist directory to inspect (repeatable).")
    p_leg.add_argument("--lock-path", action="append", default=None, help="Explicit legacy PID/lock path to inspect (repeatable).")
    p_leg.add_argument("--preview", action="store_true", default=False, help="Preview migration plan without writing (default).")
    p_leg.add_argument("--apply", action="store_true", default=False, help="Execute atomic migration (requires --confirm).")
    p_leg.add_argument("--rollback", action="store_true", default=False, help="Roll back unmodified migrated target files (requires --confirm).")
    p_leg.add_argument("--confirm", action="store_true", default=False, help="Explicit confirmation for --apply or --rollback.")
    p_leg.set_defaults(handler=_cmd_admin_migrate_legacy, needs_service=False)

    # 7. service {upgrade, api, web}
    p_svc = admin_sub.add_parser("service", parents=[shared_parent], help="Controlled release activation and independent local API/Web background services.")
    svc_sub = p_svc.add_subparsers(dest="subaction", metavar="<service-action>")
    p_upg = svc_sub.add_parser("upgrade", parents=[shared_parent], help="Preview or activate a prepared Linux release.")
    p_upg.add_argument("arguments", nargs=argparse.REMAINDER)
    p_upg.set_defaults(handler=_cmd_admin_service_upgrade, needs_service=False, suppress_handler_stdout=False)

    p_svc_api = svc_sub.add_parser("api", parents=[shared_parent], help="Manage the detached local loopback Mino HTTP API.")
    svc_api_sub = p_svc_api.add_subparsers(dest="service_api_cmd", metavar="<api-action>")
    for api_act in ("start", "stop", "restart", "status"):
        p_act = svc_api_sub.add_parser(api_act, parents=[shared_parent], help=f"{api_act} local loopback Mino HTTP API.")
        p_act.add_argument("--host", default=None, help="Loopback bind/status host override.")
        p_act.add_argument("--port", type=int, default=None, help="Loopback bind/status port override.")
        if api_act in {"start", "restart"}:
            p_act.add_argument("--wait", type=float, default=10.0, help="Seconds to wait for /health readiness.")
        p_act.set_defaults(handler=_cmd_admin_service_api(api_act), needs_service=False)

    p_svc_web = svc_sub.add_parser("web", parents=[shared_parent], help="Manage the detached local loopback Mino Web server.")
    svc_web_sub = p_svc_web.add_subparsers(dest="service_web_cmd", metavar="<web-action>")
    for web_act in ("start", "stop", "restart", "status"):
        p_act = svc_web_sub.add_parser(web_act, parents=[shared_parent], help=f"{web_act} local loopback Mino Web server.")
        p_act.add_argument("--host", default=None, help="Loopback listen IP override.")
        p_act.add_argument("--port", type=int, default=None, help="Loopback listen port override.")
        p_act.add_argument("--state-dir", default=None, help="Override web state directory.")
        if web_act in {"start", "restart", "status"}:
            p_act.add_argument("--check-account", default=None, help="Check whether account_id is included in web.visible_accounts without modifying config.")
        if web_act in {"start", "restart"}:
            p_act.add_argument("--wait", type=float, default=10.0, help="Seconds to wait for /login HTTP 200 readiness.")
        p_act.set_defaults(handler=_cmd_admin_service_web(web_act), needs_service=False)

    # 8. job {nav-summary, nav-close, daily, daily-job, init-nav, nav-record, nav-duplicates, nav-evidence, nav-holdings-evidence, nav-coverage, nav-recover, quality-refresh, report}
    p_job = admin_sub.add_parser("job", parents=[shared_parent], help="Scheduled NAV, quality-refresh, and report jobs.")
    job_sub = p_job.add_subparsers(dest="subaction", metavar="<job-action>")

    p_jns = job_sub.add_parser("nav-summary", parents=[shared_parent], help="Read-only NAV and position distribution for one account.")
    p_jns.add_argument("--account", required=True, help="Single explicit account ID.")
    p_jns.add_argument("--nav-date", default=None, help="NAV date (YYYY-MM-DD, default Beijing today).")
    p_jns.add_argument("--execution", choices=("service", "direct"), default=None, help="Execution mode: service or direct.")
    p_jns.add_argument("--price-timeout", dest="price_timeout", type=int, default=30, help="Price timeout seconds (default 30).")
    p_jns.add_argument("--run-id", default=None, help="Optional run ID for tracing.")
    p_jns.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_summary, command_label="mino admin job nav-summary"), needs_service=False)

    p_jnc = job_sub.add_parser("nav-close", parents=[shared_parent], help="Formal daily NAV settlement (dry-run by default).")
    nc_scope = p_jnc.add_mutually_exclusive_group(required=True)
    nc_scope.add_argument("--account", default=None, help="One or more comma-separated account IDs within nav.accounts.")
    nc_scope.add_argument("--all", dest="all_accounts", action="store_true", default=False, help="Close all active nav-enabled accounts in nav.accounts.")
    p_jnc.add_argument("--nav-date", default=None, help="NAV date (YYYY-MM-DD; default previous business day).")
    p_jnc.add_argument("--dry-run", action="store_true", default=True, help="Preview only (default).")
    p_jnc.add_argument("--write", dest="dry_run", action="store_false", help="Write official final NAV.")
    p_jnc.add_argument("--confirm", action="store_true", help="Required with --write.")
    p_jnc.add_argument("--overwrite", action="store_true", default=False, help="Overwrite existing NAV row (requires single explicit --account and --nav-date).")
    p_jnc.add_argument("--expected-plan-sha256", default=None, help="SHA-256 hash from --overwrite preview required when writing an overwrite.")
    p_jnc.add_argument("--reason", default=None, help="Non-empty audit reason required when modifying an existing NAV record.")
    p_jnc.add_argument("--allow-non-business-day", action="store_true", default=False, help="Allow non-business-day settlement (requires explicit --nav-date).")
    p_jnc.add_argument("--valuation-ref", default=None, help="Replay valuation evidence ref (requires single explicit --account and --nav-date).")
    p_jnc.add_argument("--execution", choices=("service", "direct"), default=None, help="Execution mode: service or direct.")
    p_jnc.add_argument("--price-timeout", dest="price_timeout", type=int, default=30, help="Price timeout seconds (default 30).")
    p_jnc.add_argument("--run-id", default=None, help="Optional run ID for tracing.")
    p_jnc.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_close, command_label="mino admin job nav-close"), needs_service=False)

    p_jd = job_sub.add_parser("daily", parents=[shared_parent], help="Calculate daily NAV and position distribution (dry-run by default).")
    _add_nav_write_args(p_jd)
    _add_service_args(p_jd)
    p_jd.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_daily, command_label="mino admin job daily"), needs_service=False)

    p_jdj = job_sub.add_parser("daily-job", parents=[shared_parent], help="Run unified single/multi-account daily NAV job.")
    p_jdj.add_argument("--timeout", type=int, default=30)
    p_jdj.add_argument("--price-timeout", dest="price_timeout", type=int, default=None)
    p_jdj.add_argument("--execution", choices=("service", "direct"), default=None)
    p_jdj.add_argument("--nav-date", default=None)
    p_jdj.add_argument("--run-date", default=None)
    p_jdj.add_argument("--accounts", default=None)
    p_jdj.add_argument("--account", default=None)
    p_jdj.add_argument("--dry-run", action="store_true", default=True)
    p_jdj.add_argument("--write", dest="dry_run", action="store_false")
    p_jdj.add_argument("--confirm", action="store_true")
    p_jdj.add_argument("--overwrite", action="store_true")
    p_jdj.add_argument("--expected-plan-sha256", default=None)
    p_jdj.add_argument("--reason", default=None)
    p_jdj.add_argument("--use-bulk-persist", action="store_true")
    p_jdj.add_argument(
        "--sync-futu-cash-mmf",
        action="store_true",
        help=(
            "Optional legacy pre-NAV Futu sync (sync_futu_dry_run defaults to None here, "
            "resolving to dry-run in preview and write under --write --confirm): "
            "in dry-run runs sync_cash_and_mmf(dry_run=True); under --write --confirm, "
            "accounts configured in futu.profiles run full Futu portfolio sync "
            "(sync_portfolio: securities + cash/MMF/pending), while unprofiled accounts "
            "attempt sync_cash_and_mmf(dry_run=False) (still failing closed on real OpenD "
            "without a configured profile)."
        ),
    )
    p_jdj.add_argument(
        "--sync-futu-dry-run",
        dest="sync_futu_dry_run",
        action="store_true",
        default=None,
        help=(
            "Force dry-run for the optional pre-NAV Futu sync (sync_cash_and_mmf(dry_run=True); "
            "rejected by daily-job holdings preflight when combined with --write --confirm)."
        ),
    )
    p_jdj.add_argument(
        "--sync-futu-write",
        dest="sync_futu_dry_run",
        action="store_false",
        help=(
            "Explicitly set sync_futu_dry_run=False for the optional pre-NAV Futu sync when "
            "--write --confirm is set (runs full sync_portfolio for accounts in futu.profiles; "
            "attempts sync_cash_and_mmf(dry_run=False) otherwise)."
        ),
    )
    p_jdj.add_argument("--force-non-business-day", action="store_true")
    p_jdj.add_argument("--include-disabled-accounts", action="store_true")
    p_jdj.add_argument("--run-id", default=None)
    p_jdj.add_argument("--valuation-ref", default=None)
    p_jdj.add_argument("--scheduled-morning", action="store_true", default=False)
    p_jdj.add_argument("--futu-sync-accounts", default=None)
    p_jdj.add_argument("--now-utc", default=None)
    _add_service_args(p_jdj)
    p_jdj.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_daily_job, command_label="mino admin job daily-job"), needs_service=False)

    p_jin = job_sub.add_parser("init-nav", parents=[shared_parent], help="Initialize first nav_history row.")
    p_jin.add_argument("--date", default=None)
    p_jin.add_argument("--timeout", type=int, default=30)
    p_jin.add_argument("--dry-run", action="store_true", default=True)
    p_jin.add_argument("--write", dest="dry_run", action="store_false")
    p_jin.add_argument("--confirm", action="store_true")
    p_jin.add_argument("--use-bulk-persist", action="store_true")
    p_jin.add_argument("--account", default=None)
    p_jin.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_init_nav, command_label="mino admin job init-nav"), needs_service=False)

    p_jnr = job_sub.add_parser("nav-record", parents=[shared_parent], help="Calculate and record NAV (dry-run by default).")
    _add_nav_write_args(p_jnr)
    _add_service_args(p_jnr)
    p_jnr.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_record, command_label="mino admin job nav-record"), needs_service=False)

    p_jnd = job_sub.add_parser("nav-duplicates", parents=[shared_parent], help="Audit duplicate nav_history rows.")
    p_jnd.add_argument("--account", default=None)
    _add_service_args(p_jnd)
    p_jnd.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_duplicates, command_label="mino admin job nav-duplicates"), needs_service=False)

    p_jne = job_sub.add_parser("nav-evidence", parents=[shared_parent], help="Prepare immutable historical NAV valuation evidence.")
    p_jne.add_argument("--account", required=True)
    p_jne.add_argument("--nav-date", required=True)
    p_jne.add_argument(
        "--source-valuation-ref",
        default=None,
        help="Verified daily_pending_prior_gap valuation_ref to repair with historical closing prices.",
    )
    p_jne.add_argument(
        "--allow-prior-fund-nav-days",
        type=int,
        default=0,
        help="Bounded lookback window (0..15 days) for Eastmoney OTC fund NAV when exact nav-date is not yet published.",
    )
    p_jne.add_argument("--source-run-id", default=None)
    p_jne.add_argument("--expected-holdings-digest", default=None)
    p_jne.add_argument("--expected-cash-flow-fingerprint", default=None)
    p_jne.add_argument("--source-effect-store-revision", default=None)
    p_jne.add_argument("--valuation-as-of", default=None)
    p_jne.add_argument("--usdcny", default=None)
    p_jne.add_argument("--hkdcny", default=None)
    p_jne.add_argument("--write", action="store_true")
    p_jne.add_argument("--confirm", action="store_true")
    p_jne.add_argument("--expected-digest", default=None)
    p_jne.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_evidence_prepare_historical, command_label="mino admin job nav-evidence"), needs_service=False)

    p_jhe = job_sub.add_parser("nav-holdings-evidence", parents=[shared_parent], help="Submit, list, or inspect local historical holdings evidence.")
    jhe_sub = p_jhe.add_subparsers(dest="evidence_cmd", metavar="<evidence-action>")
    p_jhe_sub = jhe_sub.add_parser("submit", parents=[shared_parent], help="Validate or persist historical holdings evidence JSON.")
    p_jhe_sub.add_argument("--account", required=True)
    p_jhe_sub.add_argument("--file", required=True)
    p_jhe_sub.add_argument("--apply", action="store_true", default=False)
    p_jhe_sub.add_argument("--confirm", action="store_true", default=False)
    p_jhe_sub.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_holdings_evidence, command_label="mino admin job nav-holdings-evidence submit"), needs_service=False)
    p_jhe_ls = jhe_sub.add_parser("list", parents=[shared_parent], help="List persisted historical holdings evidence for an account.")
    p_jhe_ls.add_argument("--account", required=True)
    p_jhe_ls.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_holdings_evidence, command_label="mino admin job nav-holdings-evidence list"), needs_service=False)
    p_jhe_ins = jhe_sub.add_parser("inspect", parents=[shared_parent], help="Inspect one persisted historical holdings evidence artifact.")
    p_jhe_ins.add_argument("--account", required=True)
    p_jhe_ins.add_argument("--digest", required=True)
    p_jhe_ins.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_holdings_evidence, command_label="mino admin job nav-holdings-evidence inspect"), needs_service=False)

    p_jcov = job_sub.add_parser("nav-coverage", parents=[shared_parent], help="Read-only per-account daily NAV coverage audit.")
    p_jcov.add_argument("--account", default=None)
    p_jcov.add_argument("--accounts", default=None)
    p_jcov.add_argument("--run-date", default=None)
    p_jcov.add_argument("--now-utc", default=None)
    p_jcov.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_coverage, command_label="mino admin job nav-coverage"), needs_service=False)

    p_jrec = job_sub.add_parser("nav-recover", parents=[shared_parent], help="Preview or execute historical NAV gap recovery.")
    p_jrec.add_argument("--account", required=True)
    p_jrec.add_argument("--date", action="append", default=None)
    p_jrec.add_argument("--dry-run", action="store_true", default=True)
    p_jrec.add_argument("--write", dest="dry_run", action="store_false")
    p_jrec.add_argument("--confirm", action="store_true", default=False)
    p_jrec.add_argument("--automatic", action="store_true", default=False)
    p_jrec.add_argument("--max-days-per-batch", type=int, default=None)
    p_jrec.add_argument("--no-agent-supplement", action="store_true", default=False)
    p_jrec.add_argument("--run-date", default=None)
    p_jrec.add_argument("--now-utc", default=None)
    p_jrec.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_recover, command_label="mino admin job nav-recover"), needs_service=False)

    p_nrpol = admin_sub.add_parser("nav-recovery", parents=[shared_parent], help="Manage per-account historical auto-recovery authorization and coverage start date.")
    nrpol_sub = p_nrpol.add_subparsers(dest="recovery_policy_cmd", metavar="<policy-action>")
    for act in ("status", "enable", "disable"):
        p_act = nrpol_sub.add_parser(act, parents=[shared_parent], help=f"{act} historical auto-recovery for an account.")
        p_act.add_argument("--account", required=True)
        if act in {"enable", "disable"}:
            p_act.add_argument("--reason", default=None)
        p_act.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_nav_recovery_policy, command_label=f"mino admin nav-recovery {act}"), needs_service=False)
    p_nrcov = nrpol_sub.add_parser(
        "set-coverage-start",
        parents=[shared_parent],
        help="Preview or set/clear an account's explicit NAV daily coverage start date (dry-run by default; requires --apply --confirm).",
    )
    p_nrcov.add_argument("--account", required=True)
    cov_target = p_nrcov.add_mutually_exclusive_group(required=True)
    cov_target.add_argument("--date", default=None, help="Coverage start date (YYYY-MM-DD, not later than Beijing today).")
    cov_target.add_argument("--clear", action="store_true", default=False, help="Clear coverage_start_date to restore full-history coverage auditing.")
    p_nrcov.add_argument("--reason", default=None, help="Optional audit reason.")
    p_nrcov.add_argument("--apply", action="store_true", default=False, help="Persist coverage_start_date change (requires --confirm).")
    p_nrcov.add_argument("--confirm", action="store_true", default=False, help="Explicit confirmation required with --apply.")
    p_nrcov.set_defaults(
        handler=_wrap_admin_op(admin_ops.cmd_nav_recovery_policy, command_label="mino admin nav-recovery set-coverage-start"),
        needs_service=False,
    )

    p_sched = admin_sub.add_parser("schedule", parents=[shared_parent], help="Inspect or manage single-task daily NAV OS schedule.")
    sched_sub = p_sched.add_subparsers(dest="schedule_cmd", metavar="<schedule-action>")
    for act in ("status", "enable", "disable"):
        p_sact = sched_sub.add_parser(act, parents=[shared_parent], help=f"{act} daily NAV OS schedule.")
        p_sact.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_schedule, command_label=f"mino admin schedule {act}"), needs_service=False)

    p_jqr = job_sub.add_parser("quality-refresh", parents=[shared_parent], help="Rebuild and publish local quality artifact.")
    p_jqr.add_argument("--accounts", default=None)
    p_jqr.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_quality_refresh, command_label="mino admin job quality-refresh"), needs_service=False)

    p_jrep = job_sub.add_parser("report", parents=[shared_parent], help="Preview report data (read-only).")
    p_jrep.add_argument("type", choices=["daily", "monthly", "yearly"])
    p_jrep.add_argument("--preview", action="store_true")
    p_jrep.add_argument("--timeout", type=int, default=30)
    p_jrep.add_argument("--account", default=None)
    _add_service_args(p_jrep)
    p_jrep.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_report, command_label="mino admin job report"), needs_service=False)

    # 9. audit {holdings, cash-flow, receipts, events, compensation, futu}
    p_aud = admin_sub.add_parser("audit", parents=[shared_parent], help="Workflow audit, reconciliation, receipts, events, compensation, and Futu ops.")
    aud_sub = p_aud.add_subparsers(dest="subaction", metavar="<audit-domain>")

    # 9a. audit holdings
    p_ah = aud_sub.add_parser("holdings", parents=[shared_parent], help="Holdings workflow audit and maintenance.")
    ah_sub = p_ah.add_subparsers(dest="audit_holdings_cmd", metavar="<action>")

    p_ah_ch = ah_sub.add_parser("changes", parents=[shared_parent], help="Observe non-Futu holding changes.")
    ah_ch_sub = p_ah_ch.add_subparsers(dest="changes_cmd", metavar="<op>")
    for op in ("init", "scan", "status"):
        c_p = ah_ch_sub.add_parser(op, parents=[shared_parent])
        if op != "status":
            c_p.add_argument("--apply", action="store_true")
            c_p.add_argument("--confirm", action="store_true")
        if op == "init":
            c_p.add_argument("--rebuild", action="store_true")
        c_p.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_holdings_changes, command_label=f"mino admin audit holdings changes {op}"), needs_service=False)

    p_ah_rec = ah_sub.add_parser("reconcile", parents=[shared_parent], help="Fresh-read and validate holdings.")
    rec_scope = p_ah_rec.add_mutually_exclusive_group()
    rec_scope.add_argument("--account", default=None)
    rec_scope.add_argument("--record-id", default=None)
    rec_act = p_ah_rec.add_mutually_exclusive_group()
    rec_act.add_argument("--notify", action="store_true")
    rec_act.add_argument("--apply", action="store_true")
    p_ah_rec.add_argument("--confirm", action="store_true")
    p_ah_rec.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_holdings_reconcile, command_label="mino admin audit holdings reconcile"), needs_service=False)

    p_ah_cases = ah_sub.add_parser("cases", parents=[shared_parent], help="List or show holdings cases.")
    p_ah_cases.add_argument("--account", default=None)
    p_ah_cases.add_argument("--state", default=None)
    p_ah_cases.add_argument("--case-key", default=None)
    p_ah_cases.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_holdings_cases, command_label="mino admin audit holdings cases"), needs_service=False)

    p_ah_res = ah_sub.add_parser("resolve", parents=[shared_parent], help="Resolve one conflict case.")
    p_ah_res.add_argument("--case-key", required=True)
    p_ah_res.add_argument("--decision", required=True, choices=("accept-proposed", "keep-current"))
    p_ah_res.add_argument("--reason", required=True)
    p_ah_res.add_argument("--confirm", action="store_true")
    p_ah_res.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_holdings_resolve, command_label="mino admin audit holdings resolve"), needs_service=False)

    p_ah_rcov = ah_sub.add_parser("recover", parents=[shared_parent], help="Classify one uncertain apply.")
    p_ah_rcov.add_argument("--case-key", required=True)
    p_ah_rcov.add_argument("--confirm", action="store_true")
    p_ah_rcov.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_holdings_recover, command_label="mino admin audit holdings recover"), needs_service=False)

    p_ah_ev = ah_sub.add_parser("events", parents=[shared_parent], help="Feishu holdings event ingress.")
    ah_ev_sub = p_ah_ev.add_subparsers(dest="holdings_events_cmd", metavar="<op>")
    p_ah_ev_s = ah_ev_sub.add_parser("status", parents=[shared_parent])
    p_ah_ev_s.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_holdings_events_status, command_label="mino admin audit holdings events status", suppress_debug_traceback=True), needs_service=False, redact_debug_output=True)
    p_ah_ev_sub = ah_ev_sub.add_parser("subscribe", parents=[shared_parent])
    p_ah_ev_sub.add_argument("--confirm", action="store_true")
    p_ah_ev_sub.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_holdings_events_subscribe, command_label="mino admin audit holdings events subscribe", suppress_debug_traceback=True), needs_service=False, redact_debug_output=True)
    p_ah_ev_l = ah_ev_sub.add_parser("listen", parents=[shared_parent])
    p_ah_ev_l.add_argument("--confirm", action="store_true")
    p_ah_ev_l.add_argument("--poll-seconds", type=float, default=1.0)
    p_ah_ev_l.add_argument("--limit", type=int, default=100)
    p_ah_ev_l.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_holdings_events_listen, command_label="mino admin audit holdings events listen", suppress_debug_traceback=True), needs_service=False, redact_debug_output=True)

    # 9b. audit cash-flow
    p_acf = aud_sub.add_parser("cash-flow", parents=[shared_parent], help="Cash-flow ledger maintenance and effects workflow.")
    acf_sub = p_acf.add_subparsers(dest="audit_cf_cmd", metavar="<action>")

    p_acf_dup = acf_sub.add_parser("duplicates", parents=[shared_parent], help="Audit canonical cash-flow duplicate groups.")
    p_acf_dup.add_argument("--account", default=None)
    p_acf_dup.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_duplicates, command_label="mino admin audit cash-flow duplicates"), needs_service=False)

    p_acf_rec = acf_sub.add_parser("reconcile", parents=[shared_parent], help="Fill generated fields for manual cash_flow rows.")
    p_acf_rec.add_argument("--account", default=None)
    p_acf_rec.add_argument("--record-id", default=None)
    p_acf_rec.add_argument("--exchange-rate", type=float, default=None)
    p_acf_rec.add_argument("--rate-date", default=None)
    p_acf_rec.add_argument("--rate-source", default=None)
    p_acf_rec.add_argument("--apply", action="store_true")
    p_acf_rec.add_argument("--confirm", action="store_true")
    p_acf_rec.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_reconcile, command_label="mino admin audit cash-flow reconcile"), needs_service=False)

    p_acf_rev = acf_sub.add_parser("review", parents=[shared_parent], help="Scan and show unresolved effects.")
    p_acf_rev.add_argument("--account", default=None)
    p_acf_rev.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_review, command_label="mino admin audit cash-flow review"), needs_service=False)

    p_acf_eff = acf_sub.add_parser("effects", parents=[shared_parent], help="Durable cash-flow holding effect workflow.")
    eff_sub = p_acf_eff.add_subparsers(dest="cash_flow_effects_cmd", metavar="<op>")

    p_ei = eff_sub.add_parser("init", parents=[shared_parent])
    p_ei.add_argument("--cutover-date", required=True)
    p_ei.add_argument("--confirm", action="store_true")
    p_ei.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_init, command_label="mino admin audit cash-flow effects init"), needs_service=False)

    p_es = eff_sub.add_parser("scan", parents=[shared_parent])
    p_es.add_argument("--account", default=None)
    p_es.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_scan, command_label="mino admin audit cash-flow effects scan"), needs_service=False)

    p_el = eff_sub.add_parser("list", parents=[shared_parent], help="List cash-flow effects for one account (--account) or across all accounts (--all).")
    p_el_scope = p_el.add_mutually_exclusive_group(required=True)
    p_el_scope.add_argument("--account", default=None, help="Filter by account ID.")
    p_el_scope.add_argument("--all", dest="all_accounts", action="store_true", default=False, help="List across all accounts.")
    p_el.add_argument("--all-versions", action="store_true")
    p_el.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_list, command_label="mino admin audit cash-flow effects list"), needs_service=False)

    p_esh = eff_sub.add_parser("show", parents=[shared_parent], help="Show one cash-flow effect (pass --account to verify ownership).")
    p_esh.add_argument("--account", default=None, help="Expected owning account ID for ownership verification.")
    p_esh.add_argument("--effect-id", required=True)
    p_esh.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_show, command_label="mino admin audit cash-flow effects show"), needs_service=False)

    p_ep = eff_sub.add_parser("preview", parents=[shared_parent], help="Preview one cash-flow effect (requires --account to verify ownership).")
    p_ep.add_argument("--account", required=True, help="Expected owning account ID for ownership verification.")
    p_ep.add_argument("--effect-id", required=True)
    p_ep.add_argument("--external-action", default=None, help="Action: apply_delta, already_reflected, accept_current, or restore (omit for pure Futu).")
    p_ep.add_argument("--posted-date", default=None, help="Routine Futu arrival date (YYYY-MM-DD).")
    p_ep.add_argument("--arrival-confirmed", action="store_true", default=False, help="Confirm funds arrived for routine Futu posting.")
    p_ep.add_argument("--futu-entry-ref")
    p_ep.add_argument("--futu-posted-at")
    p_ep.add_argument("--historical-apply", action="store_true")
    p_ep.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_preview, command_label="mino admin audit cash-flow effects preview"), needs_service=False)

    p_ec = eff_sub.add_parser("confirm", parents=[shared_parent], help="Confirm one previewed cash-flow effect (requires --account; does not batch-dispatch receipts).")
    p_ec.add_argument("--account", required=True, help="Expected owning account ID for ownership verification.")
    p_ec.add_argument("--effect-id", required=True)
    p_ec.add_argument("--preview-hash", required=True)
    p_ec.add_argument("--external-action", default=None, help="Action: apply_delta, already_reflected, accept_current, or restore (omit for pure Futu).")
    p_ec.add_argument("--posted-date", default=None, help="Routine Futu arrival date (YYYY-MM-DD).")
    p_ec.add_argument("--arrival-confirmed", action="store_true", default=False, help="Confirm funds arrived for routine Futu posting.")
    p_ec.add_argument("--futu-entry-ref")
    p_ec.add_argument("--futu-posted-at")
    p_ec.add_argument("--historical-apply", action="store_true")
    p_ec.add_argument("--confirm", action="store_true")
    p_ec.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_confirm, command_label="mino admin audit cash-flow effects confirm"), needs_service=False)

    p_ero = eff_sub.add_parser("record-only", parents=[shared_parent])
    p_ero.add_argument("--effect-id", required=True)
    p_ero.add_argument("--confirm", action="store_true")
    p_ero.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_record_only, command_label="mino admin audit cash-flow effects record-only"), needs_service=False)

    p_ert = eff_sub.add_parser("retry", parents=[shared_parent])
    p_ert.add_argument("--effect-id", required=True)
    p_ert.add_argument("--confirm", action="store_true")
    p_ert.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_retry, command_label="mino admin audit cash-flow effects retry"), needs_service=False)

    p_ea = eff_sub.add_parser("audit", parents=[shared_parent])
    p_ea.add_argument("--account", required=True)
    p_ea.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_audit, command_label="mino admin audit cash-flow effects audit"), needs_service=False)

    p_erc = eff_sub.add_parser("recover", parents=[shared_parent])
    p_erc.add_argument("--effect-id", required=True)
    p_erc.add_argument("--apply", action="store_true")
    p_erc.add_argument("--confirm", action="store_true")
    p_erc.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_recover, command_label="mino admin audit cash-flow effects recover"), needs_service=False)

    p_erl = eff_sub.add_parser("resolve-legacy-applying", parents=[shared_parent])
    p_erl.add_argument("--effect-id", required=True)
    p_erl.add_argument("--decision", required=True, choices=("mark_applied", "mark_stale", "mark_compensation_pending"))
    p_erl.add_argument("--observed-snapshot-digest")
    p_erl.add_argument("--observed-balance")
    p_erl.add_argument("--reason", required=True)
    p_erl.add_argument("--dry-run", action="store_true")
    p_erl.add_argument("--confirm", action="store_true")
    p_erl.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_resolve_legacy_applying, command_label="mino admin audit cash-flow effects resolve-legacy-applying"), needs_service=False)

    p_eb = eff_sub.add_parser("backup", parents=[shared_parent])
    p_eb.add_argument("--output", required=True)
    p_eb.add_argument("--confirm", action="store_true")
    p_eb.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_backup, command_label="mino admin audit cash-flow effects backup"), needs_service=False)

    p_eat = eff_sub.add_parser("audit-timestamp", parents=[shared_parent])
    p_eat.add_argument("--account", required=True)
    p_eat.add_argument("--plan-file", required=True)
    p_eat.add_argument("--apply", action="store_true")
    p_eat.add_argument("--confirm", action="store_true")
    p_eat.add_argument("--backup")
    p_eat.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_cash_flow_effects_audit_timestamp, command_label="mino admin audit cash-flow effects audit-timestamp"), needs_service=False)

    # 9c. audit receipts
    p_ar = aud_sub.add_parser("receipts", parents=[shared_parent], help="Durable notification delivery outbox.")
    ar_sub = p_ar.add_subparsers(dest="receipts_cmd", metavar="<op>")
    p_ar_d = ar_sub.add_parser("dispatch", parents=[shared_parent])
    p_ar_d.add_argument("--limit", type=int, default=100)
    p_ar_d.add_argument("--confirm", action="store_true")
    p_ar_d.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_receipts_dispatch, command_label="mino admin audit receipts dispatch"), needs_service=False)
    p_ar_r = ar_sub.add_parser("resolve", parents=[shared_parent])
    p_ar_r.add_argument("--receipt-key", required=True)
    p_ar_r.add_argument("--decision", required=True, choices=("retry", "mark-sent"))
    p_ar_r.add_argument("--confirm", action="store_true")
    p_ar_r.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_receipts_resolve, command_label="mino admin audit receipts resolve"), needs_service=False)

    # 9d. audit events
    p_ae = aud_sub.add_parser("events", parents=[shared_parent], help="Combined Feishu Bitable event ingress.")
    ae_sub = p_ae.add_subparsers(dest="events_cmd", metavar="<op>")
    p_ae_s = ae_sub.add_parser("status", parents=[shared_parent])
    p_ae_s.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_events_status, command_label="mino admin audit events status", suppress_debug_traceback=True), needs_service=False, redact_debug_output=True)
    p_ae_sub = ae_sub.add_parser("subscribe", parents=[shared_parent])
    p_ae_sub.add_argument("--confirm", action="store_true")
    p_ae_sub.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_events_subscribe, command_label="mino admin audit events subscribe", suppress_debug_traceback=True), needs_service=False, redact_debug_output=True)
    p_ae_l = ae_sub.add_parser("listen", parents=[shared_parent])
    p_ae_l.add_argument("--confirm", action="store_true")
    p_ae_l.add_argument("--poll-seconds", type=float, default=1.0)
    p_ae_l.add_argument("--limit", type=int, default=100)
    p_ae_l.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_events_listen, command_label="mino admin audit events listen", suppress_debug_traceback=True), needs_service=False, redact_debug_output=True)

    # 9e. audit compensation
    p_ac = aud_sub.add_parser("compensation", parents=[shared_parent], help="Durable compensation tasks.")
    ac_sub = p_ac.add_subparsers(dest="compensation_cmd", metavar="<op>")
    p_ac_l = ac_sub.add_parser("list", parents=[shared_parent])
    p_ac_l.add_argument("--include-resolved", action="store_true")
    p_ac_l.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_compensation_list, command_label="mino admin audit compensation list"), needs_service=False)
    p_ac_r = ac_sub.add_parser("retry", parents=[shared_parent])
    p_ac_r.add_argument("--task-id", required=True)
    p_ac_r.add_argument("--confirm", action="store_true")
    p_ac_r.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_compensation_retry, command_label="mino admin audit compensation retry"), needs_service=False)

    # 9f. audit futu
    p_af = aud_sub.add_parser("futu", parents=[shared_parent], help="Futu operational commands.")
    af_sub = p_af.add_subparsers(dest="futu_cmd", metavar="<op>")
    p_af_a = af_sub.add_parser("accounts", parents=[shared_parent])
    p_af_a.add_argument("--market", required=True, choices=("US", "HK"))
    p_af_a.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_futu_accounts, command_label="mino admin audit futu accounts"), needs_service=False)
    p_af_s = af_sub.add_parser("sync", parents=[shared_parent], help="Synchronize Futu holdings and/or cash/MMF balances (dry-run by default; requires explicit --account).")
    p_af_s.add_argument("--account", required=True, help="Explicit target account ID.")
    p_af_s.add_argument(
        "--scope",
        action=StrictChoiceAction,
        choices=("all", "cash-mmf"),
        default="all",
        help="Sync scope: all (securities + cash/MMF/pending, default) or cash-mmf (cash/MMF/pending only; never syncs securities).",
    )
    p_af_s.add_argument("--dry-run", action="store_true", default=True)
    p_af_s.add_argument("--write", dest="dry_run", action="store_false")
    p_af_s.add_argument("--confirm", action="store_true")
    p_af_s.add_argument("--allow-empty-stock-snapshot", action="store_true")
    _add_service_args(p_af_s)
    p_af_s.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_futu_sync, command_label="mino admin audit futu sync"), needs_service=False)

    p_af_mr = af_sub.add_parser("mmf-record", parents=[shared_parent], help="Preview or record an App MMF transfer receipt (snapshot-id optional on preview, required on --confirm).")
    p_af_mc = af_sub.add_parser(
        "mmf-reconcile",
        parents=[shared_parent],
        help="List eligible OpenD MMF settlement candidates in preview (snapshot-id optional on preview); pass explicit --snapshot-id, --flow-id, and --confirm to reconcile (never scores, pre-selects, or auto-publishes).",
    )
    for fp in (p_af_mr, p_af_mc):
        fp.add_argument("--account", required=True)
        fp.add_argument("--snapshot-id", default=None, help="Verified balance snapshot ID (optional on preview; required on --confirm).")
        fp.add_argument("--receipt-id", required=True)
        fp.add_argument("--confirm", action="store_true")
        fp.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_futu_mmf_receipt, command_label="mino admin audit futu mmf"), needs_service=False)
    p_af_mr.add_argument("--direction", required=True, choices=("subscription", "redemption"))
    p_af_mr.add_argument("--currency", required=True, choices=("CNY", "HKD", "USD"))
    p_af_mr.add_argument("--request-date", required=True)
    p_af_mr.add_argument("--cancelled", action="store_true")
    p_af_mr.add_argument("--amount", required=True)
    p_af_mr.add_argument("--source-debit", required=True)
    p_af_mr.add_argument("--target-credit", required=True)
    p_af_mc.add_argument("--clearing-date", required=True)
    p_af_mc.add_argument("--flow-id", action="append", default=[])

    p_af_mp = af_sub.add_parser("mmf-publish", parents=[shared_parent], help="Preview or publish shared MMF valuation evidence (--confirm re-reads live evidence and verifies readback).")
    p_af_mp.add_argument("--account", required=True)
    p_af_mp.add_argument("--confirm", action="store_true")
    p_af_mp.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_futu_mmf_publish, command_label="mino admin audit futu mmf-publish"), needs_service=False)

    # 10. events {status, subscribe, listen} (unified entrypoint with required --scope)
    p_ev = admin_sub.add_parser("events", parents=[shared_parent], help="Unified Feishu Bitable event ingress (requires explicit --scope).")
    ev_sub = p_ev.add_subparsers(dest="subaction", metavar="<events-action>")

    p_ev_s = ev_sub.add_parser("status", parents=[shared_parent], help="Inspect local/config event ingress status for the selected scope.")
    p_ev_s.add_argument("--scope", required=True, action=StrictChoiceAction, choices=("holdings", "holdings-and-cash-flow"), help="Event ingress scope.")
    p_ev_s.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_admin_events_status, command_label="mino admin events status", suppress_debug_traceback=True), needs_service=False, redact_debug_output=True)

    p_ev_sub = ev_sub.add_parser("subscribe", parents=[shared_parent], help="Subscribe Feishu Bitable record-change events for the selected scope.")
    p_ev_sub.add_argument("--scope", required=True, action=StrictChoiceAction, choices=("holdings", "holdings-and-cash-flow"), help="Event ingress scope.")
    p_ev_sub.add_argument("--confirm", action="store_true")
    p_ev_sub.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_admin_events_subscribe, command_label="mino admin events subscribe", suppress_debug_traceback=True), needs_service=False, redact_debug_output=True)

    p_ev_l = ev_sub.add_parser("listen", parents=[shared_parent], help="Run Feishu Bitable event listener for the selected scope.")
    p_ev_l.add_argument("--scope", required=True, action=StrictChoiceAction, choices=("holdings", "holdings-and-cash-flow"), help="Event ingress scope.")
    p_ev_l.add_argument("--confirm", action="store_true")
    p_ev_l.add_argument("--poll-seconds", type=float, default=1.0)
    p_ev_l.add_argument("--limit", type=int, default=100)
    p_ev_l.set_defaults(handler=_wrap_admin_op(admin_ops.cmd_admin_events_listen, command_label="mino admin events listen", suppress_debug_traceback=True), needs_service=False, redact_debug_output=True)

    # 11. auth {init, status}
    p_auth = admin_sub.add_parser("auth", parents=[shared_parent], help="Manage Mino login credentials.")
    auth_sub = p_auth.add_subparsers(dest="subaction", metavar="<auth-action>")
    p_auth_init = auth_sub.add_parser("init", parents=[shared_parent], help="Interactively initialize login account in auth.sqlite3.")
    p_auth_init.add_argument("--username", default="user", help="Login username (default: user).")
    p_auth_init.add_argument("--state-dir", default=None, help="Override web state directory.")
    p_auth_init.set_defaults(handler=_cmd_admin_auth_init, needs_service=False, suppress_handler_stdout=False)
    p_auth_status = auth_sub.add_parser("status", parents=[shared_parent], help="Inspect auth.sqlite3 status (read-only).")
    p_auth_status.add_argument("--state-dir", default=None, help="Override web state directory.")
    p_auth_status.set_defaults(handler=_cmd_admin_auth_status, needs_service=False)
