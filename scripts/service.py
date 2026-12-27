#!/usr/bin/env python3
"""Manage the local Mino HTTP API daemon (thin wrapper over src.maintenance.local_services)."""
from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src import config  # noqa: E402
from src.maintenance import local_services  # noqa: E402


_DEFAULT_DATA_DIR = config.peek_data_dir()
PID_FILE: Path | None = None
LOG_FILE: Path | None = None


def _pid_running(pid: int) -> bool:
    return local_services._pid_running(pid)


def _process_command(pid: int) -> str:
    return local_services._process_command(pid)


def _read_pid_metadata(pid_file: Path | None = None) -> dict | None:
    target = pid_file or PID_FILE
    if target is None:
        ctx = local_services._resolve_api_context()
        target = ctx["pid_file"]
    return local_services._read_pid_metadata(target)


def _read_pid() -> int | None:
    metadata = _read_pid_metadata()
    if not metadata:
        return None
    try:
        return int(metadata["pid"])
    except (TypeError, ValueError):
        return None


def _metadata_matches_process(metadata: dict | None) -> bool:
    if not metadata:
        return False
    try:
        pid = int(metadata["pid"])
    except (KeyError, TypeError, ValueError):
        return False
    if not _pid_running(pid):
        return False
    command = _process_command(pid)
    expected_script = str(REPO_ROOT / "scripts" / "serve.py")
    if expected_script not in command:
        return False
    host = metadata.get("host")
    port = metadata.get("port")
    if host and f"--host {host}" not in command:
        return False
    if port and f"--port {port}" not in command:
        return False
    return True


def _service_url(args) -> str:
    if getattr(args, "url", None):
        return args.url.rstrip("/")
    host = getattr(args, "host", None) or config.get_service_host()
    port = getattr(args, "port", None) or config.get_service_port()
    return f"http://{local_services.format_authority(str(host), int(port))}"


def cmd_status(args) -> int:
    res = local_services.api_status(
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
        url=getattr(args, "url", None),
        pid_file_override=PID_FILE,
        log_file_override=LOG_FILE,
    )
    print(f"url: {res['url']}")
    print(f"pid_file: {res['pid_file']}")
    print(f"log_file: {res['log_file']}")
    print(f"pid: {res.get('recorded_pid') or '-'}")
    print(f"process: {'running' if res['running'] else 'not-running'}")
    print(f"health: {'ok' if res['healthy'] else 'unavailable'}")
    return 0 if res["healthy"] else 1


def cmd_start(args) -> int:
    if bool(getattr(args, "allow_remote", False)):
        raise SystemExit(
            "REMOTE_BIND_FORBIDDEN_IN_PERSONAL_MODE: scripts/service.py is for personal loopback-only background API; "
            "--allow-remote is rejected. Use managed deployment (scripts/install_linux.py / scripts/serve.py) for remote bindings."
        )
    try:
        res = local_services.api_start(
            host=getattr(args, "host", None),
            port=getattr(args, "port", None),
            url=getattr(args, "url", None),
            wait=float(getattr(args, "wait", 5.0)),
            allow_remote=False,
            pid_file_override=PID_FILE,
            log_file_override=LOG_FILE,
        )
    except (local_services.LocalServiceError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if res["status"] == "already_running":
        print(f"service already running: {res['url']} pid={res['pid']}")
    else:
        print(f"service started: {res['url']} pid={res['pid']}")
    return 0


def cmd_stop(args) -> int:
    if PID_FILE is not None:
        metadata = _read_pid_metadata(PID_FILE)
        pid = int(metadata["pid"]) if metadata and str(metadata.get("pid", "")).isdigit() else None
        if not pid:
            print("service pid file not found")
            return 0
        if not _pid_running(pid):
            PID_FILE.unlink(missing_ok=True)
            print(f"removed stale pid file: {pid}")
            return 0
        if not _metadata_matches_process(metadata):
            PID_FILE.unlink(missing_ok=True)
            print(f"removed mismatched pid file without stopping process: pid={pid}")
            return 1
        os.kill(pid, signal.SIGTERM)
        deadline = time.time() + 5
        while time.time() < deadline:
            if not _pid_running(pid):
                PID_FILE.unlink(missing_ok=True)
                print(f"service stopped: pid={pid}")
                return 0
            time.sleep(0.2)
        raise SystemExit(f"service did not stop after SIGTERM: pid={pid}")

    try:
        res = local_services.api_stop(
            host=getattr(args, "host", None),
            port=getattr(args, "port", None),
            url=getattr(args, "url", None),
            allow_legacy_fallback=True,
        )
    except local_services.LocalServiceError as exc:
        print(str(exc))
        return 1
    status = res["status"]
    if status == "not_running":
        print("service pid file not found")
    elif status == "removed_stale_pid":
        print(f"removed stale pid file: {res.get('pid')}")
    else:
        print(f"service stopped: pid={res.get('pid')}")
    return 0


def cmd_restart(args) -> int:
    if bool(getattr(args, "allow_remote", False)):
        raise SystemExit(
            "REMOTE_BIND_FORBIDDEN_IN_PERSONAL_MODE: scripts/service.py is for personal loopback-only background API; "
            "--allow-remote is rejected. Use managed deployment (scripts/install_linux.py / scripts/serve.py) for remote bindings."
        )
    rc = cmd_stop(args)
    if rc != 0:
        return rc
    return cmd_start(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mino-service", description="Manage local Mino HTTP API service")
    parser.add_argument("--url", default=None, help="service URL override")
    parser.add_argument("--host", default=None, help="bind/status host override")
    parser.add_argument("--port", type=int, default=None, help="bind/status port override")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="start local loopback-only API service daemon")
    p_start.add_argument("--wait", type=float, default=5.0, help="seconds to wait for health check")
    p_start.set_defaults(func=cmd_start)

    sub.add_parser("status", help="show API service status").set_defaults(func=cmd_status)
    sub.add_parser("stop", help="stop API service started by this script").set_defaults(func=cmd_stop)

    p_restart = sub.add_parser("restart", help="restart local loopback-only API service daemon")
    p_restart.add_argument("--wait", type=float, default=5.0, help="seconds to wait for health check")
    p_restart.set_defaults(func=cmd_restart)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
