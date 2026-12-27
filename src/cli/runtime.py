"""Local PortfolioService runtime wiring, stdout isolation, and error mapping."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import os
from pathlib import Path
import sys
from typing import Any, Iterator, Mapping, Optional

from src import config
from src.app.account_group_service import AccountGroupError
from src.app.business_calendar_service import BusinessCalendarService
from src.app.cash_flow_api_service import CashFlowApiError
from src.app.cash_flow_effect_store import EffectApplyingProtectedError
from src.app.cash_flow_effect_service import CashFlowEffectConflictError
from src.app.manual_holding_service import ManualHoldingError
from src.app.operation_state._base import LegacyMigrationRequiredError
from src.app.operation_state._fx_confirmation_mixin import FXConfirmationConflictError
from src.app.performance_query_service import PerformanceQueryError
from src.app.snapshot_query_service import SnapshotQueryError
from src.domain.broker_policy import BrokerPolicyError
from src.domain.holding_mutations import HoldingMutationConflictError
from src.domain.incidents import IncidentCursorError
from src.maintenance.legacy_migration import LegacyMigrationError
from src.service.application import PortfolioService
from src.service.client import PortfolioServiceResponseError
from src.storage.protocol import StorageError, UnsupportedStorageOperationError
from src.storage.sqlite.connection import NumericDomainError
from src.storage.sqlite.storage import SqliteStorage

from .formatting import FormatConflictError


class CliError(Exception):
    """Structured CLI error mapped to a stable error code and non-zero exit code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = 1,
        retryable: bool = False,
        status: str = "error",
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.code = str(code)
        self.message = str(message)
        self.exit_code = int(exit_code)
        self.retryable = bool(retryable)
        self.status = str(status)
        self.details = dict(details or {})
        super().__init__(self.message)


def configure_runtime_logging(*, debug: bool = False) -> None:
    """Send all logging to stderr and keep stdout strictly clean for business output."""
    level = logging.DEBUG if debug else logging.WARNING
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root_logger.addHandler(handler)
    else:
        for handler in root_logger.handlers:
            if isinstance(handler, logging.StreamHandler) and getattr(handler, "stream", None) is sys.stdout:
                handler.setStream(sys.stderr)
    root_logger.setLevel(level)


@contextmanager
def suppress_stdout(*, debug: bool = False) -> Iterator[None]:
    """Prevent internal print() calls from polluting stdout unless --debug redirects to stderr."""
    if debug:
        old_stdout = sys.stdout
        sys.stdout = sys.stderr
        try:
            yield
        finally:
            sys.stdout = old_stdout
        return

    with open(os.devnull, "w", encoding="utf-8") as devnull:
        old_stdout = sys.stdout
        sys.stdout = devnull
        try:
            yield
        finally:
            sys.stdout = old_stdout


def _anchor_config_path_preserving_leaf(raw: str | Path) -> str:
    """Anchor a config path against caller CWD resolving symlink/.. in parent without dereferencing leaf."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    if path.name and path.name not in (".", ".."):
        return str(path.parent.resolve(strict=False) / path.name)
    return str(path.resolve(strict=False))


def _apply_env_and_cli_overrides(args: Any) -> dict[str, Optional[str]]:
    """Honor optional CLI path flags (using canonical MINO_* env vars) before loading config/storage."""
    changed = False
    previous: dict[str, Optional[str]] = {}

    def _set_env(key: str, value: str) -> None:
        nonlocal changed
        if os.environ.get(key) != value:
            previous.setdefault(key, os.environ.get(key))
            os.environ[key] = value
            changed = True

    def _unset_env(key: str) -> None:
        nonlocal changed
        if key in os.environ:
            previous.setdefault(key, os.environ.get(key))
            del os.environ[key]
            changed = True

    cli_config = getattr(args, "config", None)
    cli_data_dir = getattr(args, "data_dir", None)
    cli_db_path = getattr(args, "db_path", None)
    is_admin = getattr(args, "resource", None) == "admin"

    if cli_config:
        _set_env("MINO_CONFIG_FILE", _anchor_config_path_preserving_leaf(cli_config))
        _unset_env("PORTFOLIO_CONFIG_FILE")
    if cli_data_dir:
        _set_env("MINO_DATA_DIR", str(Path(cli_data_dir).expanduser()))
        _unset_env("PM_DATA_DIR")
    if cli_db_path:
        _set_env("MINO_SQLITE_DB_PATH", str(Path(cli_db_path).expanduser()))
        _unset_env("PM_SQLITE_DB_PATH")

    # When a SQLite DB path or MINO_DATA_DIR containing portfolio.sqlite3 is explicitly given
    # without an explicit storage backend override, select sqlite automatically for business commands.
    has_explicit_backend = bool(
        os.environ.get("MINO_STORAGE_BACKEND") or os.environ.get("PM_STORAGE_BACKEND")
    )
    if not has_explicit_backend:
        if cli_db_path or os.environ.get("MINO_SQLITE_DB_PATH") or os.environ.get("PM_SQLITE_DB_PATH"):
            _set_env("MINO_STORAGE_BACKEND", "sqlite")
        elif not is_admin and (cli_data_dir or os.environ.get("MINO_DATA_DIR")):
            candidate_dir = Path(cli_data_dir or os.environ["MINO_DATA_DIR"]).expanduser()
            if (candidate_dir / "portfolio.sqlite3").exists():
                _set_env("MINO_STORAGE_BACKEND", "sqlite")

    if changed:
        config.reload_config()
    return previous


def build_offline_calendar() -> tuple[BusinessCalendarService, dict[str, Any]]:
    """Build a strictly offline BusinessCalendarService using local configured holidays only.

    Never invokes ``BusinessCalendarService.from_config()`` or ``futu.OpenQuoteContext``.
    """
    holidays: list[str] = []
    for key in ("nav.holidays", "calendar.holidays"):
        raw = config.get(key)
        if raw in (None, ""):
            continue
        if isinstance(raw, str):
            holidays.extend(part.strip() for part in raw.split(",") if part.strip())
        elif isinstance(raw, (list, tuple, set)):
            holidays.extend(str(item).strip() for item in raw if str(item or "").strip())
    cal = BusinessCalendarService(holidays=holidays)
    basis = "offline_configured_holidays" if cal.holidays else "offline_weekday_heuristic"
    meta: dict[str, Any] = {
        "calendar_basis": basis,
        "calendar_verified": False,
        "configured_holidays_count": len(cal.holidays),
        "note": (
            "Offline local calendar excludes weekends and configured nav.holidays only; "
            "without an authoritative 3-market trading calendar, unverified weekday gaps "
            "are not asserted as confirmed missing-NAV blockers."
        ),
    }
    return cal, meta


def apply_runtime_env_overrides(args: Any) -> dict[str, Optional[str]]:
    """Public wrapper applying MINO_* env vars and CLI path overrides before config reads."""
    return _apply_env_and_cli_overrides(args)


def has_explicit_cli_path_override(args: Any) -> bool:
    """Return True if the CLI invocation specifies an explicit config/data/db path flag."""
    return any(
        getattr(args, attr, None) is not None
        for attr in ("config", "data_dir", "db_path")
    )


def has_client_storage_env_override() -> bool:
    """Single source of truth for local client storage env overrides that should bypass default HTTP service.

    Returns True when the client environment sets a custom per-store DB path, a ``MINO_DATA_DIR`` /
    ``PM_DATA_DIR`` diverging from the configured/default baseline, or a ``MINO_STORAGE_BACKEND`` /
    ``PM_STORAGE_BACKEND`` diverging from the configured YAML backend.
    """
    for env_key in (
        "MINO_OPERATION_STATE_DB_PATH",
        "PM_OPERATION_STATE_DB_PATH",
        "MINO_CASH_FLOW_EFFECTS_DB_PATH",
        "PM_CASH_FLOW_EFFECTS_DB_PATH",
        "MINO_SQLITE_DB_PATH",
        "PM_SQLITE_DB_PATH",
    ):
        if os.environ.get(env_key):
            return True

    env_backend = os.environ.get("MINO_STORAGE_BACKEND") or os.environ.get("PM_STORAGE_BACKEND")
    if env_backend:
        file_backend, found_backend = config._get_from_file("storage.backend", None)
        baseline_backend = (
            str(file_backend).strip().lower()
            if (found_backend and file_backend not in (None, ""))
            else "feishu"
        )
        if str(env_backend).strip().lower() != baseline_backend:
            return True

    env_data_dir = os.environ.get("MINO_DATA_DIR") or os.environ.get("PM_DATA_DIR")
    if env_data_dir:
        env_path = Path(str(env_data_dir)).expanduser()
        if not env_path.is_absolute():
            env_path = config._PROJECT_ROOT / env_path
        file_dir, found = config._get_from_file("data.dir", None)
        if found and file_dir not in (None, ""):
            baseline_path = Path(str(file_dir)).expanduser()
            if not baseline_path.is_absolute():
                baseline_path = config._PROJECT_ROOT / baseline_path
        elif os.environ.get(config.DEFAULT_DATA_DIR_ENV):
            baseline_path = Path(os.environ[config.DEFAULT_DATA_DIR_ENV]).expanduser()
            if not baseline_path.is_absolute():
                baseline_path = config._PROJECT_ROOT / baseline_path
        else:
            baseline_path = config.default_data_dir()
        try:
            if env_path.resolve() != baseline_path.resolve():
                return True
        except OSError:
            if env_path != baseline_path:
                return True
    return False


def restore_runtime_env_overrides(previous: Mapping[str, Optional[str]]) -> None:
    """Restore env vars mutated by CLI flag overrides so in-process callers stay isolated."""
    if not previous:
        return
    for key, old_val in previous.items():
        if old_val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old_val
    config.reload_config()


def check_legacy_migration_guard(data_dir: Path, db_path: Path) -> None:
    """Fail closed with LEGACY_MIGRATION_REQUIRED rather than silently opening an empty DB."""
    resolved_data_dir = Path(data_dir).expanduser().resolve()
    resolved_db_path = Path(db_path).expanduser().resolve()
    repo_root = Path(__file__).resolve().parents[2]
    default_mino_data = (Path.home() / ".mino" / "data").resolve()

    legacy_op_db = resolved_data_dir / "pm_operation_state.sqlite3"
    mino_op_db = resolved_data_dir / "mino_operation_state.sqlite3"

    if not resolved_db_path.exists():
        # 1. Same directory already has a legacy pm_operation_state.sqlite3
        if legacy_op_db.is_file():
            raise CliError(
                "LEGACY_MIGRATION_REQUIRED",
                f"target data directory {resolved_data_dir} lacks portfolio.sqlite3 but contains legacy pm_operation_state.sqlite3; "
                "run `mino admin migrate-legacy --preview` before opening a fresh database",
                exit_code=1,
                status="unavailable",
                details={
                    "target_data_dir": str(resolved_data_dir),
                    "expected_db_path": str(resolved_db_path),
                    "legacy_operation_db": str(legacy_op_db),
                    "recommended_command": "mino admin migrate-legacy --preview",
                },
            )
        # 2. Explicit MINO_LEGACY_DATA_DIR (or repo .data when targeting default ~/.mino/data) has an initialized legacy DB
        legacy_candidates: list[Path] = []
        env_legacy = os.environ.get("MINO_LEGACY_DATA_DIR")
        if env_legacy:
            legacy_candidates.append(Path(env_legacy).expanduser().resolve())
        elif resolved_data_dir == default_mino_data:
            legacy_candidates.append((repo_root / ".data").resolve())

        for legacy_dir in legacy_candidates:
            if legacy_dir != resolved_data_dir and (legacy_dir / "portfolio.sqlite3").is_file():
                raise CliError(
                    "LEGACY_MIGRATION_REQUIRED",
                    f"target Mino data directory {resolved_data_dir} is empty while initialized legacy data exists at {legacy_dir}; "
                    "run `mino admin migrate-legacy --preview` instead of opening an empty database",
                    exit_code=1,
                    status="unavailable",
                    details={
                        "target_data_dir": str(resolved_data_dir),
                        "legacy_data_dir": str(legacy_dir),
                        "legacy_db_path": str(legacy_dir / "portfolio.sqlite3"),
                        "recommended_command": "mino admin migrate-legacy --preview",
                    },
                )
    elif legacy_op_db.is_file() and not mino_op_db.is_file():
        raise CliError(
            "LEGACY_MIGRATION_REQUIRED",
            f"target data directory {resolved_data_dir} contains unmigrated pm_operation_state.sqlite3 "
            "without mino_operation_state.sqlite3; run `mino admin migrate-legacy --preview`",
            exit_code=1,
            status="unavailable",
            details={
                "target_data_dir": str(resolved_data_dir),
                "legacy_operation_db": str(legacy_op_db),
                "expected_operation_db": str(mino_op_db),
                "recommended_command": "mino admin migrate-legacy --preview",
            },
        )


def _peek_data_dir() -> Path:
    """Resolve configured data.dir without creating any directories on disk."""
    return config.peek_data_dir()


def create_portfolio_service(args: Any) -> PortfolioService:
    """Create a local PortfolioService bound to the configured storage."""
    _apply_env_and_cli_overrides(args)
    backend = config.get_storage_backend()
    if backend == "sqlite":
        db_path = config.get_sqlite_db_path()
        data_dir = _peek_data_dir()
        check_legacy_migration_guard(data_dir, db_path)
        try:
            storage = SqliteStorage(db_path=db_path, data_dir=data_dir)
        except RuntimeError as exc:
            raise CliError(
                "STORAGE_UNINITIALIZED",
                str(exc),
                exit_code=1,
                status="unavailable",
                retryable=False,
                details={"db_path": str(db_path), "data_dir": str(data_dir)},
            ) from exc
        return PortfolioService(storage=storage)
    return PortfolioService()


def _strip_code_prefix(code: str, message: str) -> str:
    prefix = f"{code}: "
    if message.startswith(prefix):
        return message[len(prefix):]
    return message


def map_exception(exc: BaseException) -> CliError:
    """Map domain, storage, and CLI exceptions into a stable CliError."""
    if isinstance(exc, CliError):
        return exc
    if isinstance(exc, config.ConfigEnvConflictError):
        return CliError(
            exc.code,
            str(exc),
            exit_code=2,
            retryable=False,
            details=exc.as_issue(),
        )
    if isinstance(exc, FormatConflictError):
        return CliError(exc.code, str(exc), exit_code=2, retryable=False)
    if isinstance(exc, IncidentCursorError):
        return CliError(
            exc.code,
            _strip_code_prefix(exc.code, str(exc)),
            exit_code=2,
            retryable=False,
        )
    if isinstance(exc, PortfolioServiceResponseError):
        status_code = exc.status_code
        err_code = exc.error_code
        err_msg = exc.error_message or str(exc)
        if err_code == "INVALID_CURSOR":
            return CliError("INVALID_CURSOR", err_msg, exit_code=2, retryable=False)
        if status_code in (400, 422):
            return CliError(err_code or "INVALID_ARGUMENTS", err_msg, exit_code=2, retryable=False)
        if status_code is not None and status_code >= 500:
            return CliError(
                err_code or "SERVICE_ERROR",
                err_msg,
                exit_code=1,
                retryable=True,
                status="unavailable",
            )
        return CliError(err_code or "SERVICE_ERROR", err_msg, exit_code=1, retryable=False)
    if isinstance(exc, LegacyMigrationRequiredError):
        return CliError(
            exc.code,
            _strip_code_prefix(exc.code, str(exc)),
            exit_code=1,
            retryable=False,
            status="unavailable",
            details=exc.details or None,
        )
    if isinstance(
        exc,
        (
            ManualHoldingError,
            BrokerPolicyError,
            AccountGroupError,
            CashFlowApiError,
            CashFlowEffectConflictError,
            PerformanceQueryError,
            SnapshotQueryError,
            LegacyMigrationError,
            FXConfirmationConflictError,
        ),
    ):
        status_code = int(getattr(exc, "status_code", 400))
        code = str(exc.code)
        retryable = status_code >= 500 or code in {
            "SNAPSHOT_PREVIEW_STALE",
            "EFFECT_APPLYING_IN_PROGRESS",
        }
        status = "unavailable" if status_code >= 500 else "error"
        return CliError(
            code,
            _strip_code_prefix(code, str(exc)),
            exit_code=1,
            retryable=retryable,
            status=status,
            details=getattr(exc, "details", None),
        )
    if isinstance(exc, NumericDomainError):
        code = str(exc.code)
        details = {"field": exc.field} if getattr(exc, "field", "") else None
        return CliError(
            code,
            _strip_code_prefix(code, str(exc)),
            exit_code=1,
            retryable=False,
            details=details,
        )
    if isinstance(exc, EffectApplyingProtectedError):
        code = str(getattr(exc, "code", "EFFECT_APPLYING_IN_PROGRESS"))
        details = {
            k: v
            for k, v in {
                "effect_id": getattr(exc, "effect_id", None),
                "effect_kind": getattr(exc, "effect_kind", None),
                "record_id": getattr(exc, "record_id", None),
            }.items()
            if v is not None
        }
        return CliError(
            code,
            _strip_code_prefix(code, str(exc)),
            exit_code=1,
            retryable=True,
            details=details or None,
        )
    if isinstance(exc, HoldingMutationConflictError):
        text = str(exc)
        code = (
            "LOSSY_PRECISION_OVERWRITE"
            if "lossy float overwrite" in text.lower()
            else "HOLDING_MUTATION_CONFLICT"
        )
        return CliError(code, text, exit_code=1, retryable=False)
    if isinstance(exc, UnsupportedStorageOperationError):
        return CliError(
            "UNSUPPORTED_STORAGE_BACKEND",
            str(exc),
            exit_code=1,
            status="unavailable",
            retryable=False,
        )
    if isinstance(exc, StorageError):
        return CliError(
            "STORAGE_UNAVAILABLE",
            str(exc),
            exit_code=1,
            status="unavailable",
            retryable=True,
        )
    if isinstance(exc, FileNotFoundError):
        return CliError(
            "FILE_NOT_FOUND",
            str(exc),
            exit_code=2,
            retryable=False,
        )
    if isinstance(exc, ValueError):
        return CliError(
            "INVALID_REQUEST",
            str(exc),
            exit_code=1,
            retryable=False,
        )
    return CliError(
        "INTERNAL_ERROR",
        str(exc) or exc.__class__.__name__,
        exit_code=1,
        retryable=False,
    )
