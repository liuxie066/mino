"""Verification tests for the test-level OpenD & external socket guard (in-process + subprocess)."""
from __future__ import annotations

import errno
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import urllib.request

import pytest

from tests._opend_socket_guard import ENV_BLOCK_LOG_PATH, read_blocked_attempts


@pytest.mark.allow_opend_guard_probe
def test_opend_socket_guard_blocks_and_logs_connect_connect_ex_create_connection_even_when_caught():
    """Verify connect, connect_ex, and create_connection to OpenD 11111 are blocked AND logged
    independently even when caller catches/ignores all errors."""
    log_path = Path(os.environ[ENV_BLOCK_LOG_PATH])
    start_offset = log_path.stat().st_size if log_path.exists() else 0

    # 1. socket.connect (caught by caller!)
    s1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        try:
            s1.connect(("127.0.0.1", 11111))
            raise AssertionError("expected OpenD connect to be blocked")
        except ConnectionRefusedError:
            pass  # Swallowed by business code!
    finally:
        s1.close()

    # 2. socket.connect_ex (returns ECONNREFUSED without raising!)
    s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        rc = s2.connect_ex(("127.0.0.1", 11111))
        assert rc == errno.ECONNREFUSED
    finally:
        s2.close()

    # 3. socket.create_connection (caught by caller!)
    try:
        socket.create_connection(("localhost", 11111), timeout=1.0)
        raise AssertionError("expected OpenD create_connection to be blocked")
    except ConnectionRefusedError:
        pass

    # Independent log verification sees all 3 attempts despite caught/non-raising errors!
    entries, _ = read_blocked_attempts(log_path, offset=start_offset)
    methods = [e["method"] for e in entries]
    assert methods == ["socket.connect", "socket.connect_ex", "socket.create_connection"]
    assert all(e["kind"] == "opend_port" and e["port"] == 11111 and e["blocked"] is True for e in entries)


@pytest.mark.allow_opend_guard_probe
def test_opend_socket_guard_blocks_and_logs_subprocess_attempts():
    """Verify spawned Python child processes inherit the guard via sitecustomize.py."""
    log_path = Path(os.environ[ENV_BLOCK_LOG_PATH])
    start_offset = log_path.stat().st_size if log_path.exists() else 0

    child_code = """
import errno, socket
s1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    try:
        s1.connect(("127.0.0.1", 11111))
    except ConnectionRefusedError:
        pass
finally:
    s1.close()

s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    rc = s2.connect_ex(("127.0.0.1", 11111))
    assert rc == errno.ECONNREFUSED, f"expected ECONNREFUSED, got {rc}"
finally:
    s2.close()
"""
    proc = subprocess.run(
        [sys.executable, "-c", child_code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    entries, _ = read_blocked_attempts(log_path, offset=start_offset)
    assert len(entries) == 2
    assert {e["method"] for e in entries} == {"socket.connect", "socket.connect_ex"}
    assert all(e["pid"] != os.getpid() and e["port"] == 11111 for e in entries)


def test_opend_socket_guard_preserves_local_loopback_http_servers():
    """Verify local loopback CLI/API/Web HTTP servers on ephemeral ports continue working."""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3.0) as resp:
            assert resp.status == 200
            assert resp.read() == b"ok"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.allow_opend_guard_probe
def test_opend_socket_guard_blocks_custom_configured_opend_port(monkeypatch):
    """Verify configured non-11111 OpenD ports via MINO_FUTU_OPEND_PORT are also blocked and logged."""
    monkeypatch.setenv("MINO_FUTU_OPEND_PORT", "22222")
    log_path = Path(os.environ[ENV_BLOCK_LOG_PATH])
    start_offset = log_path.stat().st_size if log_path.exists() else 0

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        rc = s.connect_ex(("127.0.0.1", 22222))
        assert rc == errno.ECONNREFUSED
    finally:
        s.close()

    entries, _ = read_blocked_attempts(log_path, offset=start_offset)
    assert len(entries) == 1
    assert entries[0]["kind"] == "opend_port"
    assert entries[0]["port"] == 22222
