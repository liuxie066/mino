"""Subprocess bootstrap that activates the test-only OpenD/external socket guard."""
from __future__ import annotations

import os
from pathlib import Path
import sys


if os.environ.get("MINO_TEST_OPEND_GUARD_ENABLED") == "1":
    _repo_root = str(Path(__file__).resolve().parents[2])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    try:
        from tests._opend_socket_guard import install_socket_guard

        install_socket_guard()
    except Exception:
        # Never swallow silently when guard activation was explicitly requested.
        raise
