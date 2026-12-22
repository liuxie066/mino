"""Previewable, idempotent, rollback-safe legacy PM -> Mino installation migration.

Hard safety invariants:
1. Default mode is read-only ``preview`` (zero filesystem writes).
2. NEVER deletes, renames, or mutates any source file.
3. Fail-closed concurrent-service guard: rejects ``--apply`` with
   ``LEGACY_SERVICE_ACTIVE`` if any legacy systemd unit (``portfolio-*.service/.timer``),
   macOS launchd agent/daemon (``com.liuxie.portfolio-management.*``), or legacy
   service lock/PID is active or enabled.
4. Atomic SQLite backup via ``sqlite3.Connection.backup()`` (capturing WAL state
   cleanly) followed by ``PRAGMA quick_check``, row-count parity, and SHA-256
   verification.
5. Never copies, logs, or prints plaintext secrets found in legacy YAML configs.
6. Writes ``.mino-legacy-migration-receipt.json``; repeated ``--apply --confirm``
   is idempotent when target matches receipt; non-migration target files fail closed
   with ``TARGET_ALREADY_POPULATED``.
7. ``--rollback --confirm`` verifies every migrated target file's SHA-256 against
   the receipt before removing ONLY migration-created target files; any post-migration
   mutation fails closed with ``ROLLBACK_TARGET_MODIFIED``.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

import yaml

from src import config as pm_config
from src.maintenance import service_units


RECEIPT_FILENAME = ".mino-legacy-migration-receipt.json"
RECEIPT_VERSION = "1.0"

_PLAINTEXT_SECRET_KEY_FRAGMENTS = (
    "secret",
    "password",
    "token",
    "api_key",
    "signing_key",
)

_LEGACY_LAUNCHD_PREFIX = "com.liuxie.portfolio-management."
_LEGACY_SYSTEMD_PREFIX = "portfolio-"


class LegacyMigrationError(ValueError):
    """Structured error for legacy installation migration & rollback."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int = 400,
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.code = str(code)
        self.status_code = int(status_code)
        self.details = dict(details or {})
        super().__init__(f"{self.code}: {message}")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_secret_key(dotted_key: str) -> bool:
    if dotted_key in pm_config.SECRET_KEYS:
        return True
    leaf = dotted_key.rsplit(".", 1)[-1].lower()
    return any(frag in leaf for frag in _PLAINTEXT_SECRET_KEY_FRAGMENTS)


def _find_plaintext_secret_keys(node: Any, prefix: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(node, Mapping):
        for k, v in node.items():
            key_str = str(k)
            dotted = f"{prefix}.{key_str}" if prefix else key_str
            if _is_secret_key(dotted):
                if v not in (None, "", [], {}):
                    found.append(dotted)
            elif isinstance(v, Mapping):
                found.extend(_find_plaintext_secret_keys(v, dotted))
    return sorted(set(found))


def _strip_secret_keys(node: Any, prefix: str = "") -> Any:
    if not isinstance(node, Mapping):
        return node
    cleaned: dict[str, Any] = {}
    for k, v in node.items():
        key_str = str(k)
        dotted = f"{prefix}.{key_str}" if prefix else key_str
        if _is_secret_key(dotted):
            continue
        if isinstance(v, Mapping):
            sub = _strip_secret_keys(v, dotted)
            if sub:
                cleaned[key_str] = sub
        else:
            cleaned[key_str] = v
    return cleaned


def _rewrite_config_paths(
    raw_cfg: Mapping[str, Any],
    *,
    source_data_dir: Path,
    target_data_dir: Path,
    source_web_state_dir: Path,
    target_web_state_dir: Path,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Rewrite legacy data/sqlite/effects/web paths in config without ever retaining secrets."""
    cleaned = _strip_secret_keys(raw_cfg)
    rewrites: list[dict[str, str]] = []

    def _set_nested(root: dict[str, Any], path_parts: tuple[str, ...], value: str) -> None:
        cur = root
        for part in path_parts[:-1]:
            nxt = cur.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cur[part] = nxt
            cur = nxt
        old = cur.get(path_parts[-1])
        cur[path_parts[-1]] = value
        rewrites.append({
            "key": ".".join(path_parts),
            "before": str(old) if old is not None else "",
            "after": value,
        })

    _set_nested(cleaned, ("data", "dir"), str(target_data_dir))
    _set_nested(cleaned, ("storage", "backend"), "sqlite")
    _set_nested(cleaned, ("storage", "sqlite", "path"), str(target_data_dir / "portfolio.sqlite3"))

    cf_cfg = cleaned.get("cash_flow")
    if isinstance(cf_cfg, dict) and isinstance(cf_cfg.get("effects"), dict):
        if cf_cfg["effects"].get("db_path"):
            _set_nested(
                cleaned,
                ("cash_flow", "effects", "db_path"),
                str(target_data_dir / "cash_flow_effects.sqlite3"),
            )

    web_cfg = cleaned.get("web")
    if isinstance(web_cfg, dict) and web_cfg.get("state_dir"):
        _set_nested(cleaned, ("web", "state_dir"), str(target_web_state_dir))

    # Also rewrite any remaining string value that literally begins with source_data_dir or source_web_state_dir
    src_data_prefix = str(source_data_dir)
    src_web_prefix = str(source_web_state_dir)

    def _walk_replace(node: Any, dotted: str = "") -> Any:
        if isinstance(node, dict):
            return {
                k: _walk_replace(v, f"{dotted}.{k}" if dotted else str(k))
                for k, v in node.items()
            }
        if isinstance(node, list):
            return [_walk_replace(item, dotted) for item in node]
        if isinstance(node, str):
            if node == src_data_prefix or node.startswith(src_data_prefix + os.sep):
                new_val = str(target_data_dir) + node[len(src_data_prefix):]
                if new_val != node:
                    rewrites.append({"key": dotted, "before": node, "after": new_val})
                return new_val
            if node == src_web_prefix or node.startswith(src_web_prefix + os.sep):
                new_val = str(target_web_state_dir) + node[len(src_web_prefix):]
                if new_val != node:
                    rewrites.append({"key": dotted, "before": node, "after": new_val})
                return new_val
        return node

    final_cfg = _walk_replace(cleaned)
    return final_cfg, rewrites


@contextmanager
def _open_sqlite_source_no_mutation(path: Path) -> Iterator[sqlite3.Connection]:
    """Open a SQLite source DB without mutating source DB/-wal/-shm bytes.

    - If neither ``-wal`` nor ``-shm`` exists beside ``path``, attempt a strict
      read-only URI open (``?mode=ro``). If SQLite refuses (e.g. WAL journal
      header with absent sidecars), fall back to a temporary staged copy.
    - If ``-wal`` or ``-shm`` exists, copy ``(db, -wal, -shm)`` into an isolated
      temporary directory and open the staged copy so WAL recovery/reads see
      every uncommitted checkpoint frame while leaving the source files 100%
      byte-identical.
    """
    wal_path = Path(f"{path}-wal")
    shm_path = Path(f"{path}-shm")
    has_sidecar = wal_path.exists() or shm_path.exists()

    if not has_sidecar:
        try:
            conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
            try:
                conn.execute("PRAGMA query_only = ON")
                # Trigger header/schema access to catch WAL-header-without-sidecar errors early
                conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            except sqlite3.OperationalError:
                conn.close()
                has_sidecar = True
            else:
                try:
                    yield conn
                finally:
                    conn.close()
                return
        except sqlite3.OperationalError:
            has_sidecar = True

    with tempfile.TemporaryDirectory(prefix="mino-mig-stage-") as stage_dir:
        staged_db = Path(stage_dir) / path.name
        shutil.copyfile(path, staged_db)
        if wal_path.exists():
            shutil.copyfile(wal_path, Path(f"{staged_db}-wal"))
        if shm_path.exists():
            shutil.copyfile(shm_path, Path(f"{staged_db}-shm"))
        conn = sqlite3.connect(str(staged_db), timeout=10)
        try:
            conn.execute("PRAGMA query_only = ON")
            yield conn
        finally:
            conn.close()


def _inspect_sqlite_readonly(path: Path) -> dict[str, Any]:
    """Read-only inspection of SQLite table counts and auth usernames without modifying source."""
    with _open_sqlite_source_no_mutation(path) as conn:
        conn.row_factory = sqlite3.Row
        qc_row = conn.execute("PRAGMA quick_check").fetchone()
        quick_check = str(qc_row[0]) if qc_row else "unknown"
        tables = [
            str(r["name"])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name ASC"
            ).fetchall()
        ]
        counts: dict[str, int] = {}
        for tbl in tables:
            quoted = '"' + tbl.replace('"', '""') + '"'
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {quoted}").fetchone()
            counts[tbl] = int(row["cnt"]) if row else 0
        usernames: Optional[list[str]] = None
        if "users" in counts:
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(users)").fetchall()
            }
            if "username" in cols:
                usernames = [
                    str(r["username"])
                    for r in conn.execute("SELECT username FROM users ORDER BY username ASC").fetchall()
                ]
        return {
            "quick_check": quick_check,
            "table_counts": counts,
            **({"usernames": usernames} if usernames is not None else {}),
        }


def _atomic_sqlite_backup(src: Path, dst: Path, *, mode: int = 0o600) -> dict[str, Any]:
    """Atomically copy SQLite DB via Connection.backup() (WAL-safe, zero source mutation) and verify."""
    src_sha_before = _sha256_file(src)
    src_info = _inspect_sqlite_readonly(src)
    if src_info["quick_check"] != "ok":
        raise LegacyMigrationError(
            f"source SQLite failed quick_check ({src_info['quick_check']}): {src}",
            code="MIGRATION_VERIFICATION_FAILED",
            status_code=409,
            details={"source": str(src), "quick_check": src_info["quick_check"]},
        )

    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=dst.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with _open_sqlite_source_no_mutation(src) as src_conn:
            dst_conn = sqlite3.connect(str(tmp_path), timeout=10)
            try:
                src_conn.backup(dst_conn)
                # Convert standalone copy out of WAL header mode so subsequent
                # `?mode=ro` readers/verifiers (e.g., verify_schema_readonly) never
                # need to create a `-shm` sidecar file.
                dst_conn.execute("PRAGMA journal_mode = DELETE")
                dst_conn.commit()
            finally:
                dst_conn.close()
                Path(f"{tmp_path}-wal").unlink(missing_ok=True)
                Path(f"{tmp_path}-shm").unlink(missing_ok=True)

        dst_info = _inspect_sqlite_readonly(tmp_path)
        if dst_info["quick_check"] != "ok":
            raise LegacyMigrationError(
                f"migrated SQLite failed quick_check ({dst_info['quick_check']}): {dst}",
                code="MIGRATION_VERIFICATION_FAILED",
                status_code=500,
                details={"target": str(dst), "quick_check": dst_info["quick_check"]},
            )
        if dst_info["table_counts"] != src_info["table_counts"]:
            raise LegacyMigrationError(
                f"migrated SQLite row-count mismatch for {dst.name}",
                code="MIGRATION_VERIFICATION_FAILED",
                status_code=500,
                details={
                    "source_counts": src_info["table_counts"],
                    "target_counts": dst_info["table_counts"],
                },
            )

        os.chmod(tmp_path, mode)
        with tmp_path.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp_path, dst)
        os.chmod(dst, mode)
        return {
            "source_sha256": src_sha_before,
            "target_sha256": _sha256_file(dst),
            "size_bytes": dst.stat().st_size,
            "table_counts": dst_info["table_counts"],
            **({"usernames": dst_info["usernames"]} if "usernames" in dst_info else {}),
        }
    except Exception:
        tmp_path.unlink(missing_ok=True)
        Path(f"{tmp_path}-wal").unlink(missing_ok=True)
        Path(f"{tmp_path}-shm").unlink(missing_ok=True)
        raise


def _atomic_copy_regular_file(src: Path, dst: Path, *, mode: int = 0o600) -> dict[str, Any]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=dst.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(src, tmp_path)
        os.chmod(tmp_path, mode)
        with tmp_path.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp_path, dst)
        os.chmod(dst, mode)
        src_hash = _sha256_file(src)
        dst_hash = _sha256_file(dst)
        if src_hash != dst_hash:
            raise LegacyMigrationError(
                f"SHA-256 verification failed after copying {src} -> {dst}",
                code="MIGRATION_VERIFICATION_FAILED",
                status_code=500,
            )
        return {
            "source_sha256": src_hash,
            "target_sha256": dst_hash,
            "size_bytes": dst.stat().st_size,
        }
    except Exception:
        tmp_path.unlink(missing_ok=True)
        Path(f"{tmp_path}-wal").unlink(missing_ok=True)
        Path(f"{tmp_path}-shm").unlink(missing_ok=True)
        raise


def _atomic_write_text(dst: Path, content: str, *, mode: int = 0o600) -> dict[str, Any]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=dst.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.chmod(tmp_path, mode)
        with tmp_path.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp_path, dst)
        os.chmod(dst, mode)
        return {
            "target_sha256": _sha256_file(dst),
            "size_bytes": dst.stat().st_size,
        }
    except Exception:
        tmp_path.unlink(missing_ok=True)
        Path(f"{tmp_path}-wal").unlink(missing_ok=True)
        Path(f"{tmp_path}-shm").unlink(missing_ok=True)
        raise


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def detect_active_legacy_services(
    *,
    source_data_dir: Path,
    systemd_dirs: Optional[Sequence[Path]] = None,
    launchd_dirs: Optional[Sequence[Path]] = None,
    lock_paths: Optional[Sequence[Path]] = None,
) -> list[dict[str, Any]]:
    """Detect active/enabled legacy systemd units, macOS launchd plists, or running PID/lock files.

    When explicit ``systemd_dirs`` / ``launchd_dirs`` / ``lock_paths`` are supplied
    (e.g., in isolated tests), only those locations are inspected (no host systemctl/launchctl calls).
    """
    isolated_scan = (
        systemd_dirs is not None
        or launchd_dirs is not None
        or lock_paths is not None
    )
    blockers: list[dict[str, Any]] = []

    # 1. Legacy systemd unit files
    sd_dirs = list(systemd_dirs) if systemd_dirs is not None else [
        Path("/etc/systemd/system"),
        Path.home() / ".config" / "systemd" / "user",
    ]
    seen_units: set[str] = set()
    for sd_dir in sd_dirs:
        if not sd_dir.is_dir():
            continue
        for entry in sorted(sd_dir.iterdir()):
            name = entry.name
            if not name.startswith(_LEGACY_SYSTEMD_PREFIX):
                continue
            if not (name.endswith(".service") or name.endswith(".timer")):
                continue
            if name in seen_units:
                continue
            seen_units.add(name)
            blockers.append({
                "kind": "systemd",
                "name": name,
                "path": str(entry),
                "state": "installed",
                "remediation": f"sudo systemctl disable --now {name}",
            })

    if not isolated_scan and shutil.which("systemctl"):
        all_units = service_units.LEGACY_ALL_UNITS
        for unit in all_units:
            if unit in seen_units:
                continue
            try:
                res = subprocess.run(
                    ["systemctl", "is-active", unit],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                state = res.stdout.strip()
                if state in {"active", "activating", "reloading"}:
                    seen_units.add(unit)
                    blockers.append({
                        "kind": "systemd",
                        "name": unit,
                        "path": None,
                        "state": state,
                        "remediation": f"sudo systemctl disable --now {unit}",
                    })
            except Exception:
                pass

    # 2. Legacy macOS launchd plists
    ld_dirs = list(launchd_dirs) if launchd_dirs is not None else [
        Path.home() / "Library" / "LaunchAgents",
        Path("/Library/LaunchDaemons"),
    ]
    seen_labels: set[str] = set()
    for ld_dir in ld_dirs:
        if not ld_dir.is_dir():
            continue
        for entry in sorted(ld_dir.iterdir()):
            name = entry.name
            if not (name.startswith(_LEGACY_LAUNCHD_PREFIX) and name.endswith(".plist")):
                continue
            label = name[:-len(".plist")]
            if label in seen_labels:
                continue
            seen_labels.add(label)
            blockers.append({
                "kind": "launchd",
                "name": label,
                "path": str(entry),
                "state": "installed",
                "remediation": f"launchctl bootout gui/$(id -u) {entry} && rm {entry}",
            })

    if not isolated_scan and sys.platform == "darwin" and shutil.which("launchctl"):
        try:
            res = subprocess.run(
                ["launchctl", "list"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            for line in res.stdout.splitlines():
                parts = line.split()
                if parts and parts[-1].startswith(_LEGACY_LAUNCHD_PREFIX):
                    label = parts[-1]
                    if label not in seen_labels:
                        seen_labels.add(label)
                        blockers.append({
                            "kind": "launchd",
                            "name": label,
                            "path": None,
                            "state": "loaded",
                            "remediation": f"launchctl remove {label}",
                        })
        except Exception:
            pass

    # 3. Legacy service PID / lock files
    candidate_locks = (
        list(lock_paths)
        if lock_paths is not None
        else [
            source_data_dir / "service.pid",
            source_data_dir / ".service.pid",
            *(Path(p) for p in (*service_units.LEGACY_JOB_LOCKS, *service_units.LEGACY_OPTIONAL_JOB_LOCKS)),
        ]
    )
    for lp in candidate_locks:
        if not lp.exists():
            continue
        if lp.suffix == ".pid":
            try:
                pid_val = int(lp.read_text(encoding="utf-8").strip())
            except Exception:
                pid_val = -1
            if _pid_is_alive(pid_val):
                blockers.append({
                    "kind": "pid_lock",
                    "name": lp.name,
                    "path": str(lp),
                    "state": f"running_pid:{pid_val}",
                    "remediation": f"Stop legacy portfolio-management service (PID {pid_val}) before migration.",
                })
        elif lp.is_file() and isolated_scan:
            # In explicit lock_paths checks, presence of an active lock marker blocks migration
            blockers.append({
                "kind": "pid_lock",
                "name": lp.name,
                "path": str(lp),
                "state": "lock_present",
                "remediation": f"Ensure no legacy job holds {lp} and remove stale lock before migration.",
            })
        elif lp.is_file() and not isolated_scan and fcntl is not None:
            # On real hosts, probe whether a live legacy process currently holds an flock on the lock file.
            fd: Optional[int] = None
            try:
                fd = os.open(str(lp), os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    blockers.append({
                        "kind": "pid_lock",
                        "name": lp.name,
                        "path": str(lp),
                        "state": "flock_held",
                        "remediation": f"Wait for or stop the legacy job holding {lp} before migration.",
                    })
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                if fd is not None:
                    os.close(fd)

    return blockers


def _resolve_paths(
    *,
    source_home: Optional[str | Path] = None,
    source_config: Optional[str | Path] = None,
    source_data_dir: Optional[str | Path] = None,
    source_web_state_dir: Optional[str | Path] = None,
    target_home: Optional[str | Path] = None,
    target_config: Optional[str | Path] = None,
    target_data_dir: Optional[str | Path] = None,
    target_web_state_dir: Optional[str | Path] = None,
) -> dict[str, Path]:
    repo_root = Path(__file__).resolve().parents[2]
    src_home = Path(source_home).expanduser().resolve() if source_home else repo_root

    src_cfg = (
        Path(source_config).expanduser().resolve()
        if source_config
        else (src_home / "config.yaml")
    )
    src_data = (
        Path(source_data_dir).expanduser().resolve()
        if source_data_dir
        else (src_home / ".data")
    )
    src_web = (
        Path(source_web_state_dir).expanduser().resolve()
        if source_web_state_dir
        else (src_home / "web_state")
    )

    tgt_home = (
        Path(target_home).expanduser().resolve()
        if target_home
        else (Path.home() / ".mino").resolve()
    )
    tgt_cfg = (
        Path(target_config).expanduser().resolve()
        if target_config
        else (tgt_home / "config.yaml")
    )
    tgt_data = (
        Path(target_data_dir).expanduser().resolve()
        if target_data_dir
        else (tgt_home / "data")
    )
    tgt_web = (
        Path(target_web_state_dir).expanduser().resolve()
        if target_web_state_dir
        else (tgt_home / "web")
    )

    for label, sp, tp in (
        ("data_dir", src_data, tgt_data),
        ("config", src_cfg, tgt_cfg),
        ("web_state_dir", src_web, tgt_web),
    ):
        if sp == tp:
            raise LegacyMigrationError(
                f"source and target {label} must be distinct paths: {sp}",
                code="SOURCE_TARGET_OVERLAP",
                status_code=422,
                details={"field": label, "path": str(sp)},
            )

    return {
        "source_home": src_home,
        "source_config": src_cfg,
        "source_data_dir": src_data,
        "source_web_state_dir": src_web,
        "target_home": tgt_home,
        "target_config": tgt_cfg,
        "target_data_dir": tgt_data,
        "target_web_state_dir": tgt_web,
    }


def _collect_evidence_files(source_data_dir: Path, target_data_dir: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for rel_dir in ("futu_sync_receipts", "nav_valuation_evidence"):
        src_dir = source_data_dir / rel_dir
        if not src_dir.is_dir():
            continue
        for item in sorted(src_dir.rglob("*")):
            if item.is_file():
                rel = item.relative_to(source_data_dir)
                entries.append({
                    "kind": "evidence_file",
                    "source_path": item,
                    "target_path": target_data_dir / rel,
                    "mode": 0o600,
                })
    for rel_file in ("compensation_tasks.jsonl", "quality/status.v1.json"):
        src_file = source_data_dir / rel_file
        if src_file.is_file():
            entries.append({
                "kind": "evidence_file",
                "source_path": src_file,
                "target_path": target_data_dir / rel_file,
                "mode": 0o600,
            })
    return entries


def _manual_operator_steps(paths: Mapping[str, Path]) -> list[dict[str, str]]:
    return [
        {
            "step": "credentials",
            "action": "Rename encrypted systemd/keychain credentials from pm-* to mino-* (never copy plaintext secrets into YAML).",
        },
        {
            "step": "environment",
            "action": (
                f"Update environment variables from PM_*/PORTFOLIO_* to MINO_* "
                f"(e.g. MINO_CONFIG_FILE={paths['target_config']}, MINO_DATA_DIR={paths['target_data_dir']})."
            ),
        },
        {
            "step": "service_units",
            "action": "Disable/remove legacy portfolio-*.service/.timer or com.liuxie.portfolio-management.* plists before enabling mino-* units.",
        },
        {
            "step": "external_scripts",
            "action": "Update external cron jobs and wrapper scripts invoking `pm` to call `mino`.",
        },
    ]


def _build_migration_plan(
    paths: Mapping[str, Path],
    *,
    systemd_dirs: Optional[Sequence[Path]] = None,
    launchd_dirs: Optional[Sequence[Path]] = None,
    lock_paths: Optional[Sequence[Path]] = None,
    service_checker: Optional[Callable[[], list[dict[str, Any]]]] = None,
) -> dict[str, Any]:
    src_data = paths["source_data_dir"]
    src_web = paths["source_web_state_dir"]
    src_cfg = paths["source_config"]
    tgt_data = paths["target_data_dir"]
    tgt_web = paths["target_web_state_dir"]
    tgt_cfg = paths["target_config"]

    db_specs: list[tuple[str, Path, Path, int]] = [
        ("portfolio_db", src_data / "portfolio.sqlite3", tgt_data / "portfolio.sqlite3", 0o600),
        ("effects_db", src_data / "cash_flow_effects.sqlite3", tgt_data / "cash_flow_effects.sqlite3", 0o600),
        ("operation_state_db", src_data / "pm_operation_state.sqlite3", tgt_data / "mino_operation_state.sqlite3", 0o600),
        ("auth_db", src_web / "auth" / "auth.sqlite3", tgt_web / "auth" / "auth.sqlite3", 0o600),
    ]

    databases: list[dict[str, Any]] = []
    for kind, sp, tp, mode in db_specs:
        if not sp.is_file():
            continue
        info = _inspect_sqlite_readonly(sp)
        databases.append({
            "kind": kind,
            "source_path": str(sp),
            "target_path": str(tp),
            "mode": oct(mode),
            "size_bytes": sp.stat().st_size,
            "quick_check": info["quick_check"],
            "table_counts": info["table_counts"],
            **({"usernames": info["usernames"]} if "usernames" in info else {}),
        })

    evidence_entries = _collect_evidence_files(src_data, tgt_data)
    evidence_summary = [
        {
            "kind": e["kind"],
            "source_path": str(e["source_path"]),
            "target_path": str(e["target_path"]),
            "size_bytes": e["source_path"].stat().st_size,
        }
        for e in evidence_entries
    ]

    config_plan: Optional[dict[str, Any]] = None
    warnings: list[dict[str, Any]] = []
    manual_steps = _manual_operator_steps(paths)
    plaintext_secret_keys: list[str] = []
    rewritten_cfg_yaml: Optional[str] = None
    if src_cfg.is_file():
        raw_loaded = yaml.safe_load(src_cfg.read_text(encoding="utf-8"))
        if raw_loaded is None:
            raw_loaded = {}
        if not isinstance(raw_loaded, Mapping):
            raise LegacyMigrationError(
                f"legacy config is not a YAML mapping: {src_cfg}",
                code="INVALID_LEGACY_CONFIG",
                status_code=422,
            )
        plaintext_secret_keys = _find_plaintext_secret_keys(raw_loaded)
        if plaintext_secret_keys:
            warnings.append({
                "code": "PLAINTEXT_SECRETS_IN_LEGACY_CONFIG",
                "keys": plaintext_secret_keys,
                "message": (
                    "Legacy config contains plaintext secret key(s); they are NEVER printed or copied. "
                    "Migrate them to systemd/keychain credentials."
                ),
            })
        raw_nav = raw_loaded.get("nav")
        if raw_nav is not None and not isinstance(raw_nav, Mapping):
            raise LegacyMigrationError(
                f"legacy config has invalid nav section (expected mapping): {src_cfg}",
                code="INVALID_LEGACY_CONFIG",
                status_code=422,
            )
        raw_nav_accounts = raw_nav.get("accounts") if isinstance(raw_nav, Mapping) else None
        _explicit_nav_accounts, nav_err = pm_config.parse_explicit_nav_accounts(raw_nav_accounts)
        if nav_err == "invalid":
            raise LegacyMigrationError(
                f"legacy config has invalid nav.accounts (must be a non-empty list of non-blank account strings): {src_cfg}",
                code="INVALID_LEGACY_CONFIG",
                status_code=422,
            )
        if nav_err in ("missing", "empty"):
            warnings.append({
                "code": "IMPLICIT_NAV_ACCOUNTS_DEFAULT",
                "key": "nav.accounts",
                "message": (
                    "Legacy config omits explicit nav.accounts; Mino no longer assumes legacy implicit "
                    "default accounts. Configure nav.accounts (and futu.profiles if using Futu sync) "
                    "explicitly in the target config before enabling scheduled NAV jobs."
                ),
            })
            manual_steps.append({
                "step": "nav_accounts",
                "code": "IMPLICIT_NAV_ACCOUNTS_DEFAULT",
                "action": (
                    f"Explicitly configure nav.accounts (and futu.profiles if using Futu sync) in "
                    f"{tgt_cfg} before enabling scheduled NAV jobs; legacy implicit defaults are no longer assumed."
                ),
            })
        rewritten_cfg, rewrites = _rewrite_config_paths(
            raw_loaded,
            source_data_dir=src_data,
            target_data_dir=tgt_data,
            source_web_state_dir=src_web,
            target_web_state_dir=tgt_web,
        )
        rewritten_cfg_yaml = yaml.safe_dump(
            rewritten_cfg,
            allow_unicode=True,
            sort_keys=False,
        )
        config_plan = {
            "source_path": str(src_cfg),
            "target_path": str(tgt_cfg),
            "rewrites": rewrites,
            "stripped_secret_keys": plaintext_secret_keys,
        }

    service_blockers = (
        list(service_checker())
        if service_checker is not None
        else detect_active_legacy_services(
            source_data_dir=src_data,
            systemd_dirs=systemd_dirs,
            launchd_dirs=launchd_dirs,
            lock_paths=lock_paths,
        )
    )

    blockers: list[dict[str, Any]] = []
    if service_blockers:
        blockers.append({
            "code": "LEGACY_SERVICE_ACTIVE",
            "message": f"{len(service_blockers)} active/installed legacy service(s) or lock(s) detected; stop and disable them before migrating",
            "items": service_blockers,
        })
    for db in databases:
        if db["quick_check"] != "ok":
            blockers.append({
                "code": "SOURCE_DB_CORRUPT",
                "message": f"source database failed quick_check: {db['source_path']}",
                "details": {"path": db["source_path"], "quick_check": db["quick_check"]},
            })

    if not databases and not evidence_summary and config_plan is None:
        raise LegacyMigrationError(
            f"no legacy portfolio-management databases, config, or evidence found under {src_data}",
            code="LEGACY_SOURCE_NOT_FOUND",
            status_code=404,
            details={
                "source_config": str(src_cfg),
                "source_data_dir": str(src_data),
                "source_web_state_dir": str(src_web),
            },
        )

    return {
        "source": {
            "config": str(src_cfg),
            "data_dir": str(src_data),
            "web_state_dir": str(src_web),
        },
        "target": {
            "config": str(tgt_cfg),
            "data_dir": str(tgt_data),
            "web_state_dir": str(tgt_web),
        },
        "databases": databases,
        "evidence_files": evidence_summary,
        "config": config_plan,
        "warnings": warnings,
        "blockers": blockers,
        "can_apply": len(blockers) == 0,
        "manual_steps": manual_steps,
        "_evidence_entries": evidence_entries,
        "_rewritten_cfg_yaml": rewritten_cfg_yaml,
    }


def _check_idempotent_replay_or_conflict(
    receipt_path: Path,
    plan: Mapping[str, Any],
) -> Optional[dict[str, Any]]:
    """Return stored receipt on exact idempotent replay, None on fresh target, or raise TARGET_ALREADY_POPULATED."""
    planned_targets: list[Path] = [
        Path(db["target_path"]) for db in plan["databases"]
    ] + [
        Path(ev["target_path"]) for ev in plan["evidence_files"]
    ]
    if plan["config"] is not None:
        planned_targets.append(Path(plan["config"]["target_path"]))

    if receipt_path.is_file():
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise LegacyMigrationError(
                f"corrupt migration receipt at {receipt_path}",
                code="TARGET_ALREADY_POPULATED",
                status_code=409,
            ) from exc

        receipt_files = receipt.get("files") or []
        by_target = {str(f["target_path"]): f for f in receipt_files}
        if set(by_target.keys()) != {str(p) for p in planned_targets}:
            raise LegacyMigrationError(
                "target directory already contains a migration receipt with a different file set",
                code="TARGET_ALREADY_POPULATED",
                status_code=409,
                details={"receipt_path": str(receipt_path)},
            )
        for rec in receipt_files:
            tp = Path(rec["target_path"])
            sp = Path(rec["source_path"])
            if not tp.is_file() or _sha256_file(tp) != rec["target_sha256"]:
                raise LegacyMigrationError(
                    f"migrated target file changed since receipt was recorded: {tp}",
                    code="TARGET_ALREADY_POPULATED",
                    status_code=409,
                    details={"path": str(tp)},
                )
            if rec.get("source_sha256") and sp.is_file() and _sha256_file(sp) != rec["source_sha256"]:
                raise LegacyMigrationError(
                    f"source file changed since initial migration: {sp}; refuse silent overwrite",
                    code="TARGET_ALREADY_POPULATED",
                    status_code=409,
                    details={"source_path": str(sp)},
                )
        return receipt

    existing_targets = [str(p) for p in planned_targets if p.exists()]
    if existing_targets:
        raise LegacyMigrationError(
            "target path(s) already exist without a matching migration receipt; refusing to overwrite",
            code="TARGET_ALREADY_POPULATED",
            status_code=409,
            details={"existing_paths": existing_targets},
        )
    return None


def preview_legacy_migration(**kwargs: Any) -> dict[str, Any]:
    """Read-only preview of legacy PM -> Mino migration (strictly zero writes)."""
    paths = _resolve_paths(
        source_home=kwargs.get("source_home"),
        source_config=kwargs.get("source_config"),
        source_data_dir=kwargs.get("source_data_dir"),
        source_web_state_dir=kwargs.get("source_web_state_dir"),
        target_home=kwargs.get("target_home"),
        target_config=kwargs.get("target_config"),
        target_data_dir=kwargs.get("target_data_dir"),
        target_web_state_dir=kwargs.get("target_web_state_dir"),
    )
    plan = _build_migration_plan(
        paths,
        systemd_dirs=kwargs.get("systemd_dirs"),
        launchd_dirs=kwargs.get("launchd_dirs"),
        lock_paths=kwargs.get("lock_paths"),
        service_checker=kwargs.get("service_checker"),
    )
    receipt_path = paths["target_data_dir"] / RECEIPT_FILENAME
    return {
        "mode": "preview",
        "dry_run": True,
        "applied": False,
        "already_migrated": receipt_path.is_file(),
        "source": plan["source"],
        "target": plan["target"],
        "databases": plan["databases"],
        "evidence_files": plan["evidence_files"],
        "config": plan["config"],
        "warnings": plan["warnings"],
        "blockers": plan["blockers"],
        "can_apply": plan["can_apply"],
        "manual_steps": plan["manual_steps"],
    }


def apply_legacy_migration(*, confirm: bool = False, **kwargs: Any) -> dict[str, Any]:
    """Execute verified, idempotent legacy PM -> Mino migration without modifying any source file."""
    if confirm is not True:
        raise LegacyMigrationError(
            "migrating legacy data with --apply requires explicit --confirm",
            code="CONFIRMATION_REQUIRED",
            status_code=400,
        )

    paths = _resolve_paths(
        source_home=kwargs.get("source_home"),
        source_config=kwargs.get("source_config"),
        source_data_dir=kwargs.get("source_data_dir"),
        source_web_state_dir=kwargs.get("source_web_state_dir"),
        target_home=kwargs.get("target_home"),
        target_config=kwargs.get("target_config"),
        target_data_dir=kwargs.get("target_data_dir"),
        target_web_state_dir=kwargs.get("target_web_state_dir"),
    )
    plan = _build_migration_plan(
        paths,
        systemd_dirs=kwargs.get("systemd_dirs"),
        launchd_dirs=kwargs.get("launchd_dirs"),
        lock_paths=kwargs.get("lock_paths"),
        service_checker=kwargs.get("service_checker"),
    )

    if plan["blockers"]:
        first = plan["blockers"][0]
        raise LegacyMigrationError(
            str(first.get("message") or "migration blocked"),
            code=str(first.get("code") or "MIGRATION_BLOCKED"),
            status_code=409,
            details={"blockers": plan["blockers"]},
        )

    receipt_path = paths["target_data_dir"] / RECEIPT_FILENAME
    replayed_receipt = _check_idempotent_replay_or_conflict(receipt_path, plan)
    if replayed_receipt is not None:
        return {
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "idempotent_replay": True,
            "receipt_path": str(receipt_path),
            "source": replayed_receipt["source"],
            "target": replayed_receipt["target"],
            "migrated_files": replayed_receipt["files"],
            "warnings": plan["warnings"],
            "manual_steps": plan["manual_steps"],
        }

    # Track newly created directories and written files so rollback or mid-apply failures leave zero residue
    created_dirs: list[str] = []
    written_files: list[Path] = []

    def _ensure_dir(d: Path, *, mode: Optional[int] = None, force_mode: bool = False) -> None:
        missing_chain: list[Path] = []
        cur = d
        while not cur.exists() and cur != cur.parent:
            missing_chain.append(cur)
            cur = cur.parent
        for item in reversed(missing_chain):
            item.mkdir(exist_ok=True)
            if mode is not None:
                os.chmod(item, mode)
            created_dirs.append(str(item))
        if force_mode and mode is not None:
            os.chmod(d, mode)

    migrated_files: list[dict[str, Any]] = []
    try:
        _ensure_dir(paths["target_data_dir"], mode=0o700)

        for db in plan["databases"]:
            src_p = Path(db["source_path"])
            dst_p = Path(db["target_path"])
            if db["kind"] == "auth_db":
                _ensure_dir(paths["target_web_state_dir"], mode=0o700, force_mode=True)
                _ensure_dir(dst_p.parent, mode=0o700, force_mode=True)
            else:
                _ensure_dir(dst_p.parent, mode=0o700)
            meta = _atomic_sqlite_backup(src_p, dst_p, mode=0o600)
            written_files.append(dst_p)
            migrated_files.append({
                "kind": db["kind"],
                "source_path": str(src_p),
                "target_path": str(dst_p),
                **meta,
            })

        for ev in plan["_evidence_entries"]:
            src_p = Path(ev["source_path"])
            dst_p = Path(ev["target_path"])
            _ensure_dir(dst_p.parent, mode=0o700)
            meta = _atomic_copy_regular_file(src_p, dst_p, mode=0o600)
            written_files.append(dst_p)
            migrated_files.append({
                "kind": ev["kind"],
                "source_path": str(src_p),
                "target_path": str(dst_p),
                **meta,
            })

        if plan["config"] is not None and plan["_rewritten_cfg_yaml"] is not None:
            src_cfg = Path(plan["config"]["source_path"])
            dst_cfg = Path(plan["config"]["target_path"])
            _ensure_dir(dst_cfg.parent, mode=0o700)
            meta = _atomic_write_text(dst_cfg, plan["_rewritten_cfg_yaml"], mode=0o600)
            written_files.append(dst_cfg)
            migrated_files.append({
                "kind": "config",
                "source_path": str(src_cfg),
                "target_path": str(dst_cfg),
                "source_sha256": _sha256_file(src_cfg),
                **meta,
            })

        receipt = {
            "receipt_version": RECEIPT_VERSION,
            "migrated_at_utc": _utc_now_iso(),
            "source": plan["source"],
            "target": plan["target"],
            "files": migrated_files,
            "created_dirs": created_dirs,
        }
        _atomic_write_text(
            receipt_path,
            json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            mode=0o600,
        )
    except Exception:
        # Clean up any partial files/directories created during this failed apply so retry stays unblocked
        receipt_path.unlink(missing_ok=True)
        for fp in reversed(written_files):
            fp.unlink(missing_ok=True)
        for dir_str in reversed(created_dirs):
            try:
                Path(dir_str).rmdir()
            except OSError:
                pass
        raise

    return {
        "mode": "applied",
        "dry_run": False,
        "applied": True,
        "idempotent_replay": False,
        "receipt_path": str(receipt_path),
        "source": plan["source"],
        "target": plan["target"],
        "migrated_files": migrated_files,
        "warnings": plan["warnings"],
        "manual_steps": plan["manual_steps"],
    }


def rollback_legacy_migration(
    *,
    confirm: bool = False,
    target_home: Optional[str | Path] = None,
    target_data_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Verify receipt hashes and remove ONLY unmodified files created by migrate-legacy."""
    if confirm is not True:
        raise LegacyMigrationError(
            "rolling back a legacy migration requires explicit --confirm",
            code="CONFIRMATION_REQUIRED",
            status_code=400,
        )

    if target_data_dir is not None:
        tgt_data = Path(target_data_dir).expanduser().resolve()
    elif target_home is not None:
        tgt_data = (Path(target_home).expanduser().resolve()) / "data"
    else:
        tgt_data = (Path.home() / ".mino" / "data").resolve()

    receipt_path = tgt_data / RECEIPT_FILENAME
    if not receipt_path.is_file():
        raise LegacyMigrationError(
            f"migration receipt not found: {receipt_path}",
            code="ROLLBACK_RECEIPT_MISSING",
            status_code=404,
            details={"receipt_path": str(receipt_path)},
        )

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    files = list(receipt.get("files") or [])

    # Verify EVERY target file hash before deleting anything!
    modified: list[dict[str, Any]] = []
    for entry in files:
        tp = Path(entry["target_path"])
        if not tp.is_file():
            continue
        actual_hash = _sha256_file(tp)
        if actual_hash != entry["target_sha256"]:
            modified.append({
                "path": str(tp),
                "expected_sha256": entry["target_sha256"],
                "actual_sha256": actual_hash,
            })
        # Also detect WAL sidecar files containing uncheckpointed writes!
        wal_path = Path(str(tp) + "-wal")
        if wal_path.is_file() and wal_path.stat().st_size > 0:
            modified.append({
                "path": str(wal_path),
                "reason": "non_empty_wal_file",
            })

    if modified:
        raise LegacyMigrationError(
            "one or more migrated target files were modified after migration; refusing rollback to prevent data loss",
            code="ROLLBACK_TARGET_MODIFIED",
            status_code=409,
            details={"modified_files": modified},
        )

    removed_files: list[str] = []
    for entry in files:
        tp = Path(entry["target_path"])
        if tp.is_file():
            tp.unlink()
            removed_files.append(str(tp))
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(tp) + suffix)
            if sidecar.is_file():
                sidecar.unlink()

    receipt_path.unlink(missing_ok=True)
    removed_files.append(str(receipt_path))

    # Remove empty directories created by migration (deepest first)
    removed_dirs: list[str] = []
    for d_str in sorted(set(receipt.get("created_dirs") or ()), key=len, reverse=True):
        dp = Path(d_str)
        if dp.is_dir():
            try:
                dp.rmdir()
                removed_dirs.append(str(dp))
            except OSError:
                pass

    return {
        "mode": "rolled_back",
        "rolled_back": True,
        "source_untouched": True,
        "receipt_path": str(receipt_path),
        "removed_files": removed_files,
        "removed_dirs": removed_dirs,
    }


__all__ = [
    "LegacyMigrationError",
    "RECEIPT_FILENAME",
    "apply_legacy_migration",
    "detect_active_legacy_services",
    "preview_legacy_migration",
    "rollback_legacy_migration",
]
