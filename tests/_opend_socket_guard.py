"""Test-only socket guard blocking real Futu OpenD & unauthorized external connections.

Active in both the main pytest process (via ``tests/conftest.py``) and every
Python child process spawned by tests (via ``tests/_sitecustomize/sitecustomize.py``
on ``PYTHONPATH``).

Design properties:
- Hooks ``socket.socket.connect``, ``socket.socket.connect_ex``, and
  ``socket.create_connection`` before any TCP SYN can leave the process.
- Blocks all OpenD port targets (default ``11111`` on any host, including
  loopback) and all non-loopback remote network addresses.
- Preserves local ephemeral/non-OpenD loopback connections (``127.0.0.1``,
  ``localhost``, ``::1``, Unix domain sockets) so real local CLI/API/Web and
  Chrome loopback E2E tests work unmodified.
- Appends every blocked attempt to an independent JSONL log file
  (``MINO_TEST_OPEND_BLOCK_LOG`` inside WT2 ``.data/test-isolation/``) so even
  if business code catches ``OSError`` or ignores ``connect_ex`` return codes,
  post-test and post-session verification independently detects every attempt.
"""
from __future__ import annotations

import errno
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import socket
import threading
from typing import Any, Optional


ENV_GUARD_ENABLED = "MINO_TEST_OPEND_GUARD_ENABLED"
ENV_BLOCK_LOG_PATH = "MINO_TEST_OPEND_BLOCK_LOG"
ENV_BLOCKED_OPEND_PORTS = "MINO_TEST_BLOCKED_OPEND_PORTS"
ENV_CURRENT_NODEID = "MINO_TEST_CURRENT_NODEID"

_LOCK = threading.Lock()
_INSTALLED = False
_ORIG_CONNECT = socket.socket.connect
_ORIG_CONNECT_EX = socket.socket.connect_ex
_ORIG_CREATE_CONNECTION = socket.create_connection


def _ports_from_active_config() -> set[int]:
    """Read any configured futu OpenD ports from active MINO_CONFIG_FILE without importing app modules."""
    ports: set[int] = set()
    cfg_raw = os.environ.get("MINO_CONFIG_FILE", "").strip()
    if not cfg_raw:
        return ports
    cfg_path = Path(cfg_raw)
    if not cfg_path.is_file():
        return ports
    try:
        import yaml

        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return ports
    if not isinstance(data, dict):
        return ports
    futu_cfg = data.get("futu")
    if not isinstance(futu_cfg, dict):
        return ports
    opend_cfg = futu_cfg.get("opend")
    if isinstance(opend_cfg, dict):
        p = opend_cfg.get("port")
        if isinstance(p, int) and not isinstance(p, bool) and p > 0:
            ports.add(p)
        elif isinstance(p, str) and p.strip().isdigit():
            ports.add(int(p.strip()))
    profiles = futu_cfg.get("profiles")
    if isinstance(profiles, dict):
        for prof in profiles.values():
            if not isinstance(prof, dict):
                continue
            for key in ("port", "opend_port"):
                p = prof.get(key)
                if isinstance(p, int) and not isinstance(p, bool) and p > 0:
                    ports.add(p)
                elif isinstance(p, str) and p.strip().isdigit():
                    ports.add(int(p.strip()))
    return ports


def _blocked_opend_ports() -> set[int]:
    # Always include default 11111 PLUS env overrides PLUS configured Futu ports (never drop 11111!).
    ports: set[int] = {11111}
    for env_key in (ENV_BLOCKED_OPEND_PORTS, "MINO_FUTU_OPEND_PORT", "FUTU_OPEND_PORT"):
        raw = os.environ.get(env_key, "")
        for part in raw.split(","):
            text = part.strip()
            if text.isdigit():
                ports.add(int(text))
    ports.update(_ports_from_active_config())
    return ports


def _is_loopback_host(host: Any) -> bool:
    if host is None:
        return False
    text = str(host).strip().lower()
    if not text:
        return False
    if text in {"localhost", "127.0.0.1", "::1", "0.0.0.0", "::"}:
        return True
    try:
        ip = ipaddress.ip_address(text)
        return ip.is_loopback
    except ValueError:
        return False


def _classify_socket_target(family: int, address: Any) -> tuple[bool, str, str, Optional[int]]:
    """Return ``(should_block, kind, host_text, port_or_none)``."""
    # Allow Unix domain sockets and non-IP families (e.g. AF_UNIX, AF_NETLINK)
    if family not in (socket.AF_INET, socket.AF_INET6):
        return False, "non_ip", str(address), None
    if not isinstance(address, tuple) or len(address) < 2:
        return False, "unknown_addr", str(address), None
    host = str(address[0] or "")
    try:
        port = int(address[1])
    except (TypeError, ValueError):
        return False, "unknown_port", host, None

    if port in _blocked_opend_ports():
        return True, "opend_port", host, port
    if not _is_loopback_host(host):
        return True, "external_network", host, port
    return False, "loopback_allowed", host, port


def _record_blocked_attempt(*, method: str, kind: str, host: str, port: Optional[int]) -> None:
    log_path = os.environ.get(ENV_BLOCK_LOG_PATH, "").strip()
    if not log_path:
        return
    entry = {
        "ts_utc": datetime.now(timezone.utc).isoformat(),
        "pid": os.getpid(),
        "nodeid": os.environ.get(ENV_CURRENT_NODEID, ""),
        "method": method,
        "kind": kind,
        "host": host,
        "port": port,
        "blocked": True,
    }
    line = (json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    with _LOCK:
        target = Path(log_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)


def _guarded_connect(self: socket.socket, address: Any) -> Any:
    should_block, kind, host, port = _classify_socket_target(self.family, address)
    if should_block:
        _record_blocked_attempt(method="socket.connect", kind=kind, host=host, port=port)
        raise ConnectionRefusedError(
            errno.ECONNREFUSED,
            f"Test isolation guard blocked {kind} connection via socket.connect to {host}:{port}",
        )
    return _ORIG_CONNECT(self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
    should_block, kind, host, port = _classify_socket_target(self.family, address)
    if should_block:
        _record_blocked_attempt(method="socket.connect_ex", kind=kind, host=host, port=port)
        return errno.ECONNREFUSED
    return _ORIG_CONNECT_EX(self, address)


def _guarded_create_connection(
    address: tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: Any = None,
    **kwargs: Any,
) -> socket.socket:
    host = str(address[0] or "")
    try:
        port = int(address[1])
    except (TypeError, ValueError):
        port = -1
    if port in _blocked_opend_ports():
        _record_blocked_attempt(method="socket.create_connection", kind="opend_port", host=host, port=port)
        raise ConnectionRefusedError(
            errno.ECONNREFUSED,
            f"Test isolation guard blocked opend_port connection via socket.create_connection to {host}:{port}",
        )
    if not _is_loopback_host(host):
        _record_blocked_attempt(method="socket.create_connection", kind="external_network", host=host, port=port)
        raise ConnectionRefusedError(
            errno.ECONNREFUSED,
            f"Test isolation guard blocked external_network connection via socket.create_connection to {host}:{port}",
        )
    return _ORIG_CREATE_CONNECTION(address, timeout=timeout, source_address=source_address, **kwargs)


def install_socket_guard() -> bool:
    """Install the socket guard idempotently in the current Python process."""
    global _INSTALLED
    if _INSTALLED:
        return False
    socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
    socket.create_connection = _guarded_create_connection  # type: ignore[assignment]
    _INSTALLED = True
    return True


def read_blocked_attempts(log_path: Path, *, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Read blocked attempt entries appended after ``offset`` bytes."""
    if not log_path.exists():
        return [], 0
    raw = log_path.read_bytes()
    new_offset = len(raw)
    chunk = raw[offset:].decode("utf-8", errors="replace")
    entries: list[dict[str, Any]] = []
    for line in chunk.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except ValueError:
            entries.append({"raw": line, "blocked": True})
    return entries, new_offset
