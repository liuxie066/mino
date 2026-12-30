"""测试配置和 fixtures"""
from datetime import date, datetime
import json
import os
from pathlib import Path
from unittest.mock import Mock
import pytest

from tests._opend_socket_guard import (
    ENV_BLOCK_LOG_PATH,
    ENV_CURRENT_NODEID,
    ENV_GUARD_ENABLED,
    install_socket_guard,
    read_blocked_attempts,
)


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SITECUSTOMIZE_DIR = Path(__file__).resolve().parent / "_sitecustomize"
_GUARD_LOG_PATH: Path | None = None


def pytest_configure(config):
    """Activate test-level OpenD/external socket blocking in main process AND all Python subprocesses."""
    global _GUARD_LOG_PATH
    config.addinivalue_line(
        "markers",
        "allow_opend_guard_probe: test intentionally triggers and inspects the OpenD socket guard",
    )
    iso_dir = Path(os.environ.get("MINO_ISO") or (_REPO_ROOT / ".data" / "test-isolation"))
    iso_dir.mkdir(parents=True, exist_ok=True)
    log_path = Path(
        os.environ.get(ENV_BLOCK_LOG_PATH)
        or (iso_dir / f"opend-guard-{os.getpid()}.jsonl")
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _GUARD_LOG_PATH = log_path

    os.environ[ENV_GUARD_ENABLED] = "1"
    os.environ[ENV_BLOCK_LOG_PATH] = str(log_path)

    existing_pp = os.environ.get("PYTHONPATH", "")
    pp_parts = [p for p in existing_pp.split(os.pathsep) if p]
    for entry in (str(_SITECUSTOMIZE_DIR), str(_REPO_ROOT)):
        if entry not in pp_parts:
            pp_parts.insert(0, entry)
    os.environ["PYTHONPATH"] = os.pathsep.join(pp_parts)

    install_socket_guard()


def pytest_sessionfinish(session, exitstatus):
    """Write independent OpenD/external socket guard audit summary into WT2 .data/test-isolation/.

    All blocked counts are computed strictly from the raw JSONL log produced by this run.
    Unmeasured OS-level real connection successes are explicitly reported as ``None`` (unknown).
    """
    if _GUARD_LOG_PATH is None:
        return
    raw_lines = 0
    if _GUARD_LOG_PATH.exists():
        raw_lines = sum(
            1 for line in _GUARD_LOG_PATH.read_text(encoding="utf-8").splitlines() if line.strip()
        )
    entries, _ = read_blocked_attempts(_GUARD_LOG_PATH, offset=0)
    probe_entries = [
        e for e in entries
        if "test_opend_socket_guard.py" in str(e.get("nodeid") or "")
    ]
    non_probe_entries = [
        e for e in entries
        if "test_opend_socket_guard.py" not in str(e.get("nodeid") or "")
    ]
    summary = {
        "pid": os.getpid(),
        "log_path": str(_GUARD_LOG_PATH),
        "raw_log_line_count": raw_lines,
        "total_blocked_attempts": len(entries),
        "probe_blocked_attempts": len(probe_entries),
        "non_probe_blocked_attempts": len(non_probe_entries),
        "non_probe_opend_attempts": sum(1 for e in non_probe_entries if e.get("kind") == "opend_port"),
        "non_probe_external_attempts": sum(1 for e in non_probe_entries if e.get("kind") == "external_network"),
        "real_opend_connections_succeeded": None,
        "real_opend_connections_succeeded_status": "unknown_unmeasured_at_os_layer",
        "exitstatus": int(exitstatus),
    }
    summary_path = _GUARD_LOG_PATH.with_suffix(".summary.json")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.fixture(autouse=True)
def _verify_zero_unexpected_opend_or_external_attempts(request):
    """Independently verify ZERO blocked OpenD/external socket attempts per test even if exceptions were caught."""
    prev_nodeid = os.environ.get(ENV_CURRENT_NODEID, "")
    os.environ[ENV_CURRENT_NODEID] = request.node.nodeid
    log_path = _GUARD_LOG_PATH
    start_offset = log_path.stat().st_size if (log_path is not None and log_path.exists()) else 0
    try:
        yield
    finally:
        os.environ[ENV_CURRENT_NODEID] = prev_nodeid
    if log_path is None or request.node.get_closest_marker("allow_opend_guard_probe") is not None:
        return
    new_entries, _ = read_blocked_attempts(log_path, offset=start_offset)
    if new_entries:
        pytest.fail(
            f"Detected {len(new_entries)} unauthorized OpenD/external socket connection attempt(s) "
            f"during {request.node.nodeid} (even if caught by business code): {new_entries}"
        )


@pytest.fixture
def mock_storage():
    """模拟存储层"""
    return Mock()


@pytest.fixture
def mock_price_fetcher():
    """模拟价格获取器"""
    return Mock()


@pytest.fixture
def mock_feishu_client():
    """模拟飞书客户端"""
    return Mock()


@pytest.fixture
def sample_date():
    """示例日期"""
    return date(2025, 3, 14)


@pytest.fixture
def sample_datetime():
    """示例日期时间"""
    return datetime(2025, 3, 14, 10, 30, 0)


@pytest.fixture(autouse=True)
def _isolate_default_mino_home(monkeypatch, tmp_path):
    """Ensure neither in-process tests nor subprocesses ever read/write real ~/.mino."""
    from src import config

    isolated_home_root = tmp_path / "isolated_home"
    isolated_home_root.mkdir(parents=True, exist_ok=True)
    isolated_mino = isolated_home_root / ".mino"
    monkeypatch.setenv("HOME", str(isolated_home_root))
    monkeypatch.setenv("MINO_DISABLE_HOST_SCHEDULER", "1")
    for key in (
        "MINO_CONFIG_FILE",
        "MINO_DATA_DIR",
        "PORTFOLIO_CONFIG_FILE",
        "PM_DATA_DIR",
        "MINO_SQLITE_DB_PATH",
        "PM_SQLITE_DB_PATH",
        "MINO_WEB_STATE_DIR",
        "PM_WEB_STATE_DIR",
        "MINO_OPERATION_STATE_DB_PATH",
        "PM_OPERATION_STATE_DB_PATH",
        "MINO_CASH_FLOW_EFFECTS_DB_PATH",
        "PM_CASH_FLOW_EFFECTS_DB_PATH",
        "MINO_STORAGE_BACKEND",
        "PM_STORAGE_BACKEND",
        "MINO_LEGACY_DATA_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "_CONFIG_FILE", isolated_mino / "config.yaml")
    monkeypatch.setattr(config, "default_data_dir", lambda: isolated_mino / "data")
    config.reload_config()
    yield
    config.reload_config()


@pytest.fixture
def nav_scope_config(monkeypatch):
    """Declare a custom deployment's NAV scope without changing production defaults."""
    from src import config

    original = config.get

    def configure(accounts):
        monkeypatch.setattr(config, 'get', lambda key, default=None:
                            list(accounts) if key == 'nav.accounts' else original(key, default))
    return configure
