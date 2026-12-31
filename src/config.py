"""
统一配置管理

优先级：环境变量 > config.yaml > 默认值
"""
import logging
import ipaddress
import json
import os
import hashlib
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

import yaml

from src.configuration.feishu_credentials import (
    AGENT_APP_SECRET_CREDENTIAL,
    LISTENER_APP_SECRET_CREDENTIAL,
    LYNX_API_READ_SECONDARY_TOKEN_CREDENTIAL,
    LYNX_API_READ_TOKEN_CREDENTIAL,
    LYNX_API_SECONDARY_TOKEN_CREDENTIAL,
    LYNX_API_TOKEN_CREDENTIAL,
    QUALITY_READ_TOKEN_CREDENTIAL,
    FeishuCredentialConfigError,
    keychain_backend_enabled,
    read_keychain_credential,
    read_systemd_credential,
    secure_feishu_credentials_required,
)
from src.feishu.contracts import parse_table_ref

# 项目根目录与默认用户配置路径
_PROJECT_ROOT = Path(__file__).parent.parent
_DEFAULT_CONFIG_FILE_AT_IMPORT = Path.home() / ".mino" / "config.yaml"
_CONFIG_FILE = _DEFAULT_CONFIG_FILE_AT_IMPORT
CONFIG_FILE_ENV = "MINO_CONFIG_FILE"
LEGACY_CONFIG_FILE_ENV = "PORTFOLIO_CONFIG_FILE"


class ConfigEnvConflictError(ValueError):
    """Raised when both canonical MINO_* and legacy PM_*/PORTFOLIO_* env vars conflict."""

    code = "CONFLICTING_ENV_CONFIGURATION"

    def __init__(self, *, key: str, canonical_env: str, legacy_env: str) -> None:
        self.key = key
        self.canonical_env = canonical_env
        self.legacy_env = legacy_env
        super().__init__(
            f"{self.code}: {canonical_env} conflicts with legacy {legacy_env} for {key}"
        )

    def as_issue(self) -> dict[str, str]:
        return {
            "key": self.key,
            "error": self.code,
            "canonical_env": self.canonical_env,
            "legacy_env": self.legacy_env,
        }


# 模块级缓存，避免重复读文件
_cached_config: Optional[dict] = None

_TRUE_VALUES = {"1", "true", "yes", "y", "on"}
_FALSE_VALUES = {"0", "false", "no", "n", "off"}

ENV_MAP = {
    "operation_state.db_path": "MINO_OPERATION_STATE_DB_PATH",
    "account": "MINO_ACCOUNT",
    "data.dir": "MINO_DATA_DIR",
    "logs.dir": "MINO_LOGS_DIR",
    "storage.backend": "MINO_STORAGE_BACKEND",
    "storage.sqlite.path": "MINO_SQLITE_DB_PATH",
    "notifications.feishu.enabled": "MINO_FEISHU_NOTIFICATIONS_ENABLED",
    "cash_flow.effects.cutover_date": "MINO_CASH_FLOW_EFFECTS_CUTOVER_DATE",
    "cash_flow.effects.db_path": "MINO_CASH_FLOW_EFFECTS_DB_PATH",
    "service.host": "MINO_SERVICE_HOST",
    "service.port": "MINO_SERVICE_PORT",
    "service.url": "MINO_SERVICE_URL",
    "service.lynx_api.enabled": "MINO_LYNX_API_ENABLED",
    "service.lynx_api.bind_host": "MINO_LYNX_API_BIND_HOST",
    "service.lynx_api.bind_port": "MINO_LYNX_API_BIND_PORT",
    "service.lynx_api.allowed_cidrs": "MINO_LYNX_API_ALLOWED_CIDRS",
    "service.lynx_api.token": "MINO_LYNX_API_TOKEN",
    "service.lynx_api.secondary_token": "MINO_LYNX_API_SECONDARY_TOKEN",
    "service.lynx_api.read_token": "MINO_LYNX_API_READ_TOKEN",
    "service.lynx_api.read_secondary_token": "MINO_LYNX_API_READ_SECONDARY_TOKEN",
    "service.backup_quiesce.enabled": "MINO_BACKUP_ONLINE_QUIESCE_ENABLED",
    "quality.read_token": "MINO_QUALITY_READ_TOKEN",
    "quality.instance_id": "MINO_QUALITY_INSTANCE_ID",
    "quality.accounts": "MINO_QUALITY_ACCOUNTS",
    "quality.onboarded": "MINO_QUALITY_ONBOARDED",
    "nav.disable_runtime_validation": "MINO_NAV_DISABLE_RUNTIME_VALIDATION",
    "report.account_label": "MINO_REPORT_ACCOUNT_LABEL",
    "report.reports_dir": "MINO_REPORTS_DIR",
    "report.publish_root": "MINO_PUBLISH_ROOT",
    "report.sync_futu_cash_mmf": "MINO_SYNC_FUTU_CASH_MMF",
    "report.sync_futu_dry_run": "MINO_SYNC_FUTU_DRY_RUN",
    "report.disable_nav_runtime_validation": "MINO_DISABLE_NAV_RUNTIME_VALIDATION",
    "futu.opend.host": "FUTU_OPEND_HOST",
    "futu.opend.port": "FUTU_OPEND_PORT",
    "futu.trd_env": "FUTU_TRD_ENV",
    "futu.acc_id": "FUTU_ACC_ID",
    "futu.trd_market": "FUTU_TRD_MARKET",
    "futu.cash_currency": "FUTU_CASH_CURRENCY",
    "feishu.app_token": "FEISHU_APP_TOKEN",
    "feishu.agent.app_id": "FEISHU_AGENT_APP_ID",
    "feishu.agent.app_secret": "FEISHU_AGENT_APP_SECRET",
    "feishu.agent.open_id": "FEISHU_AGENT_OPEN_ID",
    "feishu.listener.app_id": "FEISHU_LISTENER_APP_ID",
    "feishu.listener.app_secret": "FEISHU_LISTENER_APP_SECRET",
    "feishu.bitable.app_id": "FEISHU_BITABLE_APP_ID",
    "feishu.bitable.app_secret": "FEISHU_BITABLE_APP_SECRET",
    "feishu.conversation.app_id": "FEISHU_CONVERSATION_APP_ID",
    "feishu.conversation.app_secret": "FEISHU_CONVERSATION_APP_SECRET",
    "feishu.conversation.open_id": "FEISHU_CONVERSATION_OPEN_ID",
    "feishu.app_id": "FEISHU_APP_ID",
    "feishu.app_secret": "FEISHU_APP_SECRET",
    "feishu.user_token": "FEISHU_USER_TOKEN",
    "feishu.connect_timeout": "FEISHU_CONNECT_TIMEOUT",
    "feishu.read_timeout": "FEISHU_READ_TIMEOUT",
    "feishu.receipt.app_id": "FEISHU_RECEIPT_APP_ID",
    "feishu.receipt.app_secret": "FEISHU_RECEIPT_APP_SECRET",
    "feishu.receipt.open_id": "FEISHU_RECEIPT_OPEN_ID",
    "feishu.tables.holdings": "FEISHU_TABLE_HOLDINGS",
    "feishu.tables.transactions": "FEISHU_TABLE_TRANSACTIONS",
    "feishu.tables.nav_history": "FEISHU_TABLE_NAV_HISTORY",
    "feishu.tables.cash_flow": "FEISHU_TABLE_CASH_FLOW",
    "feishu.tables.holdings_snapshot": "FEISHU_TABLE_HOLDINGS_SNAPSHOT",
    "feishu.tables.compensation_tasks": "FEISHU_TABLE_COMPENSATION_TASKS",
    "feishu.tables.schema_version": "FEISHU_TABLE_SCHEMA_VERSION",
    "finnhub_api_key": "FINNHUB_API_KEY",
}

LEGACY_ENV_ALIASES: Dict[str, tuple[str, ...]] = {
    "operation_state.db_path": ("PM_OPERATION_STATE_DB_PATH",),
    "account": ("PORTFOLIO_ACCOUNT",),
    "data.dir": ("PM_DATA_DIR",),
    "storage.backend": ("PM_STORAGE_BACKEND",),
    "storage.sqlite.path": ("PM_SQLITE_DB_PATH",),
    "notifications.feishu.enabled": ("PM_FEISHU_NOTIFICATIONS_ENABLED",),
    "cash_flow.effects.cutover_date": ("PM_CASH_FLOW_EFFECTS_CUTOVER_DATE",),
    "cash_flow.effects.db_path": ("PM_CASH_FLOW_EFFECTS_DB_PATH",),
    "service.host": ("PORTFOLIO_SERVICE_HOST",),
    "service.port": ("PORTFOLIO_SERVICE_PORT",),
    "service.url": ("PORTFOLIO_SERVICE_URL",),
    "service.lynx_api.enabled": ("PM_LYNX_API_ENABLED",),
    "service.lynx_api.bind_host": ("PM_LYNX_API_BIND_HOST",),
    "service.lynx_api.bind_port": ("PM_LYNX_API_BIND_PORT",),
    "service.lynx_api.allowed_cidrs": ("PM_LYNX_API_ALLOWED_CIDRS",),
    "service.lynx_api.token": ("PM_LYNX_API_TOKEN",),
    "service.lynx_api.secondary_token": ("PM_LYNX_API_SECONDARY_TOKEN",),
    "service.lynx_api.read_token": ("PM_LYNX_API_READ_TOKEN",),
    "service.lynx_api.read_secondary_token": ("PM_LYNX_API_READ_SECONDARY_TOKEN",),
    "service.backup_quiesce.enabled": ("PM_BACKUP_ONLINE_QUIESCE_ENABLED",),
    "quality.read_token": ("PM_QUALITY_READ_TOKEN",),
    "quality.instance_id": ("PM_QUALITY_INSTANCE_ID",),
    "quality.accounts": ("PM_QUALITY_ACCOUNTS",),
    "quality.onboarded": ("PM_QUALITY_ONBOARDED",),
    "nav.disable_runtime_validation": ("PORTFOLIO_NAV_DISABLE_RUNTIME_VALIDATION",),
    "report.account_label": ("PM_REPORT_ACCOUNT_LABEL",),
    "report.reports_dir": ("PM_REPORTS_DIR",),
    "report.publish_root": ("PM_PUBLISH_ROOT",),
    "report.sync_futu_cash_mmf": ("PM_SYNC_FUTU_CASH_MMF",),
    "report.sync_futu_dry_run": ("PM_SYNC_FUTU_DRY_RUN",),
    "report.disable_nav_runtime_validation": ("PM_DISABLE_NAV_RUNTIME_VALIDATION",),
}

_EXTRA_LEGACY_ENV_MAP: Dict[str, tuple[str, str]] = {
    "PORTFOLIO_CONFIG_FILE": ("config.file", "MINO_CONFIG_FILE"),
    "PM_REQUIRE_SECURE_FEISHU_CREDENTIALS": ("feishu.credentials.secure_mode", "MINO_REQUIRE_SECURE_FEISHU_CREDENTIALS"),
    "PM_CREDENTIAL_BACKEND": ("feishu.credentials.backend", "MINO_CREDENTIAL_BACKEND"),
    "PM_KEYCHAIN_FILE": ("feishu.credentials.keychain_file", "MINO_KEYCHAIN_FILE"),
    "PM_WEB_LISTEN_HOST": ("web.listen_host", "MINO_WEB_LISTEN_HOST"),
    "PM_WEB_PORT": ("web.port", "MINO_WEB_PORT"),
    "PM_WEB_ALLOWED_CIDRS": ("web.allowed_cidrs", "MINO_WEB_ALLOWED_CIDRS"),
    "PM_WEB_STATE_DIR": ("web.state_dir", "MINO_WEB_STATE_DIR"),
    "PM_WEB_API_BASE_URL": ("web.api_base_url", "MINO_WEB_API_BASE_URL"),
    "PM_OPERATION_STATE_DB_PATH": ("operation_state.db_path", "MINO_OPERATION_STATE_DB_PATH"),
}

ENV_FALLBACKS = {
    "feishu.receipt.app_id": ("OM_FEISHU_BOT_APP_ID",),
    "feishu.receipt.app_secret": ("OM_FEISHU_BOT_APP_SECRET",),
    "feishu.receipt.open_id": ("OM_FEISHU_BOT_USER_OPEN_ID",),
}

CANONICAL_CONFIG_ALIASES = {
    "feishu.agent.app_id": ("feishu.app_id",),
    "feishu.agent.app_secret": ("feishu.app_secret",),
    "feishu.agent.open_id": (),
    "feishu.listener.app_id": (),
    "feishu.listener.app_secret": (),
}

FEISHU_SECRET_CREDENTIALS = {
    "feishu.agent.app_secret": AGENT_APP_SECRET_CREDENTIAL,
    "feishu.listener.app_secret": LISTENER_APP_SECRET_CREDENTIAL,
}

LYNX_TOKEN_CREDENTIALS = {
    "service.lynx_api.token": LYNX_API_TOKEN_CREDENTIAL,
    "service.lynx_api.secondary_token": LYNX_API_SECONDARY_TOKEN_CREDENTIAL,
    "service.lynx_api.read_token": LYNX_API_READ_TOKEN_CREDENTIAL,
    "service.lynx_api.read_secondary_token": LYNX_API_READ_SECONDARY_TOKEN_CREDENTIAL,
}
_OPTIONAL_LYNX_TOKEN_KEYS = frozenset({
    "service.lynx_api.secondary_token",
    "service.lynx_api.read_token",
    "service.lynx_api.read_secondary_token",
})

AMBIGUOUS_LEGACY_ROLE_KEYS = {
    "feishu.agent.app_id": (
        "feishu.bitable.app_id",
        "feishu.conversation.app_id",
        "feishu.receipt.app_id",
    ),
    "feishu.agent.app_secret": (
        "feishu.bitable.app_secret",
        "feishu.conversation.app_secret",
        "feishu.receipt.app_secret",
    ),
    "feishu.agent.open_id": (
        "feishu.conversation.open_id",
        "feishu.receipt.open_id",
    ),
    "feishu.listener.app_id": (
        "feishu.bitable.app_id",
        "feishu.conversation.app_id",
        "feishu.receipt.app_id",
    ),
    "feishu.listener.app_secret": (
        "feishu.bitable.app_secret",
        "feishu.conversation.app_secret",
        "feishu.receipt.app_secret",
    ),
}

_CANONICAL_FOR_ALIAS = {
    alias: canonical
    for canonical, aliases in CANONICAL_CONFIG_ALIASES.items()
    for alias in aliases
}

OPERATOR_CONFIG_KEYS = (
    "account",
    "initial_value",
    "start_year",
    "data.dir",
    "operation_state.db_path",
    "storage.backend",
    "storage.sqlite.path",
    "notifications.feishu.enabled",
    "nav.accounts",
    "nav.holidays",
    "cash_flow.effects.cutover_date",
    "cash_flow.effects.db_path",
    "service.host",
    "service.port",
    "service.url",
    "service.timeout",
    "service.execution",
    "cli.execution",
    "service.backup_quiesce.enabled",
    "service.lynx_api.enabled",
    "service.lynx_api.bind_host",
    "service.lynx_api.bind_port",
    "service.lynx_api.allowed_cidrs",
    "service.lynx_api.token",
    "service.lynx_api.secondary_token",
    "service.lynx_api.read_token",
    "service.lynx_api.read_secondary_token",
    "quality.read_token",
    "quality.instance_id",
    "quality.accounts",
    "quality.onboarded",
    "report.reports_dir",
    "report.publish_root",
    "report.sync_futu_cash_mmf",
    "futu.listener.mode",
    "futu.opend.host",
    "futu.opend.port",
    "futu.profiles",
    "holdings.change_monitor.enabled",
    "holdings.change_monitor.accounts",
    "feishu.agent.app_id",
    "feishu.agent.app_secret",
    "feishu.agent.open_id",
    "feishu.listener.app_id",
    "feishu.listener.app_secret",
    "feishu.user_token",
    "feishu.app_token",
    "feishu.connect_timeout",
    "feishu.read_timeout",
    "feishu.tables.holdings",
    "feishu.tables.nav_history",
    "feishu.tables.cash_flow",
    "feishu.tables.holdings_snapshot",
    "feishu.tables.transactions",
    "finnhub_api_key",
)

REQUIRED_DAILY_JOB_KEYS = (
    "feishu.agent.app_id",
    "feishu.agent.app_secret",
    "feishu.tables.holdings",
    "feishu.tables.nav_history",
    "feishu.tables.cash_flow",
    "feishu.tables.holdings_snapshot",
)

REQUIRED_AGENT_MESSAGE_KEYS = (
    "feishu.agent.app_id",
    "feishu.agent.app_secret",
    "feishu.agent.open_id",
)

REQUIRED_LISTENER_KEYS = (
    "feishu.listener.app_id",
    "feishu.listener.app_secret",
)

_STRICT_FEISHU_CREDENTIAL_KEYS = frozenset(
    (*REQUIRED_AGENT_MESSAGE_KEYS, *REQUIRED_LISTENER_KEYS)
)

SECRET_KEYS = {
    "feishu.agent.app_id",
    "feishu.agent.app_secret",
    "feishu.agent.open_id",
    "feishu.listener.app_id",
    "feishu.listener.app_secret",
    "feishu.bitable.app_id",
    "feishu.bitable.app_secret",
    "feishu.conversation.app_id",
    "feishu.conversation.app_secret",
    "feishu.conversation.open_id",
    "feishu.app_id",
    "feishu.app_secret",
    "feishu.user_token",
    "feishu.receipt.app_id",
    "feishu.receipt.app_secret",
    "feishu.receipt.open_id",
    "finnhub_api_key",
    "quality.read_token",
    "service.lynx_api.token",
    "service.lynx_api.secondary_token",
    "service.lynx_api.read_token",
    "service.lynx_api.read_secondary_token",
}

NON_DISCLOSABLE_KEYS = {
    "futu.profiles",
    "feishu.agent.app_id",
    "feishu.agent.app_secret",
    "feishu.agent.open_id",
    "feishu.listener.app_id",
    "feishu.listener.app_secret",
    "feishu.bitable.app_id",
    "feishu.bitable.app_secret",
    "feishu.conversation.app_id",
    "feishu.conversation.app_secret",
    "feishu.conversation.open_id",
    "feishu.app_id",
    "feishu.app_secret",
    "feishu.user_token",
    "feishu.receipt.app_id",
    "feishu.receipt.app_secret",
    "feishu.receipt.open_id",
    "quality.read_token",
    "service.lynx_api.token",
    "service.lynx_api.secondary_token",
    "service.lynx_api.read_token",
    "service.lynx_api.read_secondary_token",
}

OPERATOR_DEFAULTS: Dict[str, Any] = {
    "account": "default",
    "initial_value": 0,
    "start_year": 2024,
    "data.dir": str(Path.home() / ".mino" / "data"),
    "storage.backend": "feishu",
    "storage.sqlite.path": "",
    "notifications.feishu.enabled": True,
    "nav.accounts": None,
    "nav.holidays": [],
    "service.host": "127.0.0.1",
    "service.port": 8765,
    "service.url": "",
    "service.timeout": 0.5,
    "service.execution": None,
    "cli.execution": None,
    "service.backup_quiesce.enabled": False,
    "service.lynx_api.enabled": False,
    "service.lynx_api.bind_port": 8766,
    "service.lynx_api.allowed_cidrs": ["127.0.0.1/32", "::1/128", "100.64.0.0/10"],
    "quality.instance_id": "mino-local",
    "quality.accounts": [],
    "quality.onboarded": False,
    "report.reports_dir": "reports",
    "report.publish_root": "../prototypes",
    "report.sync_futu_cash_mmf": False,
    "futu.listener.mode": "off",
    "futu.opend.host": "127.0.0.1",
    "futu.opend.port": 11111,
    "futu.profiles": {},
    "holdings.change_monitor.enabled": False,
    "holdings.change_monitor.accounts": [],
    "feishu.connect_timeout": 5.0,
    "feishu.read_timeout": 30.0,
}


def default_config_file() -> Path:
    """Return the dynamic canonical Mino config file path (~/.mino/config.yaml)."""
    return Path.home() / ".mino" / "config.yaml"


def default_data_dir() -> Path:
    """Return the dynamic canonical Mino data directory (~/.mino/data)."""
    return Path.home() / ".mino" / "data"


def default_web_state_dir() -> Path:
    """Return the dynamic canonical personal Mino web state directory (~/.mino/web)."""
    return Path.home() / ".mino" / "web"


def default_logs_dir() -> Path:
    """Return the dynamic canonical personal Mino logs directory (~/.mino/logs)."""
    return Path.home() / ".mino" / "logs"


DEFAULT_DATA_DIR_ENV = "MINO_DEFAULT_DATA_DIR"


def get_config_file() -> Path:
    """Return the active config file path.

    Deployments should set ``MINO_CONFIG_FILE`` to keep secrets out of the
    checkout. Legacy ``PORTFOLIO_CONFIG_FILE`` is recognized only when
    ``MINO_CONFIG_FILE`` is unset; conflicting values fail closed.
    Tests may still monkeypatch ``_CONFIG_FILE`` directly.
    """
    canonical = os.environ.get(CONFIG_FILE_ENV)
    legacy = os.environ.get(LEGACY_CONFIG_FILE_ENV)
    if canonical and legacy and canonical != legacy:
        raise ConfigEnvConflictError(
            key="config.file",
            canonical_env=CONFIG_FILE_ENV,
            legacy_env=LEGACY_CONFIG_FILE_ENV,
        )
    if canonical:
        return Path(canonical).expanduser()
    if legacy:
        return Path(legacy).expanduser()
    if _CONFIG_FILE != _DEFAULT_CONFIG_FILE_AT_IMPORT:
        return _CONFIG_FILE
    return default_config_file()


def detect_legacy_env_vars() -> list[Dict[str, str]]:
    """Return warnings for any active legacy PM_*/PORTFOLIO_* environment variables."""
    detected: list[Dict[str, str]] = []
    seen: set[str] = set()
    for key, legacy_envs in LEGACY_ENV_ALIASES.items():
        canonical_env = ENV_MAP.get(key, "")
        for legacy_env in legacy_envs:
            if legacy_env in seen:
                continue
            val = os.environ.get(legacy_env)
            if val not in (None, ""):
                seen.add(legacy_env)
                detected.append({
                    "key": key,
                    "warning": "legacy_env_var_detected",
                    "legacy_env": legacy_env,
                    "canonical_env": canonical_env,
                })
    for legacy_env, (key, canonical_env) in _EXTRA_LEGACY_ENV_MAP.items():
        if legacy_env in seen:
            continue
        val = os.environ.get(legacy_env)
        if val not in (None, ""):
            seen.add(legacy_env)
            detected.append({
                "key": key,
                "warning": "legacy_env_var_detected",
                "legacy_env": legacy_env,
                "canonical_env": canonical_env,
            })
    return detected


def _read_key_env(key: str) -> tuple[Optional[str], Optional[str]]:
    """Read canonical env var for key with conflict-checked fallback to legacy alias.

    Returns ``(value, source_label)`` or ``(None, None)``.
    Raises ``ConfigEnvConflictError`` when both canonical and legacy env vars are
    non-empty and disagree.
    """
    canonical_env = ENV_MAP.get(key)
    canonical_val = os.environ.get(canonical_env) if canonical_env else None
    canonical_non_empty = canonical_val if canonical_val not in (None, "") else None

    legacy_hits: list[tuple[str, str]] = []
    for legacy_env in LEGACY_ENV_ALIASES.get(key, ()):
        val = os.environ.get(legacy_env)
        if val not in (None, ""):
            legacy_hits.append((legacy_env, val))

    if canonical_non_empty is not None:
        for legacy_env, legacy_val in legacy_hits:
            if legacy_val != canonical_non_empty:
                raise ConfigEnvConflictError(
                    key=key,
                    canonical_env=canonical_env or "",
                    legacy_env=legacy_env,
                )
        return canonical_non_empty, f"env:{canonical_env}"

    if len(legacy_hits) > 1:
        first_env, first_val = legacy_hits[0]
        for other_env, other_val in legacy_hits[1:]:
            if other_val != first_val:
                raise ConfigEnvConflictError(
                    key=key,
                    canonical_env=canonical_env or first_env,
                    legacy_env=other_env,
                )
    if legacy_hits:
        legacy_env, legacy_val = legacy_hits[0]
        return legacy_val, f"legacy-env:{legacy_env}"
    return None, None


def _load_structured_config(config_file: Path) -> dict:
    suffix = config_file.suffix.lower()
    with open(config_file, "r", encoding="utf-8") as f:
        if suffix == ".json":
            loaded = json.load(f)
        else:
            loaded = yaml.safe_load(f)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError("top-level config must be a mapping")
    return loaded


def _load_config_file() -> dict:
    """从 config.yaml 加载配置"""
    global _cached_config
    if _cached_config is not None:
        return _cached_config

    config_file = get_config_file()
    if config_file.exists():
        try:
            _cached_config = _load_structured_config(config_file)
        except (json.JSONDecodeError, yaml.YAMLError, ValueError, IOError) as e:
            logging.getLogger(__name__).warning("[配置] 加载 %s 失败: %s", config_file, type(e).__name__)
            _cached_config = {}
    else:
        _cached_config = {}

    return _cached_config


def reload_config():
    """强制重新加载配置（测试用）"""
    global _cached_config
    _cached_config = None
    return _load_config_file()


def _get_from_file(key: str, default=None) -> tuple[Any, bool]:
    cfg = _load_config_file()
    parts = key.split(".")
    node: Any = cfg
    for part in parts:
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return default, False
    return (default, True) if node == "" else (node, True)


def _has_file_key(key: str) -> bool:
    node: Any = _load_config_file()
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def _direct_candidates(
    key: str,
    *,
    default=None,
    legacy: bool = False,
) -> list[tuple[Any, str]]:
    candidates: list[tuple[Any, str]] = []
    env_val, env_source = _read_key_env(key)
    if env_val is not None and env_source is not None:
        if legacy and env_source.startswith("env:"):
            env_source = f"legacy-{env_source}"
        candidates.append((env_val, env_source))
    for fallback_env_key in ENV_FALLBACKS.get(key, ()):
        value = os.environ.get(fallback_env_key)
        if value not in (None, ""):
            candidates.append((value, f"legacy-env:{fallback_env_key}"))

    file_value, found = _get_from_file(key, default)
    if found and file_value not in (None, ""):
        prefix = "legacy-file" if legacy else "file"
        candidates.append((file_value, f"{prefix}:{get_config_file()}"))
    return candidates


def _plaintext_shadow_sources(canonical_key: str) -> list[str]:
    sources: list[str] = []
    keys = (
        canonical_key,
        *CANONICAL_CONFIG_ALIASES.get(canonical_key, ()),
        *AMBIGUOUS_LEGACY_ROLE_KEYS.get(canonical_key, ()),
    )
    for key in keys:
        for env_key in (
            ENV_MAP.get(key),
            *LEGACY_ENV_ALIASES.get(key, ()),
            *ENV_FALLBACKS.get(key, ()),
        ):
            if env_key and env_key in os.environ:
                sources.append(f"environment:{env_key}")
        if _has_file_key(key):
            sources.append(f"config:{key}")
    return sorted(set(sources))


def _legacy_role_candidates(canonical_key: str) -> list[tuple[Any, str]]:
    candidates: list[tuple[Any, str]] = []
    for legacy_key in AMBIGUOUS_LEGACY_ROLE_KEYS.get(canonical_key, ()):
        for env_key in (
            ENV_MAP.get(legacy_key),
            *ENV_FALLBACKS.get(legacy_key, ()),
        ):
            if not env_key:
                continue
            value = os.environ.get(env_key)
            if value not in (None, ""):
                candidates.append((value, f"legacy-env:{env_key}"))
        file_value, found = _get_from_file(legacy_key)
        if found and file_value not in (None, ""):
            candidates.append(
                (file_value, f"legacy-config:{legacy_key}")
            )
    return candidates


def _configured_sources(key: str) -> list[str]:
    sources: list[str] = []
    for env_key in (
        ENV_MAP.get(key),
        *LEGACY_ENV_ALIASES.get(key, ()),
        *ENV_FALLBACKS.get(key, ()),
    ):
        if env_key and env_key in os.environ:
            sources.append(f"environment:{env_key}")
    if _has_file_key(key):
        sources.append(f"config:{key}")
    return sorted(set(sources))


def _resolve_canonical_non_secret(key: str, default=None) -> tuple[Any, str]:
    canonical_candidates = _direct_candidates(key, default=default)
    safe_legacy_candidates = [
        candidate
        for alias in CANONICAL_CONFIG_ALIASES.get(key, ())
        for candidate in _direct_candidates(alias, default=default, legacy=True)
    ]
    selectable_candidates = [*canonical_candidates, *safe_legacy_candidates]
    if selectable_candidates:
        selected_value, selected_source = selectable_candidates[0]
        if any(
            str(value) != str(selected_value)
            for value, _ in selectable_candidates[1:]
        ):
            raise FeishuCredentialConfigError(
                "conflicting_role_configuration",
                key,
            )
        return selected_value, selected_source
    if _legacy_role_candidates(key):
        raise FeishuCredentialConfigError(
            "ambiguous_legacy_role_configuration",
            key,
        )
    return default, "default"


def _resolve_canonical_secret(
    key: str,
    default=None,
    *,
    secure_override: Optional[bool] = None,
) -> tuple[Any, str]:
    credential_name = FEISHU_SECRET_CREDENTIALS[key]
    if keychain_backend_enabled():
        if _plaintext_shadow_sources(key):
            raise FeishuCredentialConfigError("insecure_secret_source", key)
        credential = read_keychain_credential(key=key, credential_name=credential_name)
        return credential, f"credential:keychain:{credential_name}"
    secure_required = (
        secure_feishu_credentials_required()
        if secure_override is None
        else bool(secure_override)
    )
    credential, found = read_systemd_credential(
        key=key,
        credential_name=credential_name,
    )
    if found:
        return credential, f"credential:{credential_name}"

    if secure_required:
        code = (
            "insecure_secret_source"
            if _plaintext_shadow_sources(key)
            else "missing_secure_credential"
        )
        raise FeishuCredentialConfigError(code, key)

    canonical_candidates = _direct_candidates(key, default=default)
    safe_legacy_candidates = [
        candidate
        for alias in CANONICAL_CONFIG_ALIASES.get(key, ())
        for candidate in _direct_candidates(alias, default=default, legacy=True)
    ]
    plaintext_candidates = [*canonical_candidates, *safe_legacy_candidates]
    if len(plaintext_candidates) > 1:
        raise FeishuCredentialConfigError(
            "ambiguous_plaintext_secret_sources",
            key,
        )
    if plaintext_candidates:
        return plaintext_candidates[0]
    if _legacy_role_candidates(key):
        raise FeishuCredentialConfigError(
            "ambiguous_legacy_role_configuration",
            key,
        )
    return default, "default"


def _resolve_with_source(
    key: str,
    default=None,
    *,
    secure_override: Optional[bool] = None,
) -> tuple[Any, str]:
    canonical_key = _CANONICAL_FOR_ALIAS.get(key, key)
    if canonical_key in FEISHU_SECRET_CREDENTIALS:
        return _resolve_canonical_secret(
            canonical_key,
            default,
            secure_override=secure_override,
        )
    if canonical_key == "quality.read_token" and keychain_backend_enabled():
        if _plaintext_shadow_sources(canonical_key):
            raise FeishuCredentialConfigError("insecure_secret_source", canonical_key)
        credential = read_keychain_credential(
            key=canonical_key,
            credential_name=QUALITY_READ_TOKEN_CREDENTIAL,
        )
        return credential, f"credential:keychain:{QUALITY_READ_TOKEN_CREDENTIAL}"
    if canonical_key in LYNX_TOKEN_CREDENTIALS:
        cred_name = LYNX_TOKEN_CREDENTIALS[canonical_key]
        if keychain_backend_enabled():
            if _plaintext_shadow_sources(canonical_key):
                raise FeishuCredentialConfigError("insecure_secret_source", canonical_key)
            try:
                credential = read_keychain_credential(
                    key=canonical_key,
                    credential_name=cred_name,
                )
                return credential, f"credential:keychain:{cred_name}"
            except FeishuCredentialConfigError as exc:
                if canonical_key in _OPTIONAL_LYNX_TOKEN_KEYS and exc.code == "keychain_unavailable":
                    return default, "default"
                raise
        credential, found = read_systemd_credential(
            key=canonical_key,
            credential_name=cred_name,
        )
        if found:
            return credential, f"credential:{cred_name}"
        candidates = _direct_candidates(canonical_key, default=default)
        if candidates:
            return candidates[0]
        return default, "default"
    if canonical_key in CANONICAL_CONFIG_ALIASES:
        return _resolve_canonical_non_secret(canonical_key, default)

    candidates = _direct_candidates(key, default=default)
    if candidates:
        return candidates[0]
    return default, "default"


def get_with_source(key: str, default=None) -> tuple[Any, str]:
    return _resolve_with_source(key, default)


def get(key: str, default=None):
    """获取配置值（支持点号分隔的嵌套 key）

    Args:
        key: 配置键名，支持 'feishu.app_token' 等嵌套路径
        default: 默认值

    Returns:
        配置值
    """
    value, _source = get_with_source(key, default)
    return value


def _parse_strict_positive_int(raw: Any) -> Optional[int]:
    """Parse a strictly positive integer (rejecting bool, float, non-positive, and non-digit strings)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        parsed = int(text)
        return parsed if parsed > 0 else None
    return None


def parse_explicit_nav_accounts(raw: Any) -> tuple[list[str], Optional[str]]:
    """Validate and normalize an explicit ``nav.accounts`` value.

    Returns ``(accounts, error_kind)`` where ``error_kind`` is:
    - ``None`` when ``raw`` is a valid non-empty string or list/tuple of non-blank strings;
    - ``"missing"`` when ``raw is None``;
    - ``"empty"`` when ``raw`` is an empty list/tuple or whitespace/comma-only string;
    - ``"invalid"`` when ``raw`` has an unsupported type or contains any non-string / blank element.
    """
    if raw is None:
        return [], "missing"
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
        if not items:
            return [], "empty"
        return list(dict.fromkeys(items)), None
    if isinstance(raw, (list, tuple)):
        if not raw:
            return [], "empty"
        items: list[str] = []
        for entry in raw:
            if not isinstance(entry, str) or not entry.strip():
                return [], "invalid"
            items.append(entry.strip())
        return list(dict.fromkeys(items)), None
    return [], "invalid"


_VALID_FUTU_TRD_ENVS: frozenset[str] = frozenset({"REAL", "SIMULATE"})
_SUPPORTED_FUTU_SYNC_TRD_MARKETS: frozenset[str] = frozenset({"HK", "US"})
_VALID_FUTU_TRD_MARKETS: frozenset[str] = frozenset(
    {
        "HK",
        "US",
        "CN",
        "HKCC",
        "SG",
        "JP",
        "AU",
        "MY",
        "CA",
        "FX",
        "FUTURES",
        "FUTURES_SIMULATE_HK",
        "FUTURES_SIMULATE_US",
        "FUTURES_SIMULATE_SG",
        "FUTURES_SIMULATE_JP",
    }
)


class FutuProfileConflictError(ValueError):
    """Raised when futu.profiles contains case-variant duplicate keys or duplicate broker acc_id."""

    def __init__(self, message: str, *, account: str, conflicting_account: str):
        self.account = account
        self.conflicting_account = conflicting_account
        super().__init__(message)


def get_futu_profile(account: str) -> Dict[str, Any]:
    """Return one explicit PM-account -> OpenD profile mapping.

    Cash effects and scheduled stock synchronization share this mapping.  No
    environment-based account switching or default-profile fallback is allowed.
    """
    profiles = get("futu.profiles", {})
    if not isinstance(profiles, dict):
        raise ValueError("futu.profiles must be a mapping keyed by PM account")
    target_key = str(account)
    target_norm = target_key.strip().lower()
    case_matches = [str(k) for k in profiles if str(k).strip().lower() == target_norm]
    if len(case_matches) > 1:
        other = next((k for k in sorted(case_matches) if k != target_key), sorted(case_matches)[0])
        raise FutuProfileConflictError(
            f"conflicting case-variant futu.profiles keys for account={account}: {', '.join(sorted(case_matches))}",
            account=target_key,
            conflicting_account=other,
        )
    raw = profiles.get(target_key)
    if not isinstance(raw, dict):
        raise ValueError(f"missing futu.profiles mapping for account={account}")
    required = ("host", "port", "acc_id", "trd_env", "trd_market")
    missing = [
        key
        for key in required
        if raw.get(key) is None or (isinstance(raw.get(key), str) and not raw.get(key).strip())
    ]
    if missing:
        raise ValueError(
            f"incomplete futu.profiles.{account}: missing {', '.join(missing)}"
        )
    port = _parse_strict_positive_int(raw["port"])
    if port is None:
        raise ValueError(f"futu.profiles.{account}.port must be a positive integer")
    acc_id = _parse_strict_positive_int(raw["acc_id"])
    if acc_id is None:
        raise ValueError(f"futu.profiles.{account}.acc_id must be a positive integer")
    trd_env = str(raw["trd_env"]).strip().upper()
    if trd_env not in _VALID_FUTU_TRD_ENVS:
        raise ValueError(
            f"futu.profiles.{account}.trd_env must be one of {sorted(_VALID_FUTU_TRD_ENVS)}, got {raw['trd_env']!r}"
        )
    trd_market = str(raw["trd_market"]).strip().upper()
    if trd_market not in _VALID_FUTU_TRD_MARKETS:
        raise ValueError(
            f"futu.profiles.{account}.trd_market is invalid: {raw['trd_market']!r}"
        )
    profile = {
        "host": str(raw["host"]).strip(),
        "port": port,
        "acc_id": acc_id,
        "trd_env": trd_env,
        "trd_market": trd_market,
    }
    if not profile["host"]:
        raise ValueError(f"futu.profiles.{account}.host must be explicit")
    return profile


def validate_unique_futu_profile(
    account: str,
    *,
    require_real_env: bool = True,
    require_supported_sync_market: bool = True,
) -> Dict[str, Any]:
    """Validate that account has one valid, unambiguous, non-conflicting explicit Futu profile."""
    if require_real_env:
        settings = get_futu_account_settings(account)
    else:
        profile = get_futu_profile(account)
        settings = {
            "account": str(account).strip().lower(),
            "acc_id": int(profile["acc_id"]),
            "host": profile["host"],
            "port": profile["port"],
            "trd_env": profile["trd_env"],
            "trd_market": profile["trd_market"],
        }

    raw_profiles = get("futu.profiles", {})
    if isinstance(raw_profiles, dict):
        target_key = str(account)
        target_norm = target_key.strip().lower()
        target_acc_id = settings["acc_id"]
        for other_key in sorted(str(k) for k in raw_profiles):
            if other_key == target_key:
                continue
            if other_key.strip().lower() == target_norm:
                raise FutuProfileConflictError(
                    f"Futu profile for account {account!r} conflicts with case-variant key {other_key!r}",
                    account=target_key,
                    conflicting_account=other_key,
                )
            raw_other = raw_profiles.get(other_key)
            if not isinstance(raw_other, dict):
                continue
            other_acc_id = _parse_strict_positive_int(raw_other.get("acc_id"))
            if other_acc_id is not None and other_acc_id == target_acc_id:
                raise FutuProfileConflictError(
                    f"Futu profile for account {account!r} conflicts with {other_key!r} (duplicate broker acc_id)",
                    account=target_key,
                    conflicting_account=other_key,
                )
    if require_supported_sync_market:
        trd_market = str(settings.get("trd_market") or "").strip().upper()
        if trd_market not in _SUPPORTED_FUTU_SYNC_TRD_MARKETS:
            raise ValueError(
                f"unsupported Futu sync trade market for account={account}: {settings.get('trd_market')!r} "
                f"(supported sync markets: {', '.join(sorted(_SUPPORTED_FUTU_SYNC_TRD_MARKETS))})"
            )
    return settings


def _futu_profile_fingerprint(profile: Dict[str, Any]) -> str:
    canonical = json.dumps(
        {
            "host": profile["host"],
            "port": profile["port"],
            "acc_id": profile["acc_id"],
            "trd_env": profile["trd_env"],
            "trd_market": profile["trd_market"],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _redact_value(key: str, value: Any) -> Any:
    if value in (None, ""):
        return None if key in SECRET_KEYS else value
    if key == "futu.profiles":
        return sorted(str(account) for account in value) if isinstance(value, dict) else "***"
    if key in SECRET_KEYS:
        return "***"
    return value


def _source_warnings(key: str, source: str) -> list[Dict[str, Any]]:
    canonical_key = _CANONICAL_FOR_ALIAS.get(key, key)
    warnings: list[Dict[str, Any]] = []
    if (
        canonical_key in CANONICAL_CONFIG_ALIASES
        and canonical_key not in FEISHU_SECRET_CREDENTIALS
    ):
        canonical_candidates = _direct_candidates(canonical_key)
        legacy_candidates = [
            candidate
            for alias in CANONICAL_CONFIG_ALIASES[canonical_key]
            for candidate in _direct_candidates(alias, legacy=True)
        ]
        if canonical_candidates and legacy_candidates:
            warnings.append(
                {
                    "key": canonical_key,
                    "warning": "redundant_legacy_configuration",
                    "sources": sorted(
                        {candidate_source for _, candidate_source in legacy_candidates}
                    ),
                }
            )
        role_shadows = _legacy_role_candidates(canonical_key)
        if source != "default" and role_shadows:
            warnings.append(
                {
                    "key": canonical_key,
                    "warning": "legacy_role_shadow_detected",
                    "sources": sorted(
                        {candidate_source for _, candidate_source in role_shadows}
                    ),
                }
            )
    if canonical_key not in FEISHU_SECRET_CREDENTIALS:
        if canonical_key == "feishu.user_token":
            user_token_sources = _configured_sources(canonical_key)
            if user_token_sources:
                warnings.append(
                    {
                        "key": canonical_key,
                        "warning": "insecure_identity_override",
                        "sources": user_token_sources,
                    }
                )
        return warnings
    if source.startswith("credential:"):
        shadows = _plaintext_shadow_sources(canonical_key)
        if shadows:
            warnings.append(
                {
                    "key": canonical_key,
                    "warning": "plaintext_shadow_detected",
                    "sources": shadows,
                }
            )
        return warnings
    if source != "default":
        warnings.append(
            {
                "key": canonical_key,
                "warning": "plaintext_secret_source",
                "source": source,
            }
        )
        role_shadows = _legacy_role_candidates(canonical_key)
        if role_shadows:
            warnings.append(
                {
                    "key": canonical_key,
                    "warning": "legacy_role_shadow_detected",
                    "sources": sorted(
                        {candidate_source for _, candidate_source in role_shadows}
                    ),
                }
            )
    return warnings


_KNOWN_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        *OPERATOR_CONFIG_KEYS,
        *ENV_MAP.keys(),
        *OPERATOR_DEFAULTS.keys(),
        *SECRET_KEYS,
        *NON_DISCLOSABLE_KEYS,
    }
)


def _overridden_sources_for_key(key: str, winning_source: str) -> list[str]:
    """Collect configured sources for key other than the winning source."""
    canonical_key = _CANONICAL_FOR_ALIAS.get(key, key)
    sources: list[str] = []
    candidate_keys = (
        canonical_key,
        *CANONICAL_CONFIG_ALIASES.get(canonical_key, ()),
    )
    for idx, cand_key in enumerate(candidate_keys):
        legacy = idx > 0
        env_key = ENV_MAP.get(cand_key)
        if env_key and os.environ.get(env_key) not in (None, ""):
            sources.append(f"{'legacy-' if legacy else ''}env:{env_key}")
        for leg_env in LEGACY_ENV_ALIASES.get(cand_key, ()):
            if os.environ.get(leg_env) not in (None, ""):
                sources.append(f"legacy-env:{leg_env}")
        for fb_env in ENV_FALLBACKS.get(cand_key, ()):
            if os.environ.get(fb_env) not in (None, ""):
                sources.append(f"legacy-env:{fb_env}")
        file_val, found = _raw_file_value(cand_key)
        if found and file_val not in (None, ""):
            prefix = "legacy-file" if legacy else "file"
            sources.append(f"{prefix}:{get_config_file()}")
    if canonical_key in FEISHU_SECRET_CREDENTIALS and winning_source.startswith("credential:"):
        for shadow in _plaintext_shadow_sources(canonical_key):
            sources.append(shadow)
    return [src for src in dict.fromkeys(sources) if src != winning_source]


def _key_explicitly_set(key: str) -> bool:
    """Return True if key is explicitly specified in env, credentials, or config file (preserving False and 0)."""
    canonical_key = _CANONICAL_FOR_ALIAS.get(key, key)
    for cand_key in (canonical_key, *CANONICAL_CONFIG_ALIASES.get(canonical_key, ())):
        env_key = ENV_MAP.get(cand_key)
        if env_key and env_key in os.environ and os.environ[env_key] != "":
            return True
        for leg_env in LEGACY_ENV_ALIASES.get(cand_key, ()):
            if leg_env in os.environ and os.environ[leg_env] != "":
                return True
        for fb_env in ENV_FALLBACKS.get(cand_key, ()):
            if fb_env in os.environ and os.environ[fb_env] != "":
                return True
        file_val, found = _raw_file_value(cand_key)
        if found and file_val not in (None, ""):
            return True
    return False


def inspect_config(
    *,
    keys: Optional[Iterable[str]] = None,
    include_all: bool = False,
    redact: bool = True,
) -> Dict[str, Any]:
    """Return operator-facing effective configuration with source metadata.

    - Default (keys=None, include_all=False): lists explicitly configured keys only
      (preserving False and 0) plus any errored/conflicting keys.
    - include_all=True: lists all supported OPERATOR_CONFIG_KEYS.
    - keys=[...]: exact match; unknown keys fail with UNKNOWN_CONFIG_KEY.
    - Corrupt config files fail overall; missing config files resolve defaults.
    - Sensitive keys never disclose plaintext or value fragments even if redact=False.
    """
    try:
        config_file = get_config_file()
    except ConfigEnvConflictError as exc:
        return {
            "success": False,
            "code": exc.code,
            "error": str(exc),
            "config_file": None,
            "config_format": None,
            "config_file_exists": False,
            "config_file_env": CONFIG_FILE_ENV,
            "values": {},
            "issues": [exc.as_issue()],
            "warnings": [],
        }

    config_file_exists = config_file.exists()
    if config_file_exists:
        try:
            _load_structured_config(config_file)
        except (OSError, ValueError, json.JSONDecodeError, yaml.YAMLError):
            return {
                "success": False,
                "code": "INVALID_CONFIG_FILE",
                "error": "config file is unreadable or invalid",
                "config_file": str(config_file),
                "config_format": config_file.suffix.lower().lstrip(".") or "yaml",
                "config_file_exists": True,
                "config_file_env": CONFIG_FILE_ENV,
                "values": {},
                "issues": [{"key": "config.file", "error": "config file is unreadable or invalid"}],
                "warnings": [],
            }

    requested_keys: Optional[list[str]] = None
    if keys is not None:
        requested_keys = [str(k).strip() for k in keys if str(k).strip()]
        if not requested_keys:
            return {
                "success": False,
                "code": "INVALID_ARGUMENTS",
                "error": "--key must specify at least one config key",
                "config_file": str(config_file),
                "config_format": config_file.suffix.lower().lstrip(".") or "yaml",
                "config_file_exists": config_file_exists,
                "config_file_env": CONFIG_FILE_ENV,
                "values": {},
                "issues": [{"key": "--key", "error": "empty key list"}],
                "warnings": [],
            }
        unknown_keys = [k for k in requested_keys if k not in _KNOWN_CONFIG_KEYS]
        if unknown_keys:
            return {
                "success": False,
                "code": "UNKNOWN_CONFIG_KEY",
                "error": f"unknown config key(s): {', '.join(unknown_keys)}",
                "unknown_keys": unknown_keys,
                "config_file": str(config_file),
                "config_format": config_file.suffix.lower().lstrip(".") or "yaml",
                "config_file_exists": config_file_exists,
                "config_file_env": CONFIG_FILE_ENV,
                "values": {},
                "issues": [{"key": k, "error": "unknown config key"} for k in unknown_keys],
                "warnings": [],
            }
        scope = "keys"
        selected_keys = tuple(dict.fromkeys(requested_keys))
    elif include_all:
        scope = "all"
        selected_keys = OPERATOR_CONFIG_KEYS
    else:
        scope = "explicit"
        selected_keys = OPERATOR_CONFIG_KEYS

    values: Dict[str, Dict[str, Any]] = {}
    issues: list[Dict[str, Any]] = []
    warnings: list[Dict[str, Any]] = []

    try:
        effective_backend = get_storage_backend()
        backend_error: Optional[str] = None
        backend_error_status = "invalid"
    except ConfigEnvConflictError as exc:
        effective_backend = None
        backend_error = exc.code
        backend_error_status = "conflict"
    except ValueError as exc:
        effective_backend = None
        backend_error = str(exc)
        backend_error_status = "invalid"

    default_data_dir_value = (
        str(Path(os.environ[DEFAULT_DATA_DIR_ENV]).expanduser())
        if os.environ.get(DEFAULT_DATA_DIR_ENV)
        else str(default_data_dir())
    )
    data_dir_error: Optional[str] = None
    try:
        _dd_val, _dd_src = get_with_source("data.dir", default_data_dir_value)
        resolved_data_dir = Path(str(_dd_val)).expanduser() if _dd_val else Path(default_data_dir_value)
        if not resolved_data_dir.is_absolute():
            resolved_data_dir = _PROJECT_ROOT / resolved_data_dir
    except ConfigEnvConflictError as exc:
        data_dir_error = exc.code
        resolved_data_dir = None

    service_host_error: Optional[str] = None
    service_port_error: Optional[str] = None
    try:
        resolved_host, _ = get_with_source("service.host", OPERATOR_DEFAULTS["service.host"])
    except ConfigEnvConflictError as exc:
        service_host_error = exc.code
        resolved_host = None
    service_port_zero_fallback = False
    try:
        raw_port, _ = get_with_source("service.port", OPERATOR_DEFAULTS["service.port"])
        if raw_port not in (None, ""):
            if isinstance(raw_port, bool):
                service_port_error = f"invalid service.port: {raw_port!r}"
                resolved_port = None
            else:
                try:
                    resolved_port = int(raw_port)
                except (TypeError, ValueError):
                    service_port_error = f"invalid service.port: {raw_port!r}"
                    resolved_port = None
                else:
                    if resolved_port == 0:
                        service_port_zero_fallback = True
                    elif resolved_port < 0 or resolved_port > 65535:
                        service_port_error = f"service.port must be between 1 and 65535, got {resolved_port!r}"
                        resolved_port = None
        else:
            resolved_port = OPERATOR_DEFAULTS["service.port"]
    except ConfigEnvConflictError as exc:
        service_port_error = exc.code
        resolved_port = None
    effective_service_port = (
        OPERATOR_DEFAULTS["service.port"]
        if service_port_zero_fallback
        else resolved_port
    )

    for key in selected_keys:
        is_sensitive = key in SECRET_KEYS
        if key == "storage.backend" and backend_error is not None:
            issues.append(
                {
                    "key": "storage.backend",
                    "error": backend_error,
                    "env": ENV_MAP.get("storage.backend"),
                }
            )
            values[key] = {
                "value": None,
                "default": OPERATOR_DEFAULTS.get(key),
                "source": "error",
                "overridden_sources": [],
                "env": ENV_MAP.get(key),
                "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                "set": False,
                "configured": False,
                "sensitive": False,
                "status": backend_error_status,
                "error": backend_error,
            }
            continue

        if key == "notifications.feishu.enabled":
            _, explicit_notif = _notifications_explicitly_configured()
            if not explicit_notif and backend_error is not None:
                if scope != "explicit":
                    values[key] = {
                        "value": "unknown",
                        "default": "unknown",
                        "source": "unknown",
                        "overridden_sources": [],
                        "env": ENV_MAP.get(key),
                        "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                        "set": False,
                        "configured": False,
                        "sensitive": False,
                        "status": "unknown",
                        "reason": "depends on invalid storage.backend",
                    }
                continue

        if key == "storage.sqlite.path":
            explicit_sqlite_path = _key_explicitly_set("storage.sqlite.path")
            if not explicit_sqlite_path and (backend_error is not None or data_dir_error is not None):
                if scope != "explicit":
                    values[key] = {
                        "value": "unknown",
                        "default": "unknown",
                        "source": "unknown",
                        "overridden_sources": [],
                        "env": ENV_MAP.get(key),
                        "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                        "set": False,
                        "configured": False,
                        "sensitive": False,
                        "status": "unknown",
                        "reason": "depends on invalid storage.backend or data.dir",
                    }
                continue

        if key == "service.url":
            explicit_svc_url = _key_explicitly_set("service.url")
            if not explicit_svc_url and (service_host_error is not None or service_port_error is not None):
                if scope != "explicit":
                    values[key] = {
                        "value": "unknown",
                        "default": "unknown",
                        "source": "unknown",
                        "overridden_sources": [],
                        "env": ENV_MAP.get(key),
                        "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                        "set": False,
                        "configured": False,
                        "sensitive": False,
                        "status": "unknown",
                        "reason": "depends on invalid service.host or service.port",
                    }
                continue

        if key == "quality.accounts":
            try:
                qa_list, qa_source = resolve_quality_accounts_with_source()
            except ConfigEnvConflictError as exc:
                issues.append(exc.as_issue())
                values[key] = {
                    "value": None,
                    "default": None,
                    "source": "error",
                    "overridden_sources": [],
                    "env": ENV_MAP.get(key),
                    "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                    "set": False,
                    "configured": False,
                    "sensitive": False,
                    "status": "conflict",
                    "error": exc.code,
                }
                continue
            except ValueError as exc:
                issues.append({"key": key, "error": str(exc), "env": ENV_MAP.get(key)})
                values[key] = {
                    "value": None,
                    "default": None,
                    "source": "error",
                    "overridden_sources": [],
                    "env": ENV_MAP.get(key),
                    "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                    "set": False,
                    "configured": False,
                    "sensitive": False,
                    "status": "invalid",
                    "error": str(exc),
                }
                continue
            is_fallback = qa_source.startswith("fallback:")
            if scope == "explicit" and is_fallback:
                continue
            values[key] = {
                "value": qa_list,
                "default": qa_list if is_fallback else None,
                "source": qa_source,
                "overridden_sources": _overridden_sources_for_key(key, qa_source) if not is_fallback else [],
                "env": ENV_MAP.get(key),
                "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                "set": not is_fallback,
                "configured": not is_fallback,
                "sensitive": False,
                "status": "default" if is_fallback else "configured",
            }
            continue

        if key == "nav.accounts":
            raw_nav, found_nav = _raw_file_value("nav.accounts")
            if not found_nav:
                if scope == "explicit":
                    continue
                values[key] = {
                    "value": None,
                    "default": None,
                    "source": "default",
                    "overridden_sources": [],
                    "env": ENV_MAP.get(key),
                    "env_fallbacks": [],
                    "set": False,
                    "configured": False,
                    "sensitive": False,
                    "status": "unset",
                }
                continue
            nav_list, nav_err = parse_explicit_nav_accounts(raw_nav)
            if nav_err is not None:
                err_msg = "nav.accounts must be a non-empty list of non-blank account strings"
                issues.append({"key": key, "error": err_msg, "env": None})
                values[key] = {
                    "value": None,
                    "default": None,
                    "source": "error",
                    "overridden_sources": [],
                    "env": None,
                    "env_fallbacks": [],
                    "set": False,
                    "configured": False,
                    "sensitive": False,
                    "status": "invalid",
                    "error": err_msg,
                }
                continue
            src = f"file:{config_file}"
            values[key] = {
                "value": nav_list,
                "default": None,
                "source": src,
                "overridden_sources": [],
                "env": None,
                "env_fallbacks": [],
                "set": True,
                "configured": True,
                "sensitive": False,
                "status": "configured",
            }
            continue

        effective_default: Any = (
            effective_backend == "feishu"
            if key == "notifications.feishu.enabled"
            else (
                default_data_dir_value
                if key == "data.dir"
                else (
                    str(resolved_data_dir / "portfolio.sqlite3")
                    if key == "storage.sqlite.path" and resolved_data_dir is not None
                    else (
                        f"http://{resolved_host}:{effective_service_port}"
                        if key == "service.url" and resolved_host is not None and effective_service_port is not None
                        else OPERATOR_DEFAULTS.get(key)
                    )
                )
            )
        )
        try:
            value, source = get_with_source(key, effective_default)
        except (FeishuCredentialConfigError, ConfigEnvConflictError) as exc:
            issues.append(exc.as_issue())
            status_label = "conflict" if isinstance(exc, ConfigEnvConflictError) or "conflict" in exc.code else "invalid"
            values[key] = {
                "value": None,
                "default": None if is_sensitive else effective_default,
                "source": "error",
                "overridden_sources": [],
                "env": ENV_MAP.get(key),
                "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                "set": False,
                "configured": False,
                "sensitive": is_sensitive,
                **({"verified": False} if is_sensitive else {}),
                "status": status_label,
                "error": exc.code,
            }
            continue

        if key == "notifications.feishu.enabled":
            try:
                value = feishu_notifications_enabled(backend=effective_backend or "feishu")
            except ValueError as exc:
                issues.append(
                    {
                        "key": "notifications.feishu.enabled",
                        "error": str(exc),
                        "env": ENV_MAP.get("notifications.feishu.enabled"),
                    }
                )
                values[key] = {
                    "value": None,
                    "default": effective_default,
                    "source": "error",
                    "overridden_sources": [],
                    "env": ENV_MAP.get(key),
                    "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                    "set": False,
                    "configured": False,
                    "sensitive": False,
                    "status": "invalid",
                    "error": str(exc),
                }
                continue
        elif key == "storage.backend":
            value = effective_backend
        elif key == "service.port" and service_port_error is not None:
            issues.append({"key": key, "error": service_port_error, "env": ENV_MAP.get(key)})
            values[key] = {
                "value": None,
                "default": effective_default,
                "source": "error",
                "overridden_sources": [],
                "env": ENV_MAP.get(key),
                "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                "set": False,
                "configured": False,
                "sensitive": False,
                "status": "invalid",
                "error": service_port_error,
            }
            continue
        elif key == "futu.profiles" and source != "default" and not isinstance(value, dict):
            err_msg = "futu.profiles must be a mapping keyed by PM account"
            issues.append({"key": key, "error": err_msg, "env": None})
            values[key] = {
                "value": None,
                "default": {},
                "source": "error",
                "overridden_sources": [],
                "env": None,
                "env_fallbacks": [],
                "set": False,
                "configured": False,
                "sensitive": False,
                "status": "invalid",
                "error": err_msg,
            }
            continue

        is_configured = source != "default" and value not in (None, "")
        if scope == "explicit" and not is_configured:
            continue

        warnings.extend(_source_warnings(key, source))
        overridden = _overridden_sources_for_key(key, source) if source != "default" else []
        if is_sensitive:
            displayed = "***" if is_configured else None
            values[key] = {
                "value": displayed,
                "source": source,
                "overridden_sources": overridden,
                "env": ENV_MAP.get(key),
                "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                "set": is_configured,
                "configured": is_configured,
                "sensitive": True,
                "verified": False,
                "status": "configured" if is_configured else "unset",
            }
        else:
            displayed = _redact_value(key, value)
            entry_status = (
                "configured"
                if is_configured
                else ("default" if effective_default not in (None, "") else "unset")
            )
            extra_port_meta: Dict[str, Any] = {}
            if key == "service.port" and service_port_zero_fallback:
                extra_port_meta = {
                    "effective_value": effective_service_port,
                    "note": f"service.port=0 is preserved as configured; runtime effective port falls back to {effective_service_port}",
                }
                warnings.append(
                    {
                        "key": "service.port",
                        "warning": "service_port_zero_fallback",
                        "configured_value": 0,
                        "effective_value": effective_service_port,
                    }
                )
            values[key] = {
                "value": displayed,
                "default": effective_default,
                "source": source,
                "overridden_sources": overridden,
                "env": ENV_MAP.get(key),
                "env_fallbacks": list(ENV_FALLBACKS.get(key, ())),
                "set": is_configured,
                "configured": is_configured,
                "sensitive": False,
                **extra_port_meta,
                "status": entry_status,
            }

    warnings.extend(detect_legacy_env_vars())
    if scope == "explicit":
        warnings.append(
            {
                "code": "CONFIG_INSPECT_DEFAULT_SCOPE",
                "message": "default config inspect shows explicitly configured keys only; pass --all to view all supported keys",
            }
        )
    return {
        "success": not issues,
        "scope": scope,
        "config_file": str(config_file),
        "config_format": config_file.suffix.lower().lstrip(".") or "yaml",
        "config_file_exists": config_file_exists,
        "config_file_env": CONFIG_FILE_ENV,
        "values": values,
        "issues": issues,
        "warnings": warnings,
    }


_ALLOWED_LYNX_IPV4_NETWORKS = (
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("100.64.0.0/10"),
)
_ALLOWED_LYNX_IPV6_NETWORKS = (
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fc00::/7"),
)


def is_non_blank_str(value: Any) -> bool:
    """Return True only when value is a string with non-whitespace characters."""
    return isinstance(value, str) and bool(value.strip())


def _has_non_blank_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return bool(str(value).strip())


def _is_allowed_lynx_bind_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in network for network in _ALLOWED_LYNX_IPV4_NETWORKS)
    return any(ip in network for network in _ALLOWED_LYNX_IPV6_NETWORKS)


def _parse_strict_port(raw: Any) -> Optional[int]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        port = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        try:
            port = int(text)
        except ValueError:
            return None
    else:
        return None
    return port if 1 <= port <= 65535 else None


def _safe_repr(value: Any, *, max_len: int = 80) -> str:
    try:
        rendered = repr(value)
    except ValueError:
        return "<unrepresentable value>"
    if len(rendered) > max_len:
        return f"{rendered[:max_len]}..."
    return rendered


def validate_deploy_config(
    *,
    require_futu: bool = False,
    require_quality: bool = False,
    require_secure_feishu: bool = False,
) -> Dict[str, Any]:
    """Validate configuration by storage backend, notifications, listener, and optional features."""
    issues = []
    warnings = []

    try:
        storage_backend = get_storage_backend()
    except ValueError as exc:
        issues.append(
            {
                "key": "storage.backend",
                "error": str(exc),
                "env": ENV_MAP.get("storage.backend"),
            }
        )
        storage_backend = "feishu"

    _, notifications_explicit = _notifications_explicitly_configured()
    notifications_valid = True
    try:
        notifications_enabled = feishu_notifications_enabled(backend=storage_backend)
    except ValueError as exc:
        issues.append(
            {
                "key": "notifications.feishu.enabled",
                "error": str(exc),
                "env": ENV_MAP.get("notifications.feishu.enabled"),
            }
        )
        notifications_enabled = False
        notifications_valid = False
    feishu_storage_active = storage_backend == "feishu"

    try:
        environment_secure_mode = secure_feishu_credentials_required()
        secure_mode_valid = True
    except FeishuCredentialConfigError as exc:
        issues.append(exc.as_issue())
        environment_secure_mode = True
        secure_mode_valid = False
    effective_secure_mode = bool(require_secure_feishu or environment_secure_mode)

    def resolved(key: str, default=None):
        try:
            value, source = _resolve_with_source(
                key,
                default,
                secure_override=effective_secure_mode,
            )
        except (FeishuCredentialConfigError, ConfigEnvConflictError) as exc:
            if not any(item.get("key") == exc.key for item in issues):
                issues.append(exc.as_issue())
            return default
        warnings.extend(_source_warnings(key, source))
        return value

    def require_key(
        key: str,
        *,
        error: str = "missing required value",
        strict_str: bool = False,
    ) -> None:
        if key not in required_keys:
            required_keys.append(key)
        value = resolved(key)
        valid = is_non_blank_str(value) if strict_str else _has_non_blank_value(value)
        if not valid and not any(
            item.get("key") == key for item in issues
        ):
            issues.append(
                {
                    "key": key,
                    "error": error,
                    "env": ENV_MAP.get(key),
                }
            )

    required_keys: list[str] = []
    sqlite_diagnostics: dict[str, Any] = {}
    if feishu_storage_active:
        for key in REQUIRED_DAILY_JOB_KEYS:
            require_key(key, strict_str=key in _STRICT_FEISHU_CREDENTIAL_KEYS)
        if notifications_explicit and notifications_enabled:
            for key in REQUIRED_AGENT_MESSAGE_KEYS:
                require_key(key, strict_str=True)
    else:
        raw_sqlite_path = get("storage.sqlite.path")
        sqlite_path_valid = True
        if raw_sqlite_path not in (None, ""):
            path_text = str(raw_sqlite_path).strip()
            if not path_text or "\x00" in path_text:
                sqlite_path_valid = False
                issues.append(
                    {
                        "key": "storage.sqlite.path",
                        "error": "invalid SQLite database path",
                        "env": ENV_MAP.get("storage.sqlite.path"),
                    }
                )
        if sqlite_path_valid:
            sqlite_path = get_sqlite_db_path()
            sqlite_diagnostics["sqlite_db_path"] = str(sqlite_path)
            sqlite_diagnostics["sqlite_db_exists"] = sqlite_path.exists()
            if sqlite_path.exists():
                if sqlite_path.is_dir():
                    issues.append(
                        {
                            "key": "storage.sqlite.path",
                            "error": f"SQLite database path is a directory: {sqlite_path}",
                            "env": ENV_MAP.get("storage.sqlite.path"),
                        }
                    )
                else:
                    try:
                        from src.storage.sqlite.migrations import verify_schema_readonly

                        verified = verify_schema_readonly(sqlite_path)
                        sqlite_diagnostics["sqlite_schema_version"] = verified["schema_version"]
                        sqlite_diagnostics["sqlite_write_seq"] = verified["write_seq"]
                    except Exception as exc:
                        issues.append(
                            {
                                "key": "storage.sqlite.path",
                                "error": f"SQLite database verification failed: {exc}",
                                "env": ENV_MAP.get("storage.sqlite.path"),
                            }
                        )
        if notifications_enabled:
            for key in REQUIRED_AGENT_MESSAGE_KEYS:
                require_key(key, strict_str=True)

    if require_secure_feishu:
        secure_required: list[str] = []
        if feishu_storage_active:
            secure_required.extend(("feishu.agent.app_id", "feishu.agent.app_secret"))
            if notifications_enabled:
                secure_required.append("feishu.agent.open_id")
            secure_required.extend(REQUIRED_LISTENER_KEYS)
        elif notifications_enabled:
            secure_required.extend(REQUIRED_AGENT_MESSAGE_KEYS)
        for key in secure_required:
            value = resolved(key)
            if not is_non_blank_str(value) and not any(
                item.get("key") == key for item in issues
            ):
                issues.append(
                    {
                        "key": key,
                        "error": "missing required value",
                        "env": ENV_MAP.get(key),
                    }
                )

    if feishu_storage_active:
        app_token = resolved("feishu.app_token")
        for key in (
            "feishu.tables.holdings",
            "feishu.tables.nav_history",
            "feishu.tables.cash_flow",
            "feishu.tables.holdings_snapshot",
        ):
            value = resolved(key)
            if not _has_non_blank_value(value):
                continue
            try:
                parse_table_ref(
                    value,
                    default_app_token=app_token,
                    table_name=key.removeprefix("feishu.tables."),
                )
            except ValueError as exc:
                issues.append({
                    "key": key,
                    "error": str(exc),
                    "env": ENV_MAP.get(key),
                })

    if get_bool("service.lynx_api.enabled", False):
        raw_bind_host = get("service.lynx_api.bind_host")
        host_text = str(raw_bind_host).strip() if raw_bind_host is not None else ""
        if not host_text:
            issues.append(
                {
                    "key": "service.lynx_api.bind_host",
                    "error": "missing required private bind_host when service.lynx_api.enabled is true",
                    "env": ENV_MAP.get("service.lynx_api.bind_host"),
                }
            )
        else:
            try:
                parsed_ip = ipaddress.ip_address(host_text)
            except ValueError:
                issues.append(
                    {
                        "key": "service.lynx_api.bind_host",
                        "error": f"service.lynx_api.bind_host must be a valid private or loopback IP address: {host_text!r}",
                        "env": ENV_MAP.get("service.lynx_api.bind_host"),
                    }
                )
            else:
                if not _is_allowed_lynx_bind_ip(parsed_ip):
                    issues.append(
                        {
                            "key": "service.lynx_api.bind_host",
                            "error": f"service.lynx_api.bind_host must be a non-wildcard private, Tailscale, or loopback IP: {host_text!r}",
                            "env": ENV_MAP.get("service.lynx_api.bind_host"),
                        }
                    )

        raw_bind_port = get("service.lynx_api.bind_port")
        if raw_bind_port not in (None, ""):
            if _parse_strict_port(raw_bind_port) is None:
                issues.append(
                    {
                        "key": "service.lynx_api.bind_port",
                        "error": f"service.lynx_api.bind_port must be an integer between 1 and 65535: {_safe_repr(raw_bind_port)}",
                        "env": ENV_MAP.get("service.lynx_api.bind_port"),
                    }
                )

        allowed_cidrs = get("service.lynx_api.allowed_cidrs")
        if allowed_cidrs is not None:
            if isinstance(allowed_cidrs, str):
                parsed_cidr_entries = [part.strip() for part in allowed_cidrs.split(",") if part.strip()]
            elif isinstance(allowed_cidrs, list):
                parsed_cidr_entries = allowed_cidrs
            else:
                parsed_cidr_entries = []
            if not parsed_cidr_entries:
                issues.append(
                    {
                        "key": "service.lynx_api.allowed_cidrs",
                        "error": "service.lynx_api.allowed_cidrs must be a non-empty list of CIDR strings",
                        "env": ENV_MAP.get("service.lynx_api.allowed_cidrs"),
                    }
                )
            else:
                for raw_cidr in parsed_cidr_entries:
                    try:
                        ipaddress.ip_network(str(raw_cidr).strip(), strict=False)
                    except ValueError:
                        issues.append(
                            {
                                "key": "service.lynx_api.allowed_cidrs",
                                "error": f"invalid CIDR entry: {raw_cidr!r}",
                                "env": ENV_MAP.get("service.lynx_api.allowed_cidrs"),
                            }
                        )

    if require_futu:
        profiles = get("futu.profiles")
        if not isinstance(profiles, dict) or not profiles:
            issues.append({
                "key": "futu.profiles",
                "error": "missing explicit PM account -> Futu OpenD profiles",
                "env": None,
            })
        else:
            for account in sorted(profiles):
                try:
                    get_futu_profile(str(account))
                except (TypeError, ValueError) as exc:
                    issues.append({
                        "key": f"futu.profiles.{account}",
                        "error": str(exc),
                        "env": None,
                    })
        if notifications_enabled:
            for key in REQUIRED_AGENT_MESSAGE_KEYS:
                if not is_non_blank_str(resolved(key)) and not any(
                    item.get("key") == key for item in issues
                ):
                    issues.append({"key": key, "error": "missing Futu sync receipt config", "env": ENV_MAP.get(key)})
        try:
            __import__("futu")
        except Exception:
            try:
                __import__("moomoo")
            except Exception:
                warnings.append({"key": "futu.sdk", "warning": "futu/moomoo SDK is not importable; Futu sync will fail unless installed"})
        mapping_result = validate_futu_account_mappings(get_quality_accounts())
        issues.extend(
            {
                "key": f"futu.profiles.{item['account']}",
                "error": item["error"],
                "env": None,
            }
            for item in mapping_result["issues"]
        )

    if effective_secure_mode:
        user_token_sources = _configured_sources("feishu.user_token")
        if user_token_sources:
            issues.append(
                {
                    "key": "feishu.user_token",
                    "error": "insecure_identity_override",
                    "sources": user_token_sources,
                }
            )

    if require_quality:
        if not is_non_blank_str(resolved("quality.read_token")):
            issues.append({
                "key": "quality.read_token",
                "error": "missing quality read token",
                "env": ENV_MAP.get("quality.read_token"),
            })
        try:
            _qa_list, qa_source = resolve_quality_accounts_with_source()
        except (ValueError, ConfigEnvConflictError) as exc:
            issues.append({
                "key": "quality.accounts",
                "error": str(exc),
                "env": ENV_MAP.get("quality.accounts"),
            })
        else:
            if qa_source.startswith("fallback:") or not _qa_list:
                issues.append({
                    "key": "quality.accounts",
                    "error": "at least one quality account is required",
                    "env": ENV_MAP.get("quality.accounts"),
                })

    _nav_accounts_list, nav_accounts_err = parse_explicit_nav_accounts(get("nav.accounts"))
    if nav_accounts_err == "invalid":
        issues.append({
            "key": "nav.accounts",
            "error": (
                "nav.accounts must be a non-empty list of non-blank account name strings"
            ),
            "env": None,
        })
    elif nav_accounts_err in ("missing", "empty"):
        warnings.append({
            "key": "nav.accounts",
            "warning": "nav_accounts_not_configured",
            "message": (
                "nav.accounts is not explicitly configured; scheduled NAV jobs and "
                "daily-job require an explicit non-empty nav.accounts list "
                "(legacy implicit defaults are no longer assumed)"
            ),
        })

    warnings.extend(detect_legacy_env_vars())

    data_dir_path = peek_data_dir()
    logs_dir_path = peek_logs_dir()
    configured_effects = get("cash_flow.effects.db_path")
    if configured_effects not in (None, ""):
        eff_candidate = Path(str(configured_effects)).expanduser()
        effects_db_path = eff_candidate if eff_candidate.is_absolute() else (data_dir_path / eff_candidate)
    else:
        effects_db_path = data_dir_path / "cash_flow_effects.sqlite3"
    op_env, _ = _read_key_env("operation_state.db_path")
    if op_env:
        op_candidate = Path(op_env).expanduser()
        operation_state_db_path = op_candidate if op_candidate.is_absolute() else (_PROJECT_ROOT / op_candidate)
    else:
        operation_state_db_path = data_dir_path / "mino_operation_state.sqlite3"
    legacy_op_detected = (
        not operation_state_db_path.exists()
        and (data_dir_path / "pm_operation_state.sqlite3").exists()
    )
    sqlite_triplet_paths = (
        get_sqlite_db_path(),
        effects_db_path,
        operation_state_db_path,
    )
    existing_triplet = [p.exists() for p in sqlite_triplet_paths]
    partial_sqlite_state = any(existing_triplet) and not all(existing_triplet)
    if partial_sqlite_state:
        warnings.append({
            "key": "storage.sqlite",
            "warning": "partial_sqlite_state",
            "message": "Only part of the three SQLite databases exists; inspect before initializing or writing.",
        })
    if legacy_op_detected:
        warnings.append({
            "key": "operation_state.db_path",
            "warning": "legacy_migration_required",
            "message": "Legacy pm_operation_state.sqlite3 detected; run `mino admin migrate-legacy --preview`.",
        })

    web_diagnostics: dict[str, Any] = {}
    try:
        from src.web.config import load_web_settings

        web_cfg = load_web_settings(
            get_config_file() if get_config_file().exists() else None,
            environ=os.environ,
            repo_root=_PROJECT_ROOT,
        )
        web_diagnostics = {
            "web_state_dir": str(web_cfg.state_dir),
            "web_auth_db_path": str(web_cfg.auth_db_path),
            "web_visible_accounts": list(web_cfg.visible_accounts),
            "web_default_account": web_cfg.default_account,
            "web_listen_host": web_cfg.network.listen_host,
            "web_port": web_cfg.port,
        }
    except Exception as exc:
        web_diagnostics = {"web_config_error": str(exc)}

    return {
        "success": not issues,
        "config_file": str(get_config_file()),
        "config_format": get_config_file().suffix.lower().lstrip(".") or "yaml",
        "config_file_exists": get_config_file().exists(),
        "storage_backend": storage_backend,
        "data_dir": str(data_dir_path),
        "logs_dir": str(logs_dir_path),
        "cutover_date": get("cash_flow.effects.cutover_date"),
        "effects_db_path": str(effects_db_path),
        "operation_state_db_path": str(operation_state_db_path),
        "partial_sqlite_state": partial_sqlite_state,
        "legacy_operation_state_db_detected": legacy_op_detected,
        **sqlite_diagnostics,
        **web_diagnostics,
        "notifications_feishu_enabled": notifications_enabled if notifications_valid else None,
        "issues": issues,
        "warnings": warnings,
        "required_keys": required_keys,
        "secure_feishu_required": bool(
            effective_secure_mode
        ),
        "secure_feishu_mode_valid": secure_mode_valid,
    }


def get_futu_account_settings(account: str) -> Dict[str, Any]:
    """Return quality evidence settings from the canonical Futu profile."""
    normalized = str(account or "").strip().lower()
    if not normalized or not normalized.replace("_", "").replace("-", "").isalnum():
        raise ValueError("invalid portfolio account label")
    profile = get_futu_profile(normalized)
    acc_id = int(profile["acc_id"])
    if acc_id <= 0:
        raise ValueError(f"futu.profiles.{normalized}.acc_id must be positive")
    trd_env = str(profile["trd_env"]).upper()
    if trd_env != "REAL":
        raise ValueError(f"futu.profiles.{normalized}.trd_env must be REAL")
    trd_market = str(profile["trd_market"]).upper()
    if not trd_market:
        raise ValueError(f"futu.profiles.{normalized}.trd_market must be explicit")
    account_fingerprint = (
        f"sha256:{hashlib.sha256(str(acc_id).encode()).hexdigest()}"
    )
    return {
        "account": normalized,
        "acc_id": acc_id,
        "account_fingerprint": account_fingerprint,
        "profile_fingerprint": _futu_profile_fingerprint(profile),
        "host": profile["host"],
        "port": profile["port"],
        "trd_env": trd_env,
        "trd_market": trd_market,
    }


def validate_futu_account_mappings(accounts: Iterable[str]) -> Dict[str, Any]:
    issues = []
    mappings = []
    seen: Dict[int, str] = {}
    for account in accounts:
        try:
            settings = get_futu_account_settings(account)
        except ValueError as exc:
            issues.append({"account": str(account).lower(), "error": str(exc)})
            continue
        acc_id = settings["acc_id"]
        if acc_id in seen:
            issues.append({
                "account": settings["account"],
                "error": f"acc_id duplicates account {seen[acc_id]}",
            })
        else:
            seen[acc_id] = settings["account"]
        mappings.append({
            key: value
            for key, value in settings.items()
            if key != "acc_id"
        })
    return {
        "success": not issues,
        "mappings": mappings,
        "issues": issues,
    }


def get_bool(key: str, default: bool = False) -> bool:
    """获取布尔配置值，支持 env/config 中常见字符串表示。"""
    value = get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0

    normalized = str(value).strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES or normalized == "":
        return False
    return default


def get_int(key: str, default: Optional[int] = None) -> Optional[int]:
    """获取整数配置值；缺失或无法解析时返回 default。"""
    value = get(key)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def get_float(key: str, default: Optional[float] = None) -> Optional[float]:
    """获取浮点配置值；缺失、非有限或非正数时返回 default。"""
    value = get(key)
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed <= 0 or parsed != parsed or parsed in (float("inf"), float("-inf")):
        return default
    return parsed


# ========== 常用配置的便捷访问 ==========

def get_account() -> str:
    """获取默认账户标识"""
    return get("account", "default")


def _parse_strict_quality_accounts(raw: Any) -> list[str]:
    """Parse an explicitly configured quality.accounts value; reject empty, delimiter-only, or invalid types."""
    if isinstance(raw, bool) or raw is None:
        raise ValueError("quality.accounts must be a non-empty list of account strings")
    if isinstance(raw, str):
        parts = [part.strip().lower() for part in raw.split(",") if part.strip()]
        if not parts:
            raise ValueError("quality.accounts cannot be empty or delimiter-only")
        return list(dict.fromkeys(parts))
    if isinstance(raw, (list, tuple)):
        if not raw:
            raise ValueError("quality.accounts cannot be an empty list")
        cleaned: list[str] = []
        for entry in raw:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError("quality.accounts must contain only non-empty account strings")
            if "," in entry:
                raise ValueError(
                    "quality.accounts list elements cannot contain commas or delimiter-only tokens"
                )
            cleaned.append(entry.strip().lower())
        return list(dict.fromkeys(cleaned))
    raise ValueError("quality.accounts must be a non-empty list of account strings")


def resolve_quality_accounts_with_source() -> tuple[list[str], str]:
    """Resolve quality.accounts with explicit source; fall back to default account ONLY when truly missing."""
    config_file = get_config_file()
    if config_file.exists():
        try:
            _load_structured_config(config_file)
        except (OSError, ValueError, json.JSONDecodeError, yaml.YAMLError) as exc:
            raise ValueError(
                f"config file is unreadable or invalid: {type(exc).__name__}"
            ) from exc

    canonical_env = ENV_MAP["quality.accounts"]
    legacy_envs = LEGACY_ENV_ALIASES.get("quality.accounts", ())
    canonical_present = canonical_env in os.environ
    canonical_val = os.environ.get(canonical_env) if canonical_present else None
    legacy_present = [(env_name, os.environ[env_name]) for env_name in legacy_envs if env_name in os.environ]

    if canonical_present:
        for legacy_env, legacy_val in legacy_present:
            if legacy_val != canonical_val:
                raise ConfigEnvConflictError(
                    key="quality.accounts",
                    canonical_env=canonical_env,
                    legacy_env=legacy_env,
                )
        return _parse_strict_quality_accounts(canonical_val), f"env:{canonical_env}"

    if len(legacy_present) > 1:
        first_env, first_val = legacy_present[0]
        for other_env, other_val in legacy_present[1:]:
            if other_val != first_val:
                raise ConfigEnvConflictError(
                    key="quality.accounts",
                    canonical_env=canonical_env,
                    legacy_env=other_env,
                )
    if legacy_present:
        legacy_env, legacy_val = legacy_present[0]
        return _parse_strict_quality_accounts(legacy_val), f"legacy-env:{legacy_env}"

    file_val, found = _raw_file_value("quality.accounts")
    if found:
        return _parse_strict_quality_accounts(file_val), f"file:{config_file}"

    override_val = get("quality.accounts")
    if override_val is not None:
        return _parse_strict_quality_accounts(override_val), "config:override"

    default_acct, acct_source = get_with_source("account", "default")
    normalized_default = str(default_acct or "default").strip().lower() or "default"
    return [normalized_default], f"fallback:account({acct_source})"


def get_quality_accounts() -> list[str]:
    accounts, _source = resolve_quality_accounts_with_source()
    return accounts


def get_initial_value() -> float:
    """获取初始账户净值（净值=1 时的总资产）"""
    val = get("initial_value")
    return float(val) if val is not None else 0.0


def get_start_year() -> int:
    """获取收益统计起始年份"""
    return get_int("start_year", 2024) or 2024


def peek_data_dir() -> Path:
    """Resolve the active data directory without creating it.

    Precedence:
    1. Explicit ``MINO_DATA_DIR`` / ``PM_DATA_DIR`` environment override
    2. Configured ``data.dir`` in active YAML config
    3. Deployment fallback ``MINO_DEFAULT_DATA_DIR`` (exported by launcher / systemd units)
    4. Dynamic fallback ``default_data_dir()`` (``~/.mino/data``)
    """
    configured = get("data.dir")
    if configured:
        data_dir = Path(configured).expanduser()
    else:
        launcher_default = os.environ.get(DEFAULT_DATA_DIR_ENV)
        if launcher_default:
            data_dir = Path(launcher_default).expanduser()
        else:
            data_dir = default_data_dir()
    if not data_dir.is_absolute():
        data_dir = _PROJECT_ROOT / data_dir
    return data_dir


def get_data_dir() -> Path:
    """获取数据目录（默认 ~/.mino/data）"""
    data_dir = peek_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def peek_logs_dir() -> Path:
    """Resolve the active runtime logs directory without creating it (default ~/.mino/logs)."""
    configured = get("logs.dir")
    if configured:
        logs_dir = Path(str(configured)).expanduser()
    else:
        logs_dir = default_logs_dir()
    if not logs_dir.is_absolute():
        logs_dir = _PROJECT_ROOT / logs_dir
    return logs_dir


def get_logs_dir() -> Path:
    """Return and ensure the active runtime logs directory (default ~/.mino/logs)."""
    logs_dir = peek_logs_dir()
    logs_dir.mkdir(parents=True, exist_ok=True)
    return logs_dir


def get_service_host() -> str:
    """获取本地 HTTP 服务监听地址。"""
    return str(get("service.host", "127.0.0.1"))


def get_service_port() -> int:
    """获取本地 HTTP 服务端口。"""
    return get_int("service.port", 8765) or 8765


def get_service_url() -> str:
    """获取本地 HTTP 服务 URL。"""
    configured = get("service.url")
    if configured:
        return str(configured).rstrip("/")
    return f"http://{get_service_host()}:{get_service_port()}"


DEFAULT_LYNX_ALLOWED_CIDRS: tuple[str, ...] = (
    "127.0.0.1/32",
    "::1/128",
    "100.64.0.0/10",
)


def get_lynx_api_enabled() -> bool:
    """Return whether the optional private-network Lynx API listener is enabled."""
    return get_bool("service.lynx_api.enabled", False)


def get_lynx_api_bind_host() -> Optional[str]:
    """Return the configured Lynx API bind host IP, or None if unset."""
    raw = get("service.lynx_api.bind_host")
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def get_lynx_api_bind_port() -> int:
    """Return the configured Lynx API bind port (default 8766)."""
    raw = get("service.lynx_api.bind_port")
    if raw in (None, ""):
        return 8766
    parsed = _parse_strict_port(raw)
    if parsed is None:
        raise ValueError(
            f"service.lynx_api.bind_port must be an integer between 1 and 65535: {_safe_repr(raw)}"
        )
    return parsed


def get_lynx_api_allowed_cidrs() -> list[str]:
    """Return validated CIDR allowlist for /api/lynx/v1/* (defaults to loopback + Tailscale CGNAT)."""
    raw = get("service.lynx_api.allowed_cidrs")
    if raw is None:
        return list(DEFAULT_LYNX_ALLOWED_CIDRS)
    if isinstance(raw, str):
        entries = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        entries = [str(item).strip() for item in raw if str(item or "").strip()]
    else:
        raise ValueError("service.lynx_api.allowed_cidrs must be a non-empty list of CIDR strings")
    if not entries:
        raise ValueError("service.lynx_api.allowed_cidrs must be a non-empty list of CIDR strings")
    validated: list[str] = []
    for entry in entries:
        ipaddress.ip_network(entry, strict=False)
        validated.append(entry)
    return validated


def get_backup_online_quiesce_enabled() -> bool:
    """Return whether online backup quiesce via loopback API is enabled."""
    return get_bool("service.backup_quiesce.enabled", False)


def get_feishu_table_ref(table_name: str) -> tuple[str, str]:
    """Resolve one configured Base table without creating a network client."""

    resolved_name = str(table_name or "").strip()
    if not resolved_name:
        raise ValueError("Feishu table name is required")
    app_token, table_id = parse_table_ref(
        get(f"feishu.tables.{resolved_name}"),
        default_app_token=get("feishu.app_token"),
        table_name=resolved_name,
    )
    assert app_token is not None
    return app_token, table_id


def _raw_file_value(key: str) -> tuple[Any, bool]:
    """Return the exact node stored in config.yaml without collapsing empty strings."""
    node: Any = _load_config_file()
    for part in key.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return None, False
    return node, True


def normalize_storage_backend(raw: Any) -> str:
    """Validate and normalize an explicit storage.backend value ('feishu' or 'sqlite')."""
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"unsupported storage.backend: {raw!r}")
    normalized = str(raw).strip().lower()
    if normalized not in {"feishu", "sqlite"}:
        raise ValueError(f"unsupported storage.backend: {raw!r}")
    return normalized


def get_storage_backend() -> str:
    """Return the validated storage backend ('feishu' or 'sqlite').

    Unset or empty-string env overrides fall back to config.yaml and then
    default to ``'feishu'``. Whitespace-only overrides are rejected fail-closed
    so they can never silently downgrade ``storage.backend: sqlite`` to Feishu.
    """
    env_raw, _ = _read_key_env("storage.backend")
    if env_raw is not None and env_raw != "":
        return normalize_storage_backend(env_raw)
    file_raw, found = _raw_file_value("storage.backend")
    if found and file_raw is not None and file_raw != "":
        return normalize_storage_backend(file_raw)
    return "feishu"


def get_sqlite_db_path() -> Path:
    """Return the configured SQLite primary database path without creating it."""
    configured, _ = _resolve_with_source("storage.sqlite.path", None)
    if configured not in (None, ""):
        path = Path(str(configured)).expanduser()
        if not path.is_absolute():
            path = _PROJECT_ROOT / path
        return path
    return peek_data_dir() / "portfolio.sqlite3"


def _notifications_explicitly_configured() -> tuple[Any, bool]:
    env_raw, _ = _read_key_env("notifications.feishu.enabled")
    if env_raw is not None and env_raw != "":
        return env_raw, True
    file_raw, found = _raw_file_value("notifications.feishu.enabled")
    if found and file_raw is not None and file_raw != "":
        return file_raw, True
    return None, False


def parse_strict_bool(raw: Any, *, key: str = "notifications.feishu.enabled") -> bool:
    """Parse an explicit boolean setting strictly; reject typos and unsupported types."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        normalized = raw.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
    raise ValueError(
        f"invalid boolean value for {key}: {_safe_repr(raw)} "
        "(expected true/false/1/0/yes/no/on/off)"
    )


def feishu_notifications_enabled(*, backend: Optional[str] = None) -> bool:
    """Return whether Feishu message notifications are enabled.

    Defaults to ``True`` under ``storage.backend='feishu'`` for backward
    compatibility, and ``False`` under ``storage.backend='sqlite'`` unless
    explicitly enabled via ``notifications.feishu.enabled``. Explicit invalid
    values fail closed with ``ValueError`` instead of falling back to defaults.
    """
    active_backend = backend or get_storage_backend()
    raw, explicit = _notifications_explicitly_configured()
    if not explicit:
        return active_backend == "feishu"
    return parse_strict_bool(raw, key="notifications.feishu.enabled")
