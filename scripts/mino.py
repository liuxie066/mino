#!/usr/bin/env python3
"""Thin entrypoint for the Mino CLI."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import sys
from typing import Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _is_lightweight_auth_invocation(raw: Sequence[str]) -> Optional[tuple[str, list[str]]]:
    """Detect `mino [global flags] admin auth {init,status} [flags]` without heavy CLI imports.

    Returns `(subaction, remaining_argv)` if matched, else None.
    """
    if "--schema" in raw or "-h" in raw or "--help" in raw:
        return None
    global_value_flags = {"--format", "--config", "--data-dir", "--db-path"}
    global_bool_flags = {"--json", "--debug"}
    prefix_flags: list[str] = []
    idx = 0
    n = len(raw)
    while idx < n and raw[idx].startswith("-"):
        tok = raw[idx]
        if tok in global_bool_flags:
            prefix_flags.append(tok)
            idx += 1
        elif tok in global_value_flags and idx + 1 < n:
            prefix_flags.extend([tok, raw[idx + 1]])
            idx += 2
        elif any(tok.startswith(f"{f}=") for f in global_value_flags):
            prefix_flags.append(tok)
            idx += 1
        else:
            return None
    if idx + 3 <= n and raw[idx : idx + 2] == ["admin", "auth"] and raw[idx + 2] in {"init", "status"}:
        return (raw[idx + 2], [*prefix_flags, *raw[idx + 3 :]])
    return None


def _emit_lightweight_err(command: str, code: str, message: str, *, as_json: bool, exit_code: int = 1, details: dict | None = None) -> int:
    if as_json:
        err: dict = {"code": code, "message": message, "retryable": False}
        if details:
            err["details"] = details
        payload = {
            "version": "1.0",
            "success": False,
            "status": "error",
            "data": None,
            "meta": {
                "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "command": command,
            },
            "warnings": [],
            "error": err,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"[{code}] {message}", file=sys.stderr)
    return exit_code


def _build_lightweight_auth_env(args: argparse.Namespace) -> tuple[dict[str, str], Path | None]:
    env = dict(os.environ)
    if getattr(args, "state_dir", None):
        env["MINO_WEB_STATE_DIR"] = str(args.state_dir)
        env.pop("PM_WEB_STATE_DIR", None)
    config_arg: Path | None = None
    if getattr(args, "config", None):
        raw_cfg = Path(args.config).expanduser()
        if not raw_cfg.is_absolute():
            raw_cfg = Path.cwd() / raw_cfg
        config_arg = (
            raw_cfg.parent.resolve(strict=False) / raw_cfg.name
            if raw_cfg.name and raw_cfg.name not in (".", "..")
            else raw_cfg.resolve(strict=False)
        )
        env["MINO_CONFIG_FILE"] = str(config_arg)
        env.pop("PORTFOLIO_CONFIG_FILE", None)
    if getattr(args, "data_dir", None):
        env["MINO_DATA_DIR"] = str(Path(args.data_dir).expanduser())
        env.pop("PM_DATA_DIR", None)
    if getattr(args, "db_path", None):
        env["MINO_SQLITE_DB_PATH"] = str(Path(args.db_path).expanduser())
        env.pop("PM_SQLITE_DB_PATH", None)
    return env, config_arg


def _run_lightweight_auth_status(rest: Sequence[str]) -> int:
    """Execute `mino admin auth status` (read-only, zero heavy runtime imports)."""
    from src.web.auth import inspect_auth_store
    from src.web.config import detect_ambiguous_managed_web_state_dir, load_web_settings

    command = "mino admin auth status"
    parser = argparse.ArgumentParser(prog=command)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--config", default=None)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--db-path", default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--format", default=None, choices=["table", "json", "csv"])
    args = parser.parse_args(list(rest))

    if args.json and args.format is not None and args.format != "json":
        return _emit_lightweight_err(
            command,
            "FORMAT_CONFLICT",
            f"--json conflicts with --format {args.format}",
            as_json=True,
            exit_code=2,
        )
    as_json = bool(args.json or args.format == "json")

    try:
        env, config_arg = _build_lightweight_auth_env(args)
        ambiguous = detect_ambiguous_managed_web_state_dir(
            config_arg, environ=env, repo_root=REPO_ROOT
        )
        if ambiguous is not None:
            return _emit_lightweight_err(
                command,
                "AMBIGUOUS_MANAGED_STATE_DIR",
                f"检测到既有受管认证库 {ambiguous['legacy_auth_db_path']}，请显式传入 --state-dir 或配置 MINO_WEB_STATE_DIR / web.state_dir 后重试",
                as_json=as_json,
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
            return _emit_lightweight_err(
                command,
                code_map[str(info["status"])],
                str(info.get("error") or "认证库异常"),
                as_json=as_json,
                exit_code=1,
                details=data,
            )
        if as_json:
            payload = {
                "version": "1.0",
                "success": True,
                "status": "ok",
                "data": data,
                "meta": {
                    "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "command": command,
                    "admin_only": True,
                },
                "warnings": [],
                "error": None,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"auth_status: {data['status']} ({data['auth_db_path']})")
        return 0
    except (ValueError, OSError) as exc:
        return _emit_lightweight_err(command, "AUTH_STATUS_FAILED", str(exc), as_json=as_json, exit_code=1)


def _run_lightweight_auth_init(rest: Sequence[str]) -> int:
    """Execute `mino admin auth init` with zero heavy runtime imports."""
    from src.web.auth import (
        AuthStore,
        AuthStoreAlreadyInitializedError,
        InvalidPasswordError,
        inspect_auth_store,
    )
    from src.web.config import detect_ambiguous_managed_web_state_dir, load_web_settings

    command = "mino admin auth init"
    parser = argparse.ArgumentParser(prog=command)
    parser.add_argument("--username", default="user")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--config", default=None)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--db-path", default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--format", default=None, choices=["table", "json", "csv"])
    args = parser.parse_args(list(rest))

    if args.json and args.format is not None and args.format != "json":
        return _emit_lightweight_err(
            command,
            "FORMAT_CONFLICT",
            f"--json conflicts with --format {args.format}",
            as_json=True,
            exit_code=2,
        )
    as_json = bool(args.json or args.format == "json")

    try:
        env, config_arg = _build_lightweight_auth_env(args)
        ambiguous = detect_ambiguous_managed_web_state_dir(
            config_arg, environ=env, repo_root=REPO_ROOT
        )
        if ambiguous is not None:
            return _emit_lightweight_err(
                command,
                "AMBIGUOUS_MANAGED_STATE_DIR",
                f"检测到既有受管认证库 {ambiguous['legacy_auth_db_path']}，请显式传入 --state-dir 或配置 MINO_WEB_STATE_DIR / web.state_dir，避免在 {ambiguous['resolved_state_dir']} 误建第二份认证库",
                as_json=as_json,
                exit_code=1,
                details=ambiguous,
            )
        settings = load_web_settings(config_arg, environ=env, repo_root=REPO_ROOT)
        existing_info = inspect_auth_store(settings.auth_db_path)
        if existing_info["status"] == "corrupted":
            return _emit_lightweight_err(
                command,
                "AUTH_STORE_CORRUPTED",
                str(existing_info.get("error") or "认证数据库已损坏，拒绝重置或覆盖"),
                as_json=as_json,
                exit_code=1,
                details=existing_info,
            )
        if existing_info["status"] == "unsafe_path":
            return _emit_lightweight_err(
                command,
                "AUTH_PATH_UNSAFE",
                str(existing_info.get("error") or "认证路径不安全"),
                as_json=as_json,
                exit_code=1,
                details=existing_info,
            )
        if existing_info["status"] == "unsafe_permissions":
            return _emit_lightweight_err(
                command,
                "AUTH_PERMISSIONS_UNSAFE",
                str(existing_info.get("error") or "认证目录或文件权限不安全，拒绝修改或初始化"),
                as_json=as_json,
                exit_code=1,
                details=existing_info,
            )
        try:
            first = getpass.getpass("设置初始密码：", stream=sys.stderr)
            second = getpass.getpass("再次输入密码：", stream=sys.stderr)
        except TypeError:
            first = getpass.getpass("设置初始密码：")
            second = getpass.getpass("再次输入密码：")
        if first != second:
            return _emit_lightweight_err(command, "PASSWORD_MISMATCH", "两次输入的密码不一致", as_json=as_json, exit_code=1)
        store = AuthStore.initialize(settings.auth_db_path, first, username=str(args.username))
        data = {
            "initialized": True,
            "username": str(args.username),
            "auth_db_path": str(store.path),
            "state_dir": str(settings.state_dir),
        }
        if as_json:
            payload = {
                "version": "1.0",
                "success": True,
                "status": "ok",
                "data": data,
                "meta": {
                    "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "command": command,
                    "admin_only": True,
                },
                "warnings": [],
                "error": None,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"initialized auth user '{data['username']}' at {data['auth_db_path']}")
        return 0
    except AuthStoreAlreadyInitializedError as exc:
        return _emit_lightweight_err(command, "AUTH_ALREADY_INITIALIZED", str(exc), as_json=as_json, exit_code=1)
    except InvalidPasswordError as exc:
        return _emit_lightweight_err(command, "INVALID_PASSWORD", str(exc), as_json=as_json, exit_code=2)
    except (ValueError, OSError) as exc:
        return _emit_lightweight_err(command, "AUTH_INIT_FAILED", str(exc), as_json=as_json, exit_code=1)


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    lightweight = _is_lightweight_auth_invocation(raw)
    if lightweight is not None:
        subaction, rest = lightweight
        if subaction == "status":
            return _run_lightweight_auth_status(rest)
        return _run_lightweight_auth_init(rest)
    from src.cli.main import main as cli_main

    return cli_main(raw)


if __name__ == "__main__":
    raise SystemExit(main())
