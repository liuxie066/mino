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


def _is_lightweight_auth_init_invocation(raw: Sequence[str]) -> Optional[list[str]]:
    """Detect `mino [global flags] admin auth init [flags]` without importing heavy CLI modules.

    Returns the remaining argv (global flags + action flags) if matched, else None.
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
    if idx + 3 <= n and raw[idx : idx + 3] == ["admin", "auth", "init"]:
        return [*prefix_flags, *raw[idx + 3 :]]
    return None


def _run_lightweight_auth_init(rest: Sequence[str]) -> int:
    """Execute `mino admin auth init` with zero heavy runtime imports."""
    from src.web.auth import AuthStore, AuthStoreAlreadyInitializedError, InvalidPasswordError
    from src.web.config import load_web_settings

    parser = argparse.ArgumentParser(prog="mino admin auth init")
    parser.add_argument("--username", default="user")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--config", default=None)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--db-path", default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--format", default=None, choices=["table", "json", "csv"])
    args = parser.parse_args(list(rest))

    def _emit_err(code: str, message: str, *, as_json: bool, exit_code: int = 1) -> int:
        if as_json:
            payload = {
                "version": "1.0",
                "success": False,
                "status": "error",
                "data": None,
                "meta": {
                    "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "command": "mino admin auth init",
                },
                "warnings": [],
                "error": {"code": code, "message": message, "retryable": False},
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"[{code}] {message}", file=sys.stderr)
        return exit_code

    if args.json and args.format is not None and args.format != "json":
        return _emit_err(
            "FORMAT_CONFLICT",
            f"--json conflicts with --format {args.format}",
            as_json=True,
            exit_code=2,
        )
    as_json = bool(args.json or args.format == "json")

    try:
        env = dict(os.environ)
        if args.state_dir:
            env["MINO_WEB_STATE_DIR"] = str(args.state_dir)
            env.pop("PM_WEB_STATE_DIR", None)
        if args.config:
            env["MINO_CONFIG_FILE"] = str(Path(args.config).expanduser())
            env.pop("PORTFOLIO_CONFIG_FILE", None)
        if args.data_dir:
            env["MINO_DATA_DIR"] = str(Path(args.data_dir).expanduser())
            env.pop("PM_DATA_DIR", None)
        if args.db_path:
            env["MINO_SQLITE_DB_PATH"] = str(Path(args.db_path).expanduser())
            env.pop("PM_SQLITE_DB_PATH", None)
        config_arg = Path(args.config).expanduser() if args.config else None
        settings = load_web_settings(config_arg, environ=env, repo_root=REPO_ROOT)
        try:
            first = getpass.getpass("设置初始密码：", stream=sys.stderr)
            second = getpass.getpass("再次输入密码：", stream=sys.stderr)
        except TypeError:
            first = getpass.getpass("设置初始密码：")
            second = getpass.getpass("再次输入密码：")
        if first != second:
            return _emit_err("PASSWORD_MISMATCH", "两次输入的密码不一致", as_json=as_json, exit_code=1)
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
                    "command": "mino admin auth init",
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
        return _emit_err("AUTH_ALREADY_INITIALIZED", str(exc), as_json=as_json, exit_code=1)
    except InvalidPasswordError as exc:
        return _emit_err("INVALID_PASSWORD", str(exc), as_json=as_json, exit_code=2)
    except (ValueError, OSError) as exc:
        return _emit_err("AUTH_INIT_FAILED", str(exc), as_json=as_json, exit_code=1)


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    lightweight_rest = _is_lightweight_auth_init_invocation(raw)
    if lightweight_rest is not None:
        return _run_lightweight_auth_init(lightweight_rest)
    from src.cli.main import main as cli_main

    return cli_main(raw)


if __name__ == "__main__":
    raise SystemExit(main())
