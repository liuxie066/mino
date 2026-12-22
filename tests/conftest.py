"""测试配置和 fixtures"""
import pytest
from datetime import date, datetime
from unittest.mock import Mock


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
