"""Independent personal background lifecycle management for Mino API and Web services.

Each service (API `scripts/serve.py` and Web `scripts/serve_web.py`) can be started,
stopped, restarted, and inspected independently:
- Detached via `start_new_session=True`, `stdin=DEVNULL`, `close_fds=True` so both
  survive closing the launching terminal (`SIGHUP`-immune) and require manual start
  after host reboot (no system service registration).
- Logs reside in `~/.mino/logs/` (`MINO_LOGS_DIR` overrideable); PID metadata (`0600`)
  is isolated per instance fingerprint (`logs/api-<id>.pid`, `<web.state_dir>/web-<id>.pid`)
  and never pollutes `data/`.
- Anchors all relative CLI/environment config & path overrides against caller CWD before
  preflight and child spawn (`cwd=REPO_ROOT`) so preflight, child, metadata, and reboot
  commands always resolve identically.
- Enforces full multi-endpoint loopback validation for personal API (never allows
  `--allow-remote`), verifies SQLite 3-DB readiness read-only before starting personal
  SQLite API/Web, refuses to stop or replace foreign processes occupying any listen port,
  verifies complete PID identity via `(service, instance_id, lstart, config_file, exact argv)`,
  verifies endpoint agreement before reusing a running process, checks auth readiness &
  permissions read-only, and checks 3-DB `/internal/web/v2/ledger-identity` consistency.
"""
from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator, Mapping
from urllib.parse import urlsplit

from src import config
from src.service.bind import is_loopback_host, validate_bind_host
from src.web.auth import inspect_auth_store
from src.web.config import (
    detect_ambiguous_managed_web_state_dir,
    load_web_settings,
)
from src.web.write_client import (
    WriteClient,
    canonical_path_str,
    resolve_ledger_identity,
)


REPO_ROOT = Path(__file__).resolve().parents[2]

_ANCHORED_ENV_PATH_KEYS = (
    "MINO_CONFIG_FILE",
    "PORTFOLIO_CONFIG_FILE",
)


class LocalServiceError(RuntimeError):
    """Structured fail-closed error for local background service lifecycle actions."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None, exit_code: int = 1) -> None:
        self.code = code
        self.message = message
        self.details = details or {}
        self.exit_code = exit_code
        super().__init__(message)


def _anchor_path(raw: str | Path) -> Path:
    """Resolve user tilde and filesystem symlink/.. semantics, anchoring relative paths to caller CWD."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve(strict=False)


def _anchor_preserving_leaf(raw: str | Path) -> Path:
    """Anchor path resolving symlink/.. in parent components while preserving leaf symlink identity."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    if path.name and path.name not in (".", ".."):
        return path.parent.resolve(strict=False) / path.name
    return path.resolve(strict=False)


def _strip_host_brackets(host: str) -> str:
    clean = str(host or "").strip()
    if clean.startswith("[") and clean.endswith("]"):
        return clean[1:-1]
    return clean


def format_authority(host: str, port: int) -> str:
    """Format host:port safely for both IPv4/hostnames and IPv6 literals."""
    clean = _strip_host_brackets(host)
    if ":" in clean:
        return f"[{clean}]:{int(port)}"
    return f"{clean}:{int(port)}"


def _anchored_env_dict(source: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of env with relative config paths anchored to caller CWD preserving raw filename & symlink/.. semantics."""
    env = dict(source)
    for key in _ANCHORED_ENV_PATH_KEYS:
        val = env.get(key)
        if val not in (None, ""):
            env[key] = str(_anchor_preserving_leaf(val))
    return env


@contextmanager
def _with_anchored_env() -> Iterator[dict[str, str]]:
    """Temporarily anchor relative MINO_*/PM_* path env vars while evaluating config."""
    previous: dict[str, str | None] = {}
    anchored = _anchored_env_dict(os.environ)
    changed = False
    for key in _ANCHORED_ENV_PATH_KEYS:
        if anchored.get(key) != os.environ.get(key):
            previous[key] = os.environ.get(key)
            if key in anchored:
                os.environ[key] = anchored[key]
            changed = True
    try:
        config.reload_config()
        yield anchored
    finally:
        if changed:
            for key, old in previous.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old
            config.reload_config()


def _pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as exc:
        if exc.errno == errno.EPERM:
            return True
        return False
    stat_text = _ps_field(pid, "stat")
    if stat_text.startswith("Z"):
        return False
    return True


def _ps_field(pid: int, field: str) -> str:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", f"{field}="],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return ""
    return (result.stdout or "").strip()


def _process_command(pid: int) -> str:
    return _ps_field(pid, "command")


def _process_lstart(pid: int) -> str:
    return _ps_field(pid, "lstart")


def _tcp_port_listening(host: str, port: int, *, timeout: float = 0.25) -> bool:
    clean_host = _strip_host_brackets(host)
    try:
        with socket.create_connection((clean_host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _http_get_status(host: str, port: int, path: str, *, timeout: float = 0.8) -> tuple[int | None, bytes]:
    clean_host = _strip_host_brackets(host)
    authority = format_authority(clean_host, int(port))
    conn = http.client.HTTPConnection(clean_host, int(port), timeout=timeout)
    try:
        conn.connect()
        conn.sock.settimeout(timeout)
        conn.request("GET", path, headers={"Host": authority})
        resp = conn.getresponse()
        body = resp.read(65537)
        return int(resp.status), body
    except (OSError, http.client.HTTPException):
        return None, b""
    finally:
        conn.close()


def _api_health_ok(host: str, port: int, *, timeout: float = 0.8) -> bool:
    status, body = _http_get_status(host, port, "/health", timeout=timeout)
    if status != 200 or len(body) > 65536:
        return False
    try:
        payload = json.loads(body)
        return isinstance(payload, dict) and payload.get("success") is True and payload.get("status") == "ok"
    except ValueError:
        return False


def _web_login_ok(host: str, port: int, *, timeout: float = 0.8) -> bool:
    status, _ = _http_get_status(host, port, "/login", timeout=timeout)
    return status == 200


def compute_instance_id(*, config_file: Path, data_dir: Path, sqlite_db_path: Path) -> str:
    """Deterministic short instance fingerprint scoping PID files across multi-instance users."""
    raw = "|".join([
        canonical_path_str(config_file),
        canonical_path_str(data_dir),
        canonical_path_str(sqlite_db_path),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _read_pid_metadata(pid_file: Path) -> dict[str, Any] | None:
    try:
        raw = pid_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        payload = json.loads(raw)
        if isinstance(payload, dict) and payload.get("pid"):
            return payload
    except json.JSONDecodeError:
        pass
    try:
        return {"pid": int(raw)}
    except ValueError:
        return None


def _write_pid_metadata(pid_file: Path, payload: Mapping[str, Any]) -> None:
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(dict(payload), ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{pid_file.name}.", dir=pid_file.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, pid_file)
    finally:
        tmp_path.unlink(missing_ok=True)


def _command_tokens(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _argv_has_script(tokens: list[str], expected_script: Path) -> bool:
    script_str = str(expected_script)
    script_real = canonical_path_str(expected_script)
    for tok in tokens:
        if tok == script_str or tok == script_real:
            return True
        if "/" in tok:
            try:
                if canonical_path_str(tok) == script_real:
                    return True
            except OSError:
                pass
    return False


def _argv_option_value(tokens: list[str], flag: str) -> str | None:
    prefix = f"{flag}="
    found: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == flag and idx + 1 < len(tokens):
            found.append(tokens[idx + 1])
            idx += 2
            continue
        if tok.startswith(prefix):
            found.append(tok[len(prefix):])
        idx += 1
    if len(found) != 1:
        return None
    return found[0]


def _metadata_matches_endpoint(metadata: Mapping[str, Any] | None, host: str, port: int) -> bool:
    if not metadata:
        return False
    rec_host = metadata.get("host")
    rec_port = metadata.get("port")
    if rec_host in (None, "") or rec_port in (None, ""):
        return False
    try:
        return _strip_host_brackets(str(rec_host)) == _strip_host_brackets(host) and int(rec_port) == int(port)
    except (TypeError, ValueError):
        return False


def _command_matches_recorded_argv(actual_cmd: str, recorded_cmd: list[str]) -> bool:
    """Match ps command output against recorded argv list without splitting spaces inside paths."""
    expected_exact = " ".join(recorded_cmd)
    if actual_cmd == expected_exact:
        return True
    if len(recorded_cmd) >= 2:
        tail = " ".join(recorded_cmd[1:])
        exe_real = canonical_path_str(recorded_cmd[0])
        if actual_cmd == f"{exe_real} {tail}":
            return True
        if actual_cmd.endswith(f" {tail}"):
            actual_exe = actual_cmd[: -(len(tail) + 1)]
            if actual_exe and canonical_path_str(actual_exe) == exe_real:
                return True
    return False


def _command_matches_option_boundary(command: str, flag: str, value: str) -> bool:
    """Space-safe fallback check for legacy/synthetic metadata lacking recorded argv list."""
    pattern = rf"(?:^|\s){re.escape(flag)}(?:\s+|=){re.escape(value)}(?=\s--|\s*$)"
    return re.search(pattern, command) is not None


def _command_matches_script_boundary(command: str, expected_script: Path) -> bool:
    for candidate in {str(expected_script), canonical_path_str(expected_script)}:
        pattern = rf"(?:^|\s){re.escape(candidate)}(?=\s--|\s*$)"
        if re.search(pattern, command) is not None:
            return True
    return False


def metadata_matches_process(
    metadata: Mapping[str, Any] | None,
    *,
    expected_script: Path,
    expected_service: str | None = None,
    expected_instance_id: str | None = None,
    expected_config_file: Path | None = None,
    legacy_handover: bool = False,
) -> bool:
    """Verify PID liveness, start time (anti-recycling), exact argv/command, and full instance binding.

    New-format metadata (`legacy_handover=False`) requires complete identity fields
    (`pid`, `service`, `instance_id`, `process_lstart`, `host`, `port`, `config_file`)
    and preserves spaces in paths by comparing against recorded argv lists directly.
    Legacy handover (`legacy_handover=True`, restricted to `<data_dir>/mino-service.pid`)
    refuses to match bare/incomplete PID files lacking verifiable `host` + `port` + script proof.
    """
    if not metadata:
        return False
    try:
        pid = int(metadata["pid"])
    except (KeyError, TypeError, ValueError):
        return False
    if pid <= 0 or not _pid_running(pid):
        return False

    host = metadata.get("host")
    port = metadata.get("port")
    if host in (None, "") or port in (None, ""):
        return False
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        return False
    host_clean = _strip_host_brackets(str(host))
    if not host_clean or not (1 <= port_int <= 65535):
        return False

    command = _process_command(pid)
    if not command:
        return False

    recorded_cmd = metadata.get("command")
    has_recorded_argv = (
        isinstance(recorded_cmd, list)
        and len(recorded_cmd) >= 2
        and all(isinstance(tok, str) and tok != "" for tok in recorded_cmd)
    )
    if has_recorded_argv:
        if not _argv_has_script(recorded_cmd, expected_script):
            return False
        argv_host = _argv_option_value(recorded_cmd, "--host")
        argv_port = _argv_option_value(recorded_cmd, "--port")
        if argv_host is None or _strip_host_brackets(argv_host) != host_clean:
            return False
        if argv_port != str(port_int):
            return False
        if not _command_matches_recorded_argv(command, recorded_cmd):
            return False
    else:
        if not _command_matches_script_boundary(command, expected_script):
            return False
        if not _command_matches_option_boundary(command, "--host", host_clean):
            return False
        if not _command_matches_option_boundary(command, "--port", str(port_int)):
            return False

    if legacy_handover:
        recorded_lstart = metadata.get("process_lstart")
        if recorded_lstart:
            actual_lstart = _process_lstart(pid)
            if not actual_lstart or actual_lstart != str(recorded_lstart):
                return False
        recorded_instance = metadata.get("instance_id")
        if expected_instance_id is not None and recorded_instance is not None:
            if str(recorded_instance) != str(expected_instance_id):
                return False
        recorded_cfg = metadata.get("config_file")
        if expected_config_file is not None and recorded_cfg:
            if canonical_path_str(recorded_cfg) != canonical_path_str(expected_config_file):
                return False
        return True

    # Strict new-format identity checks: every identity field is mandatory.
    recorded_service = metadata.get("service")
    if not recorded_service:
        return False
    if expected_service is not None and str(recorded_service) != str(expected_service):
        return False

    recorded_instance = metadata.get("instance_id")
    if not recorded_instance:
        return False
    if expected_instance_id is not None and str(recorded_instance) != str(expected_instance_id):
        return False

    recorded_lstart = metadata.get("process_lstart")
    if not recorded_lstart:
        return False
    actual_lstart = _process_lstart(pid)
    if not actual_lstart or actual_lstart != str(recorded_lstart):
        return False

    recorded_cfg = metadata.get("config_file")
    if not recorded_cfg:
        return False
    if expected_config_file is not None:
        if canonical_path_str(recorded_cfg) != canonical_path_str(expected_config_file):
            return False

    if str(recorded_service) == "web":
        if has_recorded_argv:
            argv_cfg = _argv_option_value(recorded_cmd, "--config")
            if not argv_cfg or canonical_path_str(argv_cfg) != canonical_path_str(recorded_cfg):
                return False
        else:
            if not (
                _command_matches_option_boundary(command, "--config", str(recorded_cfg))
                or _command_matches_option_boundary(command, "--config", canonical_path_str(recorded_cfg))
            ):
                return False

    return True


def _inspect_sqlite_three_dbs_readonly(
    *,
    sqlite_db_path: Path,
    effects_db_path: Path,
    operation_state_db_path: Path,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Strictly read-only check that all 3 SQLite DBs are 3 distinct non-empty files with valid role schemas."""
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    from src.app.operation_state import OperationStateStore

    missing: list[str] = []
    unreadable: list[str] = []
    targets = (
        ("portfolio_db", sqlite_db_path),
        ("effects_db", effects_db_path),
        ("operation_db", operation_state_db_path),
    )
    inodes: dict[tuple[int, int], str] = {}
    canon_paths: dict[str, str] = {}
    for label, path in targets:
        if not os.path.lexists(path):
            missing.append(f"{label} ({path})")
            continue
        try:
            st = path.stat()
        except OSError as exc:
            unreadable.append(f"{label} stat failed: {exc}")
            continue
        if not stat.S_ISREG(st.st_mode):
            unreadable.append(f"{label} is not a regular file ({path})")
            continue
        if st.st_size <= 0:
            unreadable.append(f"{label} is empty (0 bytes): {path}")
            continue
        canon = canonical_path_str(path)
        if canon in canon_paths:
            unreadable.append(f"{label} duplicates {canon_paths[canon]} ({canon})")
            continue
        canon_paths[canon] = label
        inode_key = (st.st_dev, st.st_ino)
        if inode_key in inodes:
            unreadable.append(f"{label} shares the same underlying file as {inodes[inode_key]}")
            continue
        inodes[inode_key] = label

    if missing or unreadable:
        parts = []
        if missing:
            parts.append("缺少库文件: " + ", ".join(missing))
        if unreadable:
            parts.append("库校验失败: " + ", ".join(unreadable))
        return {
            "ready": False,
            "missing": missing,
            "unreadable": unreadable,
            "identity": None,
            "error": "; ".join(parts),
        }

    # 1. Validate portfolio_db role & integrity strictly read-only
    conn = None
    try:
        conn = sqlite3.connect(
            f"{sqlite_db_path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=3.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        qc = conn.execute("PRAGMA quick_check").fetchone()
        if not qc or str(qc[0]) != "ok":
            raise RuntimeError(f"portfolio_db quick_check failed: {qc}")
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        required_portfolio_tables = {"db_meta", "accounts", "holdings", "nav_history", "cash_flow"}
        absent_tables = sorted(required_portfolio_tables - tables)
        if absent_tables:
            raise RuntimeError(f"portfolio_db missing required tables: {', '.join(absent_tables)}")
        ver_row = conn.execute("SELECT value FROM db_meta WHERE key = 'schema_version'").fetchone()
        if ver_row is None or not str(ver_row["value"]).strip():
            raise RuntimeError("portfolio_db missing db_meta.schema_version")
    except Exception as exc:
        unreadable.append(f"portfolio_db role validation failed: {exc}")
    finally:
        if conn is not None:
            conn.close()

    # 2. Validate effects_db role & integrity strictly read-only via CashFlowEffectStore(read_only=True)
    try:
        CashFlowEffectStore(
            db_path=effects_db_path,
            data_dir=data_dir,
            read_only=True,
        )
    except Exception as exc:
        unreadable.append(f"effects_db role validation failed: {exc}")

    # 3. Validate operation_db role & integrity strictly read-only via OperationStateStore(read_only=True)._validate()
    try:
        op_store = OperationStateStore(
            db_path=operation_state_db_path,
            data_dir=data_dir,
            read_only=True,
        )
        op_store._validate()
    except Exception as exc:
        unreadable.append(f"operation_db role validation failed: {exc}")

    if unreadable:
        return {
            "ready": False,
            "missing": [],
            "unreadable": unreadable,
            "identity": None,
            "error": "三库角色/完整性只读校验失败: " + "; ".join(unreadable),
        }

    try:
        identity = resolve_ledger_identity(
            sqlite_db_path=sqlite_db_path,
            effects_db_path=effects_db_path,
            operation_state_db_path=operation_state_db_path,
            data_dir=data_dir,
        )
    except Exception as exc:
        return {
            "ready": False,
            "missing": [],
            "unreadable": [f"portfolio_db identity error: {exc}"],
            "identity": None,
            "error": str(exc),
        }

    return {
        "ready": True,
        "missing": [],
        "unreadable": [],
        "identity": identity,
        "error": None,
    }


def _inspect_feishu_operation_db_readonly(
    *,
    operation_state_db_path: Path,
    sqlite_db_path: Path,
    effects_db_path: Path,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only guard for Feishu mode so operation_state_store never aliases or pollutes another DB."""
    from src.app.operation_state import OperationStateStore

    op_canon = canonical_path_str(operation_state_db_path)
    for other_label, other_path in (("portfolio_db", sqlite_db_path), ("effects_db", effects_db_path)):
        if op_canon == canonical_path_str(other_path):
            return {
                "ready": False,
                "error": f"operation_db ({operation_state_db_path}) 与 {other_label} ({other_path}) 同路径，拒绝启动以防止污染主库或 effects 库",
            }
        if os.path.lexists(operation_state_db_path) and os.path.lexists(other_path):
            try:
                st_op = operation_state_db_path.stat()
                st_other = other_path.stat()
                if (st_op.st_dev, st_op.st_ino) == (st_other.st_dev, st_other.st_ino):
                    return {
                        "ready": False,
                        "error": f"operation_db 与 {other_label} 指向同一底层文件，拒绝启动以防止污染",
                    }
            except OSError:
                pass

    # Check dangling / symlinked operation_db leaf BEFORE checking non-existence or legacy migration.
    if os.path.lexists(operation_state_db_path) and os.path.islink(operation_state_db_path):
        return {
            "ready": False,
            "error": f"operation_db 不得为符号链接或悬空链接: {operation_state_db_path}",
        }

    # Check unmigrated legacy pm_operation_state.sqlite3 at the configured parent directory.
    try:
        OperationStateStore.assert_no_unmigrated_legacy_db(operation_state_db_path)
    except Exception as exc:
        return {"ready": False, "error": str(exc)}

    # Feishu mode does not require local DBs to exist beforehand; fresh creation is safe when non-aliasing and no legacy DB exists.
    if not os.path.lexists(operation_state_db_path):
        return {"ready": True, "error": None}

    try:
        st = operation_state_db_path.stat()
    except OSError as exc:
        return {"ready": False, "error": f"operation_db stat failed: {exc}"}
    if not stat.S_ISREG(st.st_mode):
        return {"ready": False, "error": f"operation_db is not a regular file: {operation_state_db_path}"}
    if st.st_size <= 0:
        return {"ready": False, "error": f"operation_db is an existing empty (0-byte) file: {operation_state_db_path}"}

    try:
        op_store = OperationStateStore(
            db_path=operation_state_db_path,
            data_dir=data_dir,
            read_only=True,
        )
        op_store._validate()
    except Exception as exc:
        return {
            "ready": False,
            "error": f"已存在的 operation_db 未通过角色/完整性只读校验（疑似误指向其他数据库或损坏）: {exc}",
        }
    return {"ready": True, "error": None}


def _resolve_api_three_db_paths(data_dir: Path) -> tuple[Path, Path, Path]:
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    from src.app.operation_state import OperationStateStore

    sqlite_db_path = _anchor_preserving_leaf(config.get_sqlite_db_path())
    effects_db_path = _anchor_preserving_leaf(CashFlowEffectStore.resolve_db_path())
    operation_state_db_path = _anchor_preserving_leaf(
        OperationStateStore.resolve_db_path_read_only(data_dir=data_dir)
    )
    return sqlite_db_path, effects_db_path, operation_state_db_path


def _resolve_api_context(
    *,
    host: str | None = None,
    port: int | None = None,
    url: str | None = None,
    pid_file_override: Path | None = None,
    log_file_override: Path | None = None,
) -> dict[str, Any]:
    with _with_anchored_env() as anchored_env:
        cfg_file = _anchor_preserving_leaf(config.get_config_file())
        data_dir = config.peek_data_dir().resolve(strict=False)
        sqlite_db_path, effects_db_path, operation_state_db_path = _resolve_api_three_db_paths(data_dir)
        logs_dir = config.peek_logs_dir().resolve(strict=False)
        storage_backend = config.get_storage_backend()

        if url:
            parsed = urlsplit(url.rstrip("/"))
            eff_host = _strip_host_brackets(parsed.hostname or config.get_service_host())
            eff_port = int(parsed.port or config.get_service_port())
            eff_url = f"http://{format_authority(eff_host, eff_port)}"
        else:
            eff_host = _strip_host_brackets(str(host or config.get_service_host()))
            eff_port = int(port if port is not None else config.get_service_port())
            eff_url = f"http://{format_authority(eff_host, eff_port)}"

    instance_id = compute_instance_id(
        config_file=cfg_file,
        data_dir=data_dir,
        sqlite_db_path=sqlite_db_path,
    )
    pid_file = _anchor_path(pid_file_override) if pid_file_override is not None else (logs_dir / f"api-{instance_id}.pid")
    log_file = _anchor_path(log_file_override) if log_file_override is not None else (logs_dir / "api.log")
    legacy_pid_file = data_dir / "mino-service.pid"

    return {
        "config_file": cfg_file,
        "data_dir": data_dir,
        "sqlite_db_path": sqlite_db_path,
        "effects_db_path": effects_db_path,
        "operation_state_db_path": operation_state_db_path,
        "logs_dir": logs_dir,
        "storage_backend": storage_backend,
        "instance_id": instance_id,
        "host": eff_host,
        "port": eff_port,
        "url": eff_url,
        "pid_file": pid_file,
        "log_file": log_file,
        "legacy_pid_file": legacy_pid_file,
        "script": REPO_ROOT / "scripts" / "serve.py",
        "anchored_env": anchored_env,
    }


def _validate_personal_api_endpoints(*, host: str, port: int, allow_remote: bool) -> list[tuple[str, int]]:
    """Validate primary + optional Lynx endpoints; personal mode strictly requires ALL endpoints loopback."""
    if allow_remote:
        raise LocalServiceError(
            "REMOTE_BIND_FORBIDDEN_IN_PERSONAL_MODE",
            "个人本机后台 API 禁止启用 --allow-remote / 非回环绑定；如需远程部署请使用受管部署入口（scripts/install_linux.py / scripts/serve.py）",
            exit_code=2,
        )

    from scripts.serve import resolve_listen_endpoints
    import argparse

    with _with_anchored_env():
        validate_bind_host(host, allow_remote=False)
        ns = argparse.Namespace(
            host=host,
            port=port,
            allow_remote=False,
            lynx_host=None,
            lynx_port=None,
        )
        endpoints = resolve_listen_endpoints(ns)

    non_loopback = [
        format_authority(ep_host, ep_port)
        for ep_host, ep_port in endpoints
        if not is_loopback_host(ep_host)
    ]
    if non_loopback:
        raise LocalServiceError(
            "NON_LOOPBACK_ENDPOINT_REJECTED",
            "个人本机 API 仅允许监听回环地址，但当前配置/环境变量启用了非回环监听端点: "
            + ", ".join(non_loopback)
            + "（请检查 service.lynx_api.enabled / MINO_LYNX_API_ENABLED 或使用受管部署入口）",
            details={"non_loopback_endpoints": non_loopback},
        )
    return endpoints


def _check_legacy_api_pid(ctx: Mapping[str, Any]) -> dict[str, Any] | None:
    legacy_file = Path(ctx["legacy_pid_file"])
    if legacy_file == Path(ctx["pid_file"]) or not legacy_file.exists():
        return None
    meta = _read_pid_metadata(legacy_file)
    if meta and metadata_matches_process(
        meta,
        expected_script=Path(ctx["script"]),
        expected_service="api",
        expected_config_file=Path(ctx["config_file"]),
        legacy_handover=True,
    ):
        return {
            "pid_file": str(legacy_file),
            "pid": int(meta["pid"]),
            "host": meta.get("host"),
            "port": meta.get("port"),
            "url": meta.get("url"),
        }
    return None


def _build_child_env(
    *,
    config_file: Path,
    data_dir: Path,
    sqlite_db_path: Path,
    effects_db_path: Path,
    operation_state_db_path: Path,
    logs_dir: Path,
    storage_backend: str | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = _anchored_env_dict(os.environ)
    env["MINO_CONFIG_FILE"] = str(_anchor_preserving_leaf(config_file))
    env.pop("PORTFOLIO_CONFIG_FILE", None)
    env["MINO_DATA_DIR"] = str(_anchor_path(data_dir))
    env.pop("PM_DATA_DIR", None)
    if storage_backend is not None:
        env["MINO_STORAGE_BACKEND"] = str(storage_backend)
        env.pop("PM_STORAGE_BACKEND", None)
    if storage_backend is None or storage_backend == "sqlite":
        env["MINO_SQLITE_DB_PATH"] = str(_anchor_preserving_leaf(sqlite_db_path))
        env.pop("PM_SQLITE_DB_PATH", None)
        env["MINO_CASH_FLOW_EFFECTS_DB_PATH"] = str(_anchor_preserving_leaf(effects_db_path))
        env.pop("PM_CASH_FLOW_EFFECTS_DB_PATH", None)
    env["MINO_OPERATION_STATE_DB_PATH"] = str(_anchor_preserving_leaf(operation_state_db_path))
    env.pop("PM_OPERATION_STATE_DB_PATH", None)
    env["MINO_LOGS_DIR"] = str(_anchor_path(logs_dir))
    if extra:
        env.update(extra)
    return env


def _reboot_env_prefixes(ctx: Mapping[str, Any], *, include_web_api_url: bool = False) -> list[str]:
    """Always explicitly bind effective backend/sub-DB/log/API paths so fresh-terminal replay cannot drift."""
    backend = str(ctx.get("storage_backend") or "sqlite")
    prefixes: list[str] = []
    if not include_web_api_url:
        prefixes.append(f"MINO_STORAGE_BACKEND={shlex.quote(backend)}")
    if include_web_api_url or backend == "sqlite":
        prefixes.append(f"MINO_CASH_FLOW_EFFECTS_DB_PATH={shlex.quote(str(ctx['effects_db_path']))}")
    prefixes.extend([
        f"MINO_OPERATION_STATE_DB_PATH={shlex.quote(str(ctx['operation_state_db_path']))}",
        f"MINO_LOGS_DIR={shlex.quote(str(ctx['logs_dir']))}",
    ])
    if include_web_api_url:
        settings = ctx.get("settings")
        api_base = getattr(settings, "api_base_url", None) if settings is not None else None
        if api_base:
            prefixes.append(f"MINO_WEB_API_BASE_URL={shlex.quote(str(api_base))}")
    return prefixes


def _api_reboot_command(ctx: Mapping[str, Any]) -> str:
    cli = str(REPO_ROOT / "mino")
    backend = str(ctx.get("storage_backend") or "sqlite")
    parts = [
        cli,
        "--config",
        str(ctx["config_file"]),
        "--data-dir",
        str(ctx["data_dir"]),
    ]
    if backend == "sqlite":
        parts.extend(["--db-path", str(ctx["sqlite_db_path"])])
    parts.extend([
        "admin",
        "service",
        "api",
        "start",
        "--host",
        str(ctx["host"]),
        "--port",
        str(ctx["port"]),
    ])
    env_prefixes = _reboot_env_prefixes(ctx)
    cmd_str = " ".join(shlex.quote(p) for p in parts)
    return " ".join(env_prefixes) + " " + cmd_str


def api_status(
    *,
    host: str | None = None,
    port: int | None = None,
    url: str | None = None,
    pid_file_override: Path | None = None,
    log_file_override: Path | None = None,
) -> dict[str, Any]:
    ctx = _resolve_api_context(
        host=host,
        port=port,
        url=url,
        pid_file_override=pid_file_override,
        log_file_override=log_file_override,
    )
    meta = _read_pid_metadata(ctx["pid_file"])
    pid = int(meta["pid"]) if meta and str(meta.get("pid", "")).isdigit() else None
    process_alive = metadata_matches_process(
        meta,
        expected_script=ctx["script"],
        expected_service="api",
        expected_instance_id=ctx["instance_id"],
        expected_config_file=ctx["config_file"],
    )
    endpoint_matches = _metadata_matches_endpoint(meta, ctx["host"], ctx["port"])
    running_on_requested = bool(process_alive and endpoint_matches)
    running_elsewhere = bool(process_alive and not endpoint_matches)

    healthy = _api_health_ok(ctx["host"], ctx["port"])
    legacy = _check_legacy_api_pid(ctx)
    ledger_identity = None
    if healthy:
        try:
            status_code, body = _http_get_status(ctx["host"], ctx["port"], "/internal/web/v2/ledger-identity")
            if status_code == 200 and len(body) <= 65536:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and parsed.get("success") is True:
                    ledger_identity = parsed
        except Exception:
            ledger_identity = None

    if running_on_requested and healthy:
        status_label = "running"
        success = True
    elif running_elsewhere:
        status_label = "running_on_different_endpoint"
        success = False
    elif healthy:
        status_label = "external_or_unmanaged"
        success = True
    else:
        status_label = "stopped"
        success = False

    payload: dict[str, Any] = {
        "success": success,
        "service": "api",
        "status": status_label,
        "running": running_on_requested,
        "healthy": bool(healthy),
        "pid": pid if running_on_requested else None,
        "recorded_pid": pid,
        "url": ctx["url"],
        "host": ctx["host"],
        "port": ctx["port"],
        "instance_id": ctx["instance_id"],
        "config_file": str(ctx["config_file"]),
        "data_dir": str(ctx["data_dir"]),
        "sqlite_db_path": str(ctx["sqlite_db_path"]),
        "effects_db_path": str(ctx["effects_db_path"]),
        "operation_state_db_path": str(ctx["operation_state_db_path"]),
        "pid_file": str(ctx["pid_file"]),
        "log_file": str(ctx["log_file"]),
        "legacy_pid_detected": legacy,
        "ledger_identity": ledger_identity,
        "management_mode": "manual_background",
        "reboot_start_command": _api_reboot_command(ctx),
    }
    if running_elsewhere and meta is not None:
        payload["running_pid"] = pid
        payload["running_endpoint"] = format_authority(str(meta["host"]), int(meta["port"]))
    return payload


def api_start(
    *,
    host: str | None = None,
    port: int | None = None,
    url: str | None = None,
    wait: float = 10.0,
    allow_remote: bool = False,
    pid_file_override: Path | None = None,
    log_file_override: Path | None = None,
) -> dict[str, Any]:
    ctx = _resolve_api_context(
        host=host,
        port=port,
        url=url,
        pid_file_override=pid_file_override,
        log_file_override=log_file_override,
    )
    endpoints = _validate_personal_api_endpoints(
        host=ctx["host"],
        port=ctx["port"],
        allow_remote=allow_remote,
    )

    if ctx["storage_backend"] == "sqlite":
        tri = _inspect_sqlite_three_dbs_readonly(
            sqlite_db_path=ctx["sqlite_db_path"],
            effects_db_path=ctx["effects_db_path"],
            operation_state_db_path=ctx["operation_state_db_path"],
            data_dir=ctx["data_dir"],
        )
        if not tri["ready"]:
            raise LocalServiceError(
                "LEDGER_NOT_INITIALIZED",
                f"SQLite 三库尚未完整初始化，个人 API 拒绝启动以避免残缺自动建库（{tri['error']}）；"
                "请先执行 `mino admin storage init --backend sqlite --cutover-date <YYYY-MM-DD> --confirm`",
                details={
                    "sqlite_db_path": str(ctx["sqlite_db_path"]),
                    "effects_db_path": str(ctx["effects_db_path"]),
                    "operation_state_db_path": str(ctx["operation_state_db_path"]),
                    "missing": tri["missing"],
                    "unreadable": tri["unreadable"],
                },
            )
    else:
        op_guard = _inspect_feishu_operation_db_readonly(
            operation_state_db_path=ctx["operation_state_db_path"],
            sqlite_db_path=ctx["sqlite_db_path"],
            effects_db_path=ctx["effects_db_path"],
            data_dir=ctx["data_dir"],
        )
        if not op_guard["ready"]:
            raise LocalServiceError(
                "OPERATION_DB_ROLE_CONFLICT",
                f"个人 API 启动前检查失败（{op_guard['error']}）",
                details={
                    "storage_backend": ctx["storage_backend"],
                    "operation_state_db_path": str(ctx["operation_state_db_path"]),
                    "sqlite_db_path": str(ctx["sqlite_db_path"]),
                    "effects_db_path": str(ctx["effects_db_path"]),
                },
            )

    pid_file: Path = ctx["pid_file"]
    meta = _read_pid_metadata(pid_file)
    if meta and metadata_matches_process(
        meta,
        expected_script=ctx["script"],
        expected_service="api",
        expected_instance_id=ctx["instance_id"],
        expected_config_file=ctx["config_file"],
    ):
        if not _metadata_matches_endpoint(meta, ctx["host"], ctx["port"]):
            running_ep = format_authority(str(meta["host"]), int(meta["port"]))
            req_ep = format_authority(ctx["host"], ctx["port"])
            raise LocalServiceError(
                "INSTANCE_ENDPOINT_CONFLICT",
                f"当前实例的 API 进程已在 {running_ep} 运行 (pid={meta.get('pid')})，与请求地址 {req_ep} 不一致；"
                "拒绝复用其他端口服务，请先停止原实例或改用原端口",
                details={
                    "pid": meta.get("pid"),
                    "running_endpoint": running_ep,
                    "requested_endpoint": req_ep,
                },
            )
        if _api_health_ok(ctx["host"], ctx["port"]):
            st = api_status(
                host=ctx["host"],
                port=ctx["port"],
                pid_file_override=pid_file_override,
                log_file_override=log_file_override,
            )
            st["status"] = "already_running"
            st["endpoints"] = [format_authority(h, p) for h, p in endpoints]
            return st
        raise LocalServiceError(
            "PROCESS_UNHEALTHY",
            f"实例 API 进程正在运行但健康检查未通过 (pid={meta.get('pid')})；请检查日志 {ctx['log_file']}",
            details={"pid": meta.get("pid"), "log_file": str(ctx["log_file"])},
        )

    if meta is not None:
        # Clean only stale or mismatched PID file without touching any running process.
        pid_file.unlink(missing_ok=True)

    legacy = _check_legacy_api_pid(ctx)
    if legacy is not None:
        raise LocalServiceError(
            "LEGACY_SERVICE_RUNNING",
            f"检测到旧版 API 进程仍在运行 (pid={legacy['pid']}, pid_file={legacy['pid_file']})；"
            "请先执行 `python scripts/service.py stop` 完成交接后再启动",
            details={"legacy": legacy},
        )

    for ep_host, ep_port in endpoints:
        if _tcp_port_listening(ep_host, ep_port):
            ep_label = format_authority(ep_host, ep_port)
            raise LocalServiceError(
                "PORT_IN_USE",
                f"端口 {ep_label} 已被其他实例或进程占用，拒绝停止或替换它",
                details={"host": ep_host, "port": ep_port, "endpoint": ep_label},
            )

    command = [
        sys.executable,
        str(ctx["script"]),
        "--host",
        ctx["host"],
        "--port",
        str(ctx["port"]),
    ]

    log_file: Path = ctx["log_file"]
    log_file.parent.mkdir(parents=True, exist_ok=True)
    child_env = _build_child_env(
        config_file=ctx["config_file"],
        data_dir=ctx["data_dir"],
        sqlite_db_path=ctx["sqlite_db_path"],
        effects_db_path=ctx["effects_db_path"],
        operation_state_db_path=ctx["operation_state_db_path"],
        logs_dir=ctx["logs_dir"],
        storage_backend=ctx["storage_backend"],
    )

    with log_file.open("ab") as log_handle:
        process = subprocess.Popen(
            command,
            cwd=str(REPO_ROOT),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    lstart = _process_lstart(process.pid)
    _write_pid_metadata(
        pid_file,
        {
            "pid": process.pid,
            "service": "api",
            "instance_id": ctx["instance_id"],
            "process_lstart": lstart,
            "host": ctx["host"],
            "port": ctx["port"],
            "url": ctx["url"],
            "config_file": canonical_path_str(ctx["config_file"]),
            "data_dir": canonical_path_str(ctx["data_dir"]),
            "sqlite_db_path": canonical_path_str(ctx["sqlite_db_path"]),
            "effects_db_path": canonical_path_str(ctx["effects_db_path"]),
            "operation_state_db_path": canonical_path_str(ctx["operation_state_db_path"]),
            "cwd": str(REPO_ROOT),
            "command": command,
            "started_at": time.time(),
        },
    )

    deadline = time.time() + max(0.5, float(wait))
    while time.time() < deadline:
        if _api_health_ok(ctx["host"], ctx["port"]):
            st = api_status(
                host=ctx["host"],
                port=ctx["port"],
                pid_file_override=pid_file_override,
                log_file_override=log_file_override,
            )
            st["status"] = "started"
            st["endpoints"] = [format_authority(h, p) for h, p in endpoints]
            return st
        if process.poll() is not None:
            pid_file.unlink(missing_ok=True)
            raise LocalServiceError(
                "SERVICE_START_FAILED",
                f"API 进程在启动阶段退出 (exit={process.returncode})；请查看日志 {log_file}",
                details={"log_file": str(log_file), "exit_code": process.returncode},
            )
        time.sleep(0.15)

    raise LocalServiceError(
        "SERVICE_HEALTH_TIMEOUT",
        f"API 进程在 {wait:g}s 内未通过健康检查；请查看日志 {log_file}",
        details={"pid": process.pid, "log_file": str(log_file)},
    )


def api_stop(
    *,
    host: str | None = None,
    port: int | None = None,
    url: str | None = None,
    pid_file_override: Path | None = None,
    log_file_override: Path | None = None,
    allow_legacy_fallback: bool = False,
) -> dict[str, Any]:
    ctx = _resolve_api_context(
        host=host,
        port=port,
        url=url,
        pid_file_override=pid_file_override,
        log_file_override=log_file_override,
    )
    pid_file: Path = ctx["pid_file"]
    meta = _read_pid_metadata(pid_file)
    legacy_mode = False

    if meta is None and allow_legacy_fallback:
        legacy_file: Path = ctx["legacy_pid_file"]
        legacy_meta = _read_pid_metadata(legacy_file)
        if legacy_meta is not None:
            pid_file = legacy_file
            meta = legacy_meta
            legacy_mode = True

    if not meta:
        return {
            "success": True,
            "service": "api",
            "status": "not_running",
            "pid_file": str(pid_file),
            "stopped": False,
        }

    pid = int(meta["pid"])
    if not _pid_running(pid):
        pid_file.unlink(missing_ok=True)
        return {
            "success": True,
            "service": "api",
            "status": "removed_stale_pid",
            "pid": pid,
            "pid_file": str(pid_file),
            "stopped": False,
        }

    if not metadata_matches_process(
        meta,
        expected_script=ctx["script"],
        expected_service="api",
        expected_instance_id=None if legacy_mode else ctx["instance_id"],
        expected_config_file=ctx["config_file"],
        legacy_handover=legacy_mode,
    ):
        pid_file.unlink(missing_ok=True)
        raise LocalServiceError(
            "PID_IDENTITY_MISMATCH",
            f"PID 文件中的进程身份与当前实例不匹配或信息不完整 (pid={pid})，已拒绝终止该进程并移除无效 PID 文件",
            details={"pid": pid, "pid_file": str(pid_file)},
        )

    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if not _pid_running(pid):
            pid_file.unlink(missing_ok=True)
            return {
                "success": True,
                "service": "api",
                "status": "stopped",
                "pid": pid,
                "pid_file": str(pid_file),
                "stopped": True,
            }
        time.sleep(0.15)

    raise LocalServiceError(
        "SERVICE_STOP_TIMEOUT",
        f"发送 SIGTERM 后 API 进程未在 5s 内退出 (pid={pid})",
        details={"pid": pid, "pid_file": str(pid_file)},
    )


def api_restart(
    *,
    host: str | None = None,
    port: int | None = None,
    url: str | None = None,
    wait: float = 10.0,
    allow_remote: bool = False,
    pid_file_override: Path | None = None,
    log_file_override: Path | None = None,
) -> dict[str, Any]:
    if allow_remote:
        raise LocalServiceError(
            "REMOTE_BIND_FORBIDDEN_IN_PERSONAL_MODE",
            "个人本机后台 API 禁止启用 --allow-remote / 非回环绑定；如需远程部署请使用受管部署入口（scripts/install_linux.py / scripts/serve.py）",
            exit_code=2,
        )
    api_stop(
        host=host,
        port=port,
        url=url,
        pid_file_override=pid_file_override,
        log_file_override=log_file_override,
    )
    return api_start(
        host=host,
        port=port,
        url=url,
        wait=wait,
        allow_remote=False,
        pid_file_override=pid_file_override,
        log_file_override=log_file_override,
    )


def _resolve_web_context(
    *,
    config_path: Path | None = None,
    host: str | None = None,
    port: int | None = None,
    state_dir: str | Path | None = None,
    check_account: str | None = None,
) -> dict[str, Any]:
    with _with_anchored_env() as anchored_env:
        env = dict(anchored_env)
        anchored_cfg_arg: Path | None = None
        if config_path is not None:
            anchored_cfg_arg = _anchor_preserving_leaf(config_path)
            env["MINO_CONFIG_FILE"] = str(anchored_cfg_arg)
            env.pop("PORTFOLIO_CONFIG_FILE", None)
        if host is not None:
            env["MINO_WEB_LISTEN_HOST"] = _strip_host_brackets(str(host))
            env.pop("PM_WEB_LISTEN_HOST", None)
        if port is not None:
            env["MINO_WEB_PORT"] = str(port)
            env.pop("PM_WEB_PORT", None)
        if state_dir is not None:
            env["MINO_WEB_STATE_DIR"] = str(Path(state_dir).expanduser())
            env.pop("PM_WEB_STATE_DIR", None)

        ambiguous = detect_ambiguous_managed_web_state_dir(
            anchored_cfg_arg,
            environ=env,
            repo_root=REPO_ROOT,
        )
        if ambiguous is not None:
            raise LocalServiceError(
                "AMBIGUOUS_MANAGED_STATE_DIR",
                f"检测到已存在的受管认证库 {ambiguous['legacy_auth_db_path']}，但当前未显式指定 Web 状态目录；"
                "请显式传入 --state-dir 或配置 MINO_WEB_STATE_DIR / web.state_dir 以避免误建第二份认证库",
                details=ambiguous,
            )

        settings = load_web_settings(anchored_cfg_arg, environ=env, repo_root=REPO_ROOT)
        cfg_file = anchored_cfg_arg if anchored_cfg_arg is not None else _anchor_preserving_leaf(config.get_config_file())
        logs_dir = config.peek_logs_dir().resolve(strict=False)

    data_dir = settings.data_dir.resolve(strict=False)
    sqlite_db_path = _anchor_preserving_leaf(settings.sqlite_db_path)
    effects_db_path = _anchor_preserving_leaf(settings.effects_db_path)
    operation_state_db_path = _anchor_preserving_leaf(settings.operation_state_db_path)
    resolved_state_dir = _anchor_preserving_leaf(settings.state_dir)

    instance_id = compute_instance_id(
        config_file=cfg_file,
        data_dir=data_dir,
        sqlite_db_path=sqlite_db_path,
    )
    pid_file = resolved_state_dir / f"web-{instance_id}.pid"
    log_file = logs_dir / "web.log"
    listen_host = _strip_host_brackets(settings.network.listen_host)
    listen_port = int(settings.port)
    login_url = f"http://{format_authority(listen_host, listen_port)}/login"

    visibility_warnings: list[str] = []
    if not settings.visible_accounts:
        visibility_warnings.append("web.visible_accounts 当前为空，登录后将看不到任何投资组合（未自动修改配置）")
    elif check_account and check_account not in settings.visible_accounts:
        visibility_warnings.append(
            f"目标组合 '{check_account}' 不在 web.visible_accounts ({list(settings.visible_accounts)}) 中（未自动修改配置）"
        )

    return {
        "settings": settings,
        "config_file": cfg_file,
        "data_dir": data_dir,
        "sqlite_db_path": sqlite_db_path,
        "effects_db_path": effects_db_path,
        "operation_state_db_path": operation_state_db_path,
        "state_dir": resolved_state_dir,
        "logs_dir": logs_dir,
        "instance_id": instance_id,
        "host": listen_host,
        "port": listen_port,
        "login_url": login_url,
        "pid_file": pid_file,
        "log_file": log_file,
        "script": REPO_ROOT / "scripts" / "serve_web.py",
        "visibility_warnings": visibility_warnings,
        "check_account": check_account,
    }


def _inspect_web_api_binding(ctx: Mapping[str, Any]) -> dict[str, Any]:
    settings = ctx["settings"]
    tri = _inspect_sqlite_three_dbs_readonly(
        sqlite_db_path=ctx["sqlite_db_path"],
        effects_db_path=ctx["effects_db_path"],
        operation_state_db_path=ctx["operation_state_db_path"],
        data_dir=ctx["data_dir"],
    )
    expected_identity = tri["identity"]
    ledger_error = tri["error"]

    api_url = urlsplit(settings.api_base_url)
    api_host = _strip_host_brackets(api_url.hostname or "127.0.0.1")
    api_port = int(api_url.port or 8765)

    writer = WriteClient(
        settings.api_base_url,
        settings.port,
        sqlite_db_path=ctx["sqlite_db_path"],
        effects_db_path=ctx["effects_db_path"],
        operation_state_db_path=ctx["operation_state_db_path"],
    )
    remote_identity = writer.fetch_ledger_identity(timeout=1.0)
    if remote_identity is not None and expected_identity is not None:
        same = remote_identity.get("ledger_fingerprint") == expected_identity["ledger_fingerprint"]
        return {
            "ledger_ready": True,
            "ledger_error": None,
            "expected_identity": expected_identity,
            "api_available": True,
            "api_status": "ready" if same else "ledger_mismatch",
            "api_same_ledger": bool(same),
            "write_capable": bool(same),
            "remote_identity": remote_identity,
            "warning": None if same else "本机 API 与 Web 指向不同账本（三库指纹不匹配）",
        }
    if _tcp_port_listening(api_host, api_port):
        return {
            "ledger_ready": bool(tri["ready"]),
            "ledger_error": ledger_error,
            "expected_identity": expected_identity,
            "api_available": True,
            "api_status": "unverified_or_legacy",
            "api_same_ledger": False,
            "write_capable": False,
            "remote_identity": None,
            "warning": "API 端口正在监听但不支持 /internal/web/v2 账本身份核验（可能为旧版 API 或其他服务），网站保存能力已拒写保护，只读不受影响",
        }
    return {
        "ledger_ready": bool(tri["ready"]),
        "ledger_error": ledger_error,
        "expected_identity": expected_identity,
        "api_available": False,
        "api_status": "unavailable",
        "api_same_ledger": None,
        "write_capable": False,
        "remote_identity": None,
        "warning": "本机 API 未启动，网站保存能力暂未就绪；只读页面不受影响",
    }


def _web_reboot_command(ctx: Mapping[str, Any]) -> str:
    cli = str(REPO_ROOT / "mino")
    parts = [
        cli,
        "--config",
        str(ctx["config_file"]),
        "--data-dir",
        str(ctx["data_dir"]),
        "--db-path",
        str(ctx["sqlite_db_path"]),
        "admin",
        "service",
        "web",
        "start",
        "--host",
        str(ctx["host"]),
        "--port",
        str(ctx["port"]),
        "--state-dir",
        str(ctx["state_dir"]),
    ]
    env_prefixes = _reboot_env_prefixes(ctx, include_web_api_url=True)
    cmd_str = " ".join(shlex.quote(p) for p in parts)
    return " ".join(env_prefixes) + " " + cmd_str


def web_status(
    *,
    config_path: Path | None = None,
    host: str | None = None,
    port: int | None = None,
    state_dir: str | Path | None = None,
    check_account: str | None = None,
) -> dict[str, Any]:
    ctx = _resolve_web_context(
        config_path=config_path,
        host=host,
        port=port,
        state_dir=state_dir,
        check_account=check_account,
    )
    settings = ctx["settings"]
    auth_info = inspect_auth_store(settings.auth_db_path)
    api_binding = _inspect_web_api_binding(ctx)
    meta = _read_pid_metadata(ctx["pid_file"])
    pid = int(meta["pid"]) if meta and str(meta.get("pid", "")).isdigit() else None
    process_alive = metadata_matches_process(
        meta,
        expected_script=ctx["script"],
        expected_service="web",
        expected_instance_id=ctx["instance_id"],
        expected_config_file=ctx["config_file"],
    )
    endpoint_matches = _metadata_matches_endpoint(meta, ctx["host"], ctx["port"])
    running_on_requested = bool(process_alive and endpoint_matches)
    running_elsewhere = bool(process_alive and not endpoint_matches)

    login_ok = _web_login_ok(ctx["host"], ctx["port"])
    warnings = list(ctx["visibility_warnings"])
    if api_binding.get("warning"):
        warnings.append(str(api_binding["warning"]))

    if running_on_requested and login_ok:
        status_label = "running"
        success = True
    elif running_elsewhere:
        status_label = "running_on_different_endpoint"
        success = False
    elif login_ok:
        status_label = "external_or_unmanaged"
        success = True
    else:
        status_label = "stopped"
        success = False

    payload: dict[str, Any] = {
        "success": success,
        "service": "web",
        "status": status_label,
        "running": running_on_requested,
        "healthy": bool(login_ok),
        "pid": pid if running_on_requested else None,
        "recorded_pid": pid,
        "login_url": ctx["login_url"],
        "host": ctx["host"],
        "port": ctx["port"],
        "loopback_only": bool(settings.network.loopback_only),
        "instance_id": ctx["instance_id"],
        "config_file": str(ctx["config_file"]),
        "data_dir": str(ctx["data_dir"]),
        "sqlite_db_path": str(ctx["sqlite_db_path"]),
        "effects_db_path": str(ctx["effects_db_path"]),
        "operation_state_db_path": str(ctx["operation_state_db_path"]),
        "state_dir": str(ctx["state_dir"]),
        "auth_status": auth_info["status"],
        "auth_initialized": bool(auth_info["initialized"]),
        "visible_accounts": list(settings.visible_accounts),
        "default_account": settings.default_account,
        "api_base_url": settings.api_base_url,
        "api_status": api_binding["api_status"],
        "api_same_ledger": api_binding["api_same_ledger"],
        "write_capable": api_binding["write_capable"],
        "warnings": warnings,
        "pid_file": str(ctx["pid_file"]),
        "log_file": str(ctx["log_file"]),
        "management_mode": "manual_background",
        "reboot_start_command": _web_reboot_command(ctx),
    }
    if running_elsewhere and meta is not None:
        payload["running_pid"] = pid
        payload["running_endpoint"] = format_authority(str(meta["host"]), int(meta["port"]))
    return payload


def web_start(
    *,
    config_path: Path | None = None,
    host: str | None = None,
    port: int | None = None,
    state_dir: str | Path | None = None,
    check_account: str | None = None,
    wait: float = 10.0,
) -> dict[str, Any]:
    ctx = _resolve_web_context(
        config_path=config_path,
        host=host,
        port=port,
        state_dir=state_dir,
        check_account=check_account,
    )
    settings = ctx["settings"]
    if not settings.network.loopback_only:
        raise LocalServiceError(
            "NON_LOOPBACK_WEB_REJECTED",
            f"本机网站仅允许监听回环地址（当前 web.listen_host={settings.network.listen_host} / allowed_cidrs 非纯回环）",
            details={"listen_host": settings.network.listen_host},
        )

    api_binding = _inspect_web_api_binding(ctx)
    if not api_binding["ledger_ready"]:
        raise LocalServiceError(
            "LEDGER_UNAVAILABLE",
            f"SQLite 业务账本三库不可用或尚未完整初始化（{api_binding.get('ledger_error')}）；请先完成业务初始化，网站启动不会代建库",
            details={
                "sqlite_db_path": str(ctx["sqlite_db_path"]),
                "effects_db_path": str(ctx["effects_db_path"]),
                "operation_state_db_path": str(ctx["operation_state_db_path"]),
                "error": api_binding.get("ledger_error"),
            },
        )

    if api_binding["api_status"] == "ledger_mismatch":
        raise LocalServiceError(
            "LEDGER_MISMATCH",
            "本机正在运行的 API 与 Web 指向不同账本（主库 ID 或三库路径不一致），已停止启动 Web",
            details={
                "expected": api_binding.get("expected_identity"),
                "actual": api_binding.get("remote_identity"),
            },
        )

    auth_info = inspect_auth_store(settings.auth_db_path)
    if auth_info["status"] == "not_initialized":
        raise LocalServiceError(
            "AUTH_NOT_INITIALIZED",
            f"待本人设密：认证库尚未初始化 ({settings.auth_db_path})；"
            f"请本人在本机私密终端执行 `./mino admin auth init --state-dir {shlex.quote(str(ctx['state_dir']))}`",
            details={"auth_status": "not_initialized", "auth_db_path": str(settings.auth_db_path), "delivery_state": "待本人设密"},
        )
    if auth_info["status"] == "corrupted":
        raise LocalServiceError(
            "AUTH_STORE_CORRUPTED",
            f"认证库异常 ({auth_info.get('error')})；已停止启动且不重置现有认证文件 ({settings.auth_db_path})",
            details=auth_info,
        )
    if auth_info["status"] == "unsafe_permissions":
        raise LocalServiceError(
            "AUTH_PERMISSIONS_UNSAFE",
            f"认证文件权限不安全 ({auth_info.get('error')})；已停止启动且未修改现有认证文件",
            details=auth_info,
        )
    if auth_info["status"] != "ready":
        raise LocalServiceError(
            "AUTH_PATH_UNSAFE",
            f"认证路径校验失败 ({auth_info.get('error')})；已停止启动",
            details=auth_info,
        )

    pid_file: Path = ctx["pid_file"]
    meta = _read_pid_metadata(pid_file)
    if meta and metadata_matches_process(
        meta,
        expected_script=ctx["script"],
        expected_service="web",
        expected_instance_id=ctx["instance_id"],
        expected_config_file=ctx["config_file"],
    ):
        if not _metadata_matches_endpoint(meta, ctx["host"], ctx["port"]):
            running_ep = format_authority(str(meta["host"]), int(meta["port"]))
            req_ep = format_authority(ctx["host"], ctx["port"])
            raise LocalServiceError(
                "INSTANCE_ENDPOINT_CONFLICT",
                f"当前实例的 Web 进程已在 {running_ep} 运行 (pid={meta.get('pid')})，与请求地址 {req_ep} 不一致；"
                "拒绝交付其他端口站点，请先停止原实例或改用原端口",
                details={
                    "pid": meta.get("pid"),
                    "running_endpoint": running_ep,
                    "requested_endpoint": req_ep,
                },
            )
        if _web_login_ok(ctx["host"], ctx["port"]):
            st = web_status(
                config_path=config_path,
                host=host,
                port=port,
                state_dir=state_dir,
                check_account=check_account,
            )
            st["status"] = "already_running"
            return st
        raise LocalServiceError(
            "PROCESS_UNHEALTHY",
            f"实例 Web 进程正在运行但登录页探测失败 (pid={meta.get('pid')})；请查看日志 {ctx['log_file']}",
            details={"pid": meta.get("pid"), "log_file": str(ctx["log_file"])},
        )

    if meta is not None:
        pid_file.unlink(missing_ok=True)

    if _tcp_port_listening(ctx["host"], ctx["port"]):
        ep_label = format_authority(ctx["host"], ctx["port"])
        raise LocalServiceError(
            "PORT_IN_USE",
            f"端口 {ep_label} 已被其他实例或进程占用，拒绝停止或替换它",
            details={"host": ctx["host"], "port": ctx["port"], "endpoint": ep_label},
        )

    command = [
        sys.executable,
        str(ctx["script"]),
        "--config",
        str(ctx["config_file"]),
        "--host",
        ctx["host"],
        "--port",
        str(ctx["port"]),
    ]
    log_file: Path = ctx["log_file"]
    log_file.parent.mkdir(parents=True, exist_ok=True)

    child_env = _build_child_env(
        config_file=ctx["config_file"],
        data_dir=ctx["data_dir"],
        sqlite_db_path=ctx["sqlite_db_path"],
        effects_db_path=ctx["effects_db_path"],
        operation_state_db_path=ctx["operation_state_db_path"],
        logs_dir=ctx["logs_dir"],
        extra={
            "MINO_WEB_STATE_DIR": str(ctx["state_dir"]),
            "MINO_WEB_LISTEN_HOST": ctx["host"],
            "MINO_WEB_PORT": str(ctx["port"]),
            "MINO_WEB_API_BASE_URL": str(settings.api_base_url),
        },
    )
    child_env.pop("PM_WEB_STATE_DIR", None)
    child_env.pop("PM_WEB_LISTEN_HOST", None)
    child_env.pop("PM_WEB_PORT", None)
    child_env.pop("PM_WEB_API_BASE_URL", None)

    with log_file.open("ab") as log_handle:
        process = subprocess.Popen(
            command,
            cwd=str(REPO_ROOT),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    lstart = _process_lstart(process.pid)
    _write_pid_metadata(
        pid_file,
        {
            "pid": process.pid,
            "service": "web",
            "instance_id": ctx["instance_id"],
            "process_lstart": lstart,
            "host": ctx["host"],
            "port": ctx["port"],
            "login_url": ctx["login_url"],
            "config_file": canonical_path_str(ctx["config_file"]),
            "data_dir": canonical_path_str(ctx["data_dir"]),
            "sqlite_db_path": canonical_path_str(ctx["sqlite_db_path"]),
            "effects_db_path": canonical_path_str(ctx["effects_db_path"]),
            "operation_state_db_path": canonical_path_str(ctx["operation_state_db_path"]),
            "state_dir": canonical_path_str(ctx["state_dir"]),
            "cwd": str(REPO_ROOT),
            "command": command,
            "started_at": time.time(),
        },
    )

    deadline = time.time() + max(0.5, float(wait))
    while time.time() < deadline:
        if _web_login_ok(ctx["host"], ctx["port"]):
            st = web_status(
                config_path=config_path,
                host=host,
                port=port,
                state_dir=state_dir,
                check_account=check_account,
            )
            st["status"] = "started"
            return st
        if process.poll() is not None:
            pid_file.unlink(missing_ok=True)
            raise LocalServiceError(
                "SERVICE_START_FAILED",
                f"Web 进程在启动阶段退出 (exit={process.returncode})；请查看日志 {log_file}",
                details={"log_file": str(log_file), "exit_code": process.returncode},
            )
        time.sleep(0.15)

    raise LocalServiceError(
        "SERVICE_HEALTH_TIMEOUT",
        f"Web 登录页在 {wait:g}s 内未就绪；请查看日志 {log_file}",
        details={"pid": process.pid, "log_file": str(log_file)},
    )


def web_stop(
    *,
    config_path: Path | None = None,
    host: str | None = None,
    port: int | None = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    ctx = _resolve_web_context(
        config_path=config_path,
        host=host,
        port=port,
        state_dir=state_dir,
    )
    pid_file: Path = ctx["pid_file"]
    meta = _read_pid_metadata(pid_file)
    if not meta:
        return {
            "success": True,
            "service": "web",
            "status": "not_running",
            "pid_file": str(pid_file),
            "stopped": False,
        }

    pid = int(meta["pid"])
    if not _pid_running(pid):
        pid_file.unlink(missing_ok=True)
        return {
            "success": True,
            "service": "web",
            "status": "removed_stale_pid",
            "pid": pid,
            "pid_file": str(pid_file),
            "stopped": False,
        }

    if not metadata_matches_process(
        meta,
        expected_script=ctx["script"],
        expected_service="web",
        expected_instance_id=ctx["instance_id"],
        expected_config_file=ctx["config_file"],
    ):
        pid_file.unlink(missing_ok=True)
        raise LocalServiceError(
            "PID_IDENTITY_MISMATCH",
            f"Web PID 文件中的进程身份与当前实例不匹配或信息不完整 (pid={pid})，已拒绝终止该进程并移除无效 PID 文件",
            details={"pid": pid, "pid_file": str(pid_file)},
        )

    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if not _pid_running(pid):
            pid_file.unlink(missing_ok=True)
            return {
                "success": True,
                "service": "web",
                "status": "stopped",
                "pid": pid,
                "pid_file": str(pid_file),
                "stopped": True,
            }
        time.sleep(0.15)

    raise LocalServiceError(
        "SERVICE_STOP_TIMEOUT",
        f"发送 SIGTERM 后 Web 进程未在 5s 内退出 (pid={pid})",
        details={"pid": pid, "pid_file": str(pid_file)},
    )


def web_restart(
    *,
    config_path: Path | None = None,
    host: str | None = None,
    port: int | None = None,
    state_dir: str | Path | None = None,
    check_account: str | None = None,
    wait: float = 10.0,
) -> dict[str, Any]:
    web_stop(
        config_path=config_path,
        host=host,
        port=port,
        state_dir=state_dir,
    )
    return web_start(
        config_path=config_path,
        host=host,
        port=port,
        state_dir=state_dir,
        check_account=check_account,
        wait=wait,
    )
