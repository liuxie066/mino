"""Activate a verified, prepared Linux release; maintain history after acceptance.

Package download/dependency installation belong to scripts/prepare_release.sh. This owner
never changes deployment assets, credentials, configuration, ledgers or timer definitions.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

import yaml

from src.maintenance import service_units as units

RECEIPT = ".mino-prepared-release.json"
LEGACY_RECEIPT = ".pm-prepared-release.json"
SCHEMA = "mino_prepared_release.v1"
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
BUSY = {"active", "activating", "deactivating", "reloading"}
_ENABLED_UNIT_FILE_STATES = frozenset({"enabled", "enabled-runtime", "linked", "linked-runtime", "indirect"})
_PROC_ROOT = Path("/proc")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _sha(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("unsafe release/configuration file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _version(root):
    value = (root / "VERSION").read_text().strip()
    if not VERSION.fullmatch(value):
        raise ValueError("a stable release version is required")
    return tuple(map(int, value.split(".")))


def _write(path, payload, *, exclusive=False):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = json.dumps(payload, sort_keys=True, indent=2).encode()
    if exclusive:
        with path.open("xb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
    else:
        temporary = path.with_name(path.name + "." + uuid4().hex)
        with temporary.open("xb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def finish_preparation(root):
    """Called only after the existing installer's verified extraction/pip check."""
    root = Path(root).resolve(strict=True)
    payload = json.loads((root / RECEIPT).read_text())
    if payload.get("schema") != SCHEMA or payload.get("status") != "source_verified":
        raise ValueError("verified package preparation receipt is required")
    _verify_files(root, payload)
    if not (root / ".venv/bin/python").is_file():
        raise ValueError("prepared interpreter is missing")
    payload.update(status="prepared", venv_config_sha256=_sha(root / ".venv/pyvenv.cfg"))
    _write(root / RECEIPT, payload)


def _verify_files(root, payload):
    files = payload.get("files")
    if not isinstance(files, dict) or not files or len(files) > 5000:
        raise ValueError("release file manifest is invalid")
    required = {"VERSION", "mino", "scripts/serve.py", "scripts/mino.py", "requirements.txt", "src/service/http.py"}
    if not required <= files.keys():
        raise ValueError("release lacks required Mino entry points")
    for name, expected in files.items():
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or str(path) != name or name.startswith(".venv/"):
            raise ValueError("unsafe release manifest path")
        target = root / path
        if target.resolve() != target.absolute() or _sha(target) != expected:
            raise ValueError("release source does not match preparation")


def _verify_source_tree(root, files):
    expected = set(files) | {RECEIPT}
    known_directories = {"."}
    for name in expected:
        known_directories.update(str(p) for p in Path(name).parents)
    actual = set()
    def walk_error(error):
        raise error

    for base, directories, names in os.walk(root, followlinks=False, onerror=walk_error):
        if Path(base) == root:
            directories[:] = [d for d in directories if d != ".venv"]
        if any((Path(base) / d).is_symlink() for d in directories):
            raise ValueError("unknown source directory link")
        parent = Path(base).relative_to(root)
        cache = parent.name == "__pycache__" and str(parent.parent) in known_directories
        if str(parent) not in known_directories and not cache:
            raise ValueError("unknown state directory in prepared release")
        for name in names:
            if cache and name.endswith(".pyc") and not (Path(base) / name).is_symlink():
                continue
            actual.add(str((Path(base) / name).relative_to(root)))
        if len(actual) > 5000:
            raise ValueError("release inventory limit")
    if actual != expected:
        raise ValueError("extra state or unknown files in prepared release")


def _prepared(root):
    if (root / LEGACY_RECEIPT).exists() or (root / LEGACY_RECEIPT).is_symlink():
        raise ValueError(
            "legacy .pm-prepared-release.json detected; prepare a Mino release and migrate via `mino admin migrate-legacy`"
        )
    path = root / RECEIPT
    if path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("invalid preparation receipt")
    value = json.loads(path.read_text())
    if (value.get("schema") != SCHEMA or value.get("status") != "prepared"
            or value.get("version") != (root / "VERSION").read_text().strip()
            or not re.fullmatch(r"[a-f0-9]{64}", str(value.get("package_sha256", "")))):
        raise ValueError("verified, dependency-checked preparation is required")
    _verify_files(root, value)
    _verify_source_tree(root, value["files"])
    if _sha(root / ".venv/pyvenv.cfg") != value.get("venv_config_sha256"):
        raise ValueError("prepared environment changed")
    return value


def _run(command):
    result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        # subprocess output may contain provider/configuration evidence; do not expose it.
        raise RuntimeError("upgrade command failed: " + command[0])
    return result.stdout


def _parse_systemctl_show(raw):
    result = {}
    exec_starts = []
    for line in raw.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key == "ExecStart":
            if value.strip():
                exec_starts.append(value)
        else:
            result[key] = value
    return result, exec_starts


def _show(unit):
    raw = _run(["systemctl", "show", unit, "--property=LoadState,ActiveState,SubState,MainPID,UnitFileState,WorkingDirectory,ExecStart"])
    result, exec_starts = _parse_systemctl_show(raw)
    if result.get("LoadState") != "loaded" or not result.get("ActiveState"):
        raise ValueError("required installed PM unit is unavailable")
    result["ExecStartSha256"] = hashlib.sha256("\n".join(exec_starts).encode()).hexdigest()
    _check_entrypoint(unit, result)
    return result


def _show_preflight(unit=units.FEISHU_PREFLIGHT_SERVICE_NAME):
    raw = _run([
        "systemctl",
        "show",
        unit,
        "--property=LoadState,ActiveState,SubState,Type,UnitFileState,WorkingDirectory,ExecStart",
    ])
    result, exec_starts = _parse_systemctl_show(raw)
    if result.get("LoadState") != "loaded" or not result.get("ActiveState"):
        raise ValueError("required installed PM unit is unavailable")
    if result.get("Type") != "oneshot":
        raise ValueError("preflight service must be Type=oneshot")
    result["ExecStartCount"] = len(exec_starts)
    result["ExecStartSha256"] = hashlib.sha256("\n".join(exec_starts).encode()).hexdigest()
    return result


def _check_entrypoint(unit, result):
    if unit in (*units.SERVICES, *units.OPTIONAL_SERVICES):
        root = result.get("WorkingDirectory", "")
        script = ("scripts/serve_web.py" if unit == units.WEB_SERVICE_NAME else
                  "scripts/serve.py" if unit == units.API_SERVICE_NAME else "scripts/mino.py")
        # The installed listener uses the mino launcher, which execs Python.
        # Bind the actual running entry rather than requiring a different unit.
        pid = result.get("MainPID", "0")
        result["StableEntrypoint"] = False
        if root and pid.isdigit() and pid != "0":
            with (_PROC_ROOT / pid / "cmdline").open("rb") as source:
                raw = source.read(65537)
            expected = [str(Path(root) / ".venv/bin/python").encode(), str(Path(root) / script).encode()]
            result["StableEntrypoint"] = len(raw) <= 65536 and raw.endswith(b"\0") and raw.split(b"\0")[:2] == expected


def _ensure_no_active_legacy_units():
    """Fail closed if any legacy portfolio-*.service/.timer unit is active/busy."""
    for legacy_unit in units.LEGACY_ALL_UNITS:
        try:
            raw = _run(["systemctl", "show", legacy_unit, "--property=LoadState,ActiveState"])
        except RuntimeError:
            continue
        parsed = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
        if parsed.get("ActiveState") in BUSY:
            raise ValueError(
                f"active legacy systemd unit {legacy_unit} detected; "
                "stop and disable legacy portfolio-* units and run `mino admin migrate-legacy` first"
            )


def _show_optional(unit, *, check_entrypoint=True):
    raw = _run(["systemctl", "show", unit, "--property=LoadState,ActiveState,SubState,MainPID,UnitFileState,WorkingDirectory,ExecStart"])
    result, exec_starts = _parse_systemctl_show(raw)
    load_state = result.get("LoadState")
    active_state = result.get("ActiveState")
    if load_state in {"not-found", "masked"} and active_state not in BUSY:
        return {
            "LoadState": load_state,
            "ActiveState": active_state or "inactive",
            "UnitFileState": result.get("UnitFileState", ""),
            "installed": False,
        }
    if load_state != "loaded" or not active_state:
        raise ValueError("required installed PM unit is unavailable")
    result["ExecStartSha256"] = hashlib.sha256("\n".join(exec_starts).encode()).hexdigest()
    result["installed"] = True
    if check_entrypoint and result["ActiveState"] == "active":
        _check_entrypoint(unit, result)
    return result


def _read_regular_text(path, *, max_bytes=32 * 1024 * 1024):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > max_bytes:
            raise ValueError("unsafe release/configuration file")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        raise ValueError("unsafe release/configuration file")
    return raw.decode("utf-8")


def _parse_env_file_overrides(path):
    try:
        content = _read_regular_text(path)
    except FileNotFoundError:
        return {}
    overrides = {}
    seen = set()
    wanted = {
        "MINO_CONFIG_FILE",
        "PORTFOLIO_CONFIG_FILE",
        "MINO_STORAGE_BACKEND",
        "PM_STORAGE_BACKEND",
    }
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")) or "=" not in stripped:
            continue
        key, raw_value = line.lstrip().split("=", 1)
        key = key.strip()
        if not key:
            continue
        if key in seen:
            raise ValueError(f"duplicate target env key: {key}")
        seen.add(key)
        if key in wanted:
            trimmed = raw_value.strip()
            if len(trimmed) >= 2 and trimmed[0] == trimmed[-1] and trimmed[0] in {"'", '"'}:
                val = trimmed[1:-1]
            elif raw_value and not trimmed:
                val = raw_value
            else:
                val = trimmed
            overrides[key] = val
    return overrides


def _pick_env_override(values, canonical, legacy):
    has_c = canonical in values
    has_l = legacy in values
    if has_c and has_l and values[canonical] != values[legacy]:
        raise ValueError(f"conflicting configuration env keys: {canonical} vs {legacy}")
    if has_c:
        return True, values[canonical], canonical
    if has_l:
        return True, values[legacy], legacy
    return False, None, canonical


def _normalize_storage_backend(raw):
    if raw is None or isinstance(raw, bool):
        raise ValueError("unsupported storage.backend configuration")
    normalized = str(raw).strip().lower()
    if normalized not in {"feishu", "sqlite"}:
        raise ValueError("unsupported storage.backend configuration")
    return normalized


def _load_config_yaml(config_dir):
    config_file = config_dir / "config.yaml"
    try:
        raw_text = _read_regular_text(config_file)
    except FileNotFoundError as exc:
        raise ValueError("existing PM configuration is required") from exc
    try:
        loaded = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ValueError("invalid config.yaml") from exc
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise ValueError("invalid config.yaml")
    if "storage.backend" in loaded:
        raise ValueError("unsupported dotted YAML key storage.backend; use nested storage.backend mapping")
    return loaded


def _resolve_backend_from_sources(yaml_payload, env_values):
    _, env_backend, _ = _pick_env_override(env_values, "MINO_STORAGE_BACKEND", "PM_STORAGE_BACKEND")
    if env_backend is not None and env_backend != "":
        return _normalize_storage_backend(env_backend)
    storage = yaml_payload.get("storage")
    if storage is not None and not isinstance(storage, dict):
        raise ValueError("invalid storage section in config.yaml")
    if isinstance(storage, dict) and "backend" in storage:
        raw_backend = storage["backend"]
        if raw_backend is not None and raw_backend != "":
            return _normalize_storage_backend(raw_backend)
    return "feishu"


def _resolve_storage_backend(config_dir, *, current_link=None):
    yaml_payload = _load_config_yaml(config_dir)
    env_overrides = _parse_env_file_overrides(config_dir / "mino.env")
    has_cfg, raw_env_cfg, key_used = _pick_env_override(
        env_overrides, "MINO_CONFIG_FILE", "PORTFOLIO_CONFIG_FILE"
    )
    if has_cfg:
        if not (raw_env_cfg or "").strip():
            raise ValueError(f"target_env:{key_used} conflicts with config-dir")
        env_cfg_path = Path(raw_env_cfg or "").expanduser()
        try:
            if not env_cfg_path.is_absolute():
                base = current_link if current_link is not None else config_dir
                resolved_env_cfg = (base / env_cfg_path).resolve(strict=True)
            else:
                resolved_env_cfg = env_cfg_path.resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"target_env:{key_used} conflicts with config-dir") from exc
        if resolved_env_cfg != (config_dir / "config.yaml").resolve(strict=True):
            raise ValueError(f"target_env:{key_used} conflicts with config-dir")
    backend = _resolve_backend_from_sources(yaml_payload, env_overrides)
    return backend, yaml_payload


def _ensure_forbidden_service_inactive(unit, state, *, storage_backend):
    if state.get("ActiveState") != "inactive":
        raise ValueError(
            f"forbidden service {unit} must be inactive when storage.backend={storage_backend} "
            f"(observed ActiveState={state.get('ActiveState')})"
        )
    unit_file_state = state.get("UnitFileState", "")
    if unit_file_state in _ENABLED_UNIT_FILE_STATES:
        raise ValueError(
            f"forbidden service {unit} must be disabled when storage.backend={storage_backend} "
            f"(observed UnitFileState={unit_file_state})"
        )


def _configuration(config_dir):
    files = sorted(p for p in config_dir.iterdir() if p.is_file())
    if not files or not (config_dir / "config.yaml").is_file():
        raise ValueError("existing PM configuration is required")
    return {str(p): _sha(p) for p in files}


def _instance_binding(current_link, config_dir, runtime_dir, states=None):
    backend, yaml_payload = _resolve_storage_backend(config_dir, current_link=current_link)
    required_services = units.required_services_for_backend(backend)
    states = states or {unit: _show(unit) for unit in required_services}
    for unit in required_services:
        state = states[unit]
        if state.get("ActiveState") != "active" or state.get("SubState") != "running":
            if backend == "feishu":
                raise ValueError("this activation entry requires both existing PM workers running")
            raise ValueError(f"this activation entry requires existing {unit} running")
        pid = state.get("MainPID", "")
        if not pid.isdigit() or pid == "0":
            raise ValueError("PM worker identity is unavailable")
        proc = _PROC_ROOT / pid
        if (proc / "cwd").resolve(strict=True) != current_link.resolve(strict=True):
            raise ValueError("running PM worker differs from the stable link")
        with (proc / "environ").open("rb") as source:
            raw = source.read(65537)
        if len(raw) > 65536:
            raise ValueError("PM environment observation limit")
        wanted = {
            b"MINO_CONFIG_FILE", b"MINO_DATA_DIR", b"MINO_REPORTS_DIR",
            b"PORTFOLIO_CONFIG_FILE", b"PM_DATA_DIR", b"PM_REPORTS_DIR",
            b"MINO_STORAGE_BACKEND", b"PM_STORAGE_BACKEND",
        }
        values = {key.decode(): value.decode() for row in raw.split(b"\0")
                  for key, sep, value in [row.partition(b"=")] if sep and key in wanted}
        _, config_val, _ = _pick_env_override(values, "MINO_CONFIG_FILE", "PORTFOLIO_CONFIG_FILE")
        _, data_val, _ = _pick_env_override(values, "MINO_DATA_DIR", "PM_DATA_DIR")
        _, reports_val, _ = _pick_env_override(values, "MINO_REPORTS_DIR", "PM_REPORTS_DIR")
        running_backend = _resolve_backend_from_sources(yaml_payload, values)
        if running_backend != backend:
            raise ValueError("running Mino storage backend does not match configuration")
        expected_config = config_dir / "config.yaml"
        expected_data_candidates = (runtime_dir / "data", runtime_dir / ".data")
        expected_reports = runtime_dir / "reports"
        releases = current_link.resolve(strict=True).parent
        if any(
            path.resolve(strict=True).is_relative_to(releases)
            for path in (expected_config, expected_reports)
        ):
            raise ValueError("effective configuration/data/reports must be outside the entire releases root")
        if not config_val or Path(config_val).resolve(strict=True) != expected_config.resolve(strict=True):
            raise ValueError("configuration/runtime parameters do not match the running Mino instance")
        if not reports_val or Path(reports_val).resolve(strict=True) != expected_reports.resolve(strict=True):
            raise ValueError("configuration/runtime parameters do not match the running Mino instance")
        if not data_val:
            raise ValueError("configuration/runtime parameters do not match the running Mino instance")
        resolved_data_val = Path(data_val).resolve(strict=True)
        if resolved_data_val.is_relative_to(releases):
            raise ValueError("effective configuration/data/reports must be outside the entire releases root")
        existing_data_targets = {
            candidate.resolve(strict=True)
            for candidate in expected_data_candidates
            if candidate.exists()
        }
        if resolved_data_val not in existing_data_targets:
            raise ValueError("configuration/runtime parameters do not match the running Mino instance")
    return backend


def _references(roots):
    """Read-only Linux observation; uncertainty protects every candidate."""
    hits = set()
    deadline = time.monotonic() + 10
    for process in _PROC_ROOT.iterdir():
        if not process.name.isdigit():
            continue
        try:
            links = [process / "cwd", process / "exe", *list((process / "fd").iterdir())]
            values = []
            for link in links:
                try:
                    values.append(os.readlink(link))
                except FileNotFoundError:
                    pass
            values.append((process / "maps").read_text())
            for root in roots:
                if any(value == str(root) or str(root) + "/" in value for value in values):
                    hits.add(str(root))
        except FileNotFoundError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError("reference observation budget exceeded")
    return hits


def _cleanup_plan(releases, current, previous, config_dir):
    deletable, retained = [], []
    for root in sorted(releases.iterdir()):
        reason = "unknown_installation"
        try:
            if root.is_symlink() or not root.is_dir() or not VERSION.fullmatch(root.name):
                retained.append({"path": str(root), "reason": reason})
                continue
            if root in {current, previous}:
                reason = "current_or_actual_previous"
            elif _version(root) >= _version(previous):
                reason = "newer_staged_release"
            else:
                _prepared(root)
                if (root / ".venv").is_symlink():
                    reason = "external_environment"
                else:
                    deletable.append({"path": str(root), "receipt_sha256": _sha(root / RECEIPT)})
                    continue
        except (OSError, ValueError, TypeError, KeyError):
            reason = "unknown_or_changed_installation"
        retained.append({"path": str(root), "reason": reason})
    # A retained environment may explicitly refer to another release. Never
    # reclaim an installation which remains part of that environment.
    try:
        dependencies = []
        for path in config_dir.iterdir():
            if path.is_file():
                if path.is_symlink() or path.stat().st_size > 1024 * 1024:
                    raise ValueError("configuration dependency observation unavailable")
                dependencies.append(path.read_text())
        for item in retained:
            root = Path(item["path"])
            for path in (root / ".venv", root / ".venv/bin/python"):
                if path.is_symlink():
                    dependencies.append(str(path.resolve(strict=True)))
            for folder in (root / ".venv/lib").glob("python*/site-packages"):
                for path in [*folder.glob("*.pth"), *folder.glob("*.egg-link")]:
                    if path.stat().st_size > 65536:
                        raise ValueError("import hook budget exceeded")
                    dependencies.append(path.read_text())
        referenced_dependencies = {item["path"] for item in deletable if any(item["path"] in text for text in dependencies)}
    except (OSError, ValueError):
        referenced_dependencies = {item["path"] for item in deletable}
    for item in deletable[:]:
        if item["path"] in referenced_dependencies:
            deletable.remove(item)
            retained.append({"path": item["path"], "reason": "retained_environment_dependency_or_unknown"})
    try:
        referenced = _references([Path(item["path"]) for item in deletable])
    except (OSError, RuntimeError):
        referenced = {item["path"] for item in deletable}
    for item in deletable[:]:
        if item["path"] in referenced:
            deletable.remove(item)
            retained.append({"path": item["path"], "reason": "referenced_or_observation_unknown"})
    return {"delete": deletable, "retained": retained}


def _snapshot(current_link, release_dir, config_dir, runtime_dir):
    if not current_link.is_symlink():
        raise ValueError("current-link must be an existing stable symlink")
    releases = release_dir.parent.resolve(strict=True)
    previous = current_link.resolve(strict=True)
    if (release_dir.is_symlink() or release_dir.absolute() != release_dir.resolve(strict=True)
            or previous.parent != releases or release_dir == previous
            or _version(release_dir) <= _version(previous) or release_dir.name != (release_dir / "VERSION").read_text().strip()):
        raise ValueError("target must be a newer prepared direct release sibling")
    prepared = _prepared(release_dir)
    _ensure_no_active_legacy_units()
    backend, _ = _resolve_storage_backend(config_dir, current_link=current_link)
    required_services = units.required_services_for_backend(backend)
    forbidden_services = units.forbidden_services_for_backend(backend)
    expected_preflight_commands = units.preflight_expected_command_count(backend)
    states = {unit: _show(unit) for unit in (*units.TIMERS, *required_services, *units.JOBS)}
    states[units.FEISHU_PREFLIGHT_SERVICE_NAME] = _show_preflight()
    for unit in forbidden_services:
        states[unit] = _show_optional(unit, check_entrypoint=False)
    for unit in (*units.OPTIONAL_TIMERS, *units.OPTIONAL_JOBS, *units.OPTIONAL_SERVICES):
        states[unit] = _show_optional(unit)
    for unit in (*required_services, *units.JOBS, units.FEISHU_PREFLIGHT_SERVICE_NAME):
        if states[unit].get("WorkingDirectory") != str(current_link):
            raise ValueError("PM services must already bind the stable link")
    preflight_state = states[units.FEISHU_PREFLIGHT_SERVICE_NAME]
    if preflight_state.get("ActiveState") in BUSY:
        raise ValueError("preflight service is busy")
    if preflight_state.get("ExecStartCount") != expected_preflight_commands:
        raise ValueError(
            f"preflight service ExecStart count ({preflight_state.get('ExecStartCount')}) "
            f"does not match storage.backend={backend} (expected {expected_preflight_commands})"
        )
    for unit in forbidden_services:
        _ensure_forbidden_service_inactive(unit, states[unit], storage_backend=backend)
    for unit in (*units.OPTIONAL_JOBS, *units.OPTIONAL_SERVICES):
        if states[unit].get("installed") and states[unit].get("WorkingDirectory") != str(current_link):
            raise ValueError("PM services must already bind the stable link")
    for unit in units.OPTIONAL_SERVICES:
        info = states[unit]
        if info.get("installed") and info.get("ActiveState") in BUSY:
            if (info.get("ActiveState") != "active" or info.get("SubState") != "running"
                    or not info.get("StableEntrypoint")
                    or (_PROC_ROOT / info["MainPID"] / "cwd").resolve(strict=True) != previous):
                raise ValueError("optional PM worker must execute the stable release entry point and cwd")
    if not all(states[unit].get("StableEntrypoint") for unit in required_services):
        raise ValueError("PM workers must execute the stable release entry points")
    _instance_binding(current_link, config_dir, runtime_dir, states)
    return {
        "current_link": str(current_link),
        "previous": str(previous),
        "target": str(release_dir),
        "storage_backend": backend,
        "required_services": list(required_services),
        "preflight_expected_commands": expected_preflight_commands,
        "prepared_sha256": _digest(prepared),
        "configuration": _configuration(config_dir),
        "units": states,
        "cleanup": _cleanup_plan(releases, release_dir, previous, config_dir),
    }


_LOG_TAG_PREFIX_RE = re.compile(r"^(?:\[[A-Za-z0-9_.:/\- ]+\]\s+)+")


def _parses_as_json_value(text):
    try:
        json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return False
    return True


def _is_benign_warning_line(line):
    """Return True only for plain non-JSON warning/log lines (never JSON values/fragments)."""
    stripped = line.strip()
    if not stripped:
        return True
    if "{" in stripped or "}" in stripped:
        return False
    if stripped.startswith("["):
        match = _LOG_TAG_PREFIX_RE.match(stripped)
        if not match:
            return False
        stripped = stripped[match.end() :].strip()
        if not stripped:
            return False
    if stripped[0] in '{}"[]':
        return False
    if _parses_as_json_value(stripped):
        return False
    trimmed_comma = stripped.rstrip(",").strip()
    if trimmed_comma and trimmed_comma != stripped and _parses_as_json_value(trimmed_comma):
        return False
    return True


def _parse_preflight_pid_success(messages):
    """Return True only when a preflight command PID emitted strictly one complete top-level JSON success object."""
    if not messages or any(not isinstance(msg, str) for msg in messages):
        return False
    joined = "\n".join(messages).replace("\r\n", "\n").replace("\r", "\n")
    stripped_all = joined.strip()
    if not stripped_all:
        return False
    try:
        parsed = json.loads(stripped_all)
    except json.JSONDecodeError:
        pass
    else:
        return (
            isinstance(parsed, dict)
            and parsed.get("success") is True
            and parsed.get("status") != "error"
        )

    decoder = json.JSONDecoder()
    lines = joined.split("\n")
    json_objects = []
    idx = 0
    total = len(lines)
    while idx < total:
        line = lines[idx]
        stripped = line.strip()
        if not stripped:
            idx += 1
            continue
        if line.startswith("{"):
            tail = "\n".join(lines[idx:])
            try:
                obj, end_pos = decoder.raw_decode(tail, 0)
            except json.JSONDecodeError:
                return False
            after_obj = tail[end_pos:]
            if after_obj:
                first_nl = after_obj.find("\n")
                same_line_rest = after_obj if first_nl == -1 else after_obj[:first_nl]
                if same_line_rest.strip():
                    return False
            json_objects.append(obj)
            if len(json_objects) > 1:
                return False
            consumed_lines = tail[:end_pos].count("\n") + 1
            idx += consumed_lines
            continue
        if stripped.startswith("["):
            tail = "\n".join(lines[idx:])
            offset = len(line) - len(line.lstrip())
            try:
                decoder.raw_decode(tail, offset)
            except json.JSONDecodeError:
                pass
            else:
                return False
        if not _is_benign_warning_line(line):
            return False
        idx += 1

    if len(json_objects) != 1:
        return False
    parsed = json_objects[0]
    return isinstance(parsed, dict) and parsed.get("success") is True and parsed.get("status") != "error"


def _row_invocation_id(row):
    inv_a = row.get("INVOCATION_ID")
    inv_b = row.get("_SYSTEMD_INVOCATION_ID")
    if inv_a == "":
        inv_a = None
    if inv_b == "":
        inv_b = None
    if inv_a is not None and not isinstance(inv_a, str):
        raise RuntimeError("invalid preflight invocation metadata")
    if inv_b is not None and not isinstance(inv_b, str):
        raise RuntimeError("invalid preflight invocation metadata")
    if inv_a is not None and inv_b is not None and inv_a != inv_b:
        raise RuntimeError("conflicting preflight invocation metadata")
    return inv_a if inv_a is not None else inv_b


def _preflight(*, expected_commands=2, prior_invocations=()):
    if expected_commands not in (1, 2):
        raise ValueError(f"unsupported expected preflight command count: {expected_commands}")
    unit_state = _show_preflight()
    if unit_state["ExecStartCount"] != expected_commands:
        raise RuntimeError(
            f"preflight unit ExecStart count ({unit_state['ExecStartCount']}) "
            f"does not match expected ({expected_commands})"
        )
    previous_invocation = _run([
        "systemctl", "show", units.FEISHU_PREFLIGHT_SERVICE_NAME,
        "--property=InvocationID", "--value",
    ]).strip()
    excluded_invocations = {inv for inv in (previous_invocation, *prior_invocations) if inv}
    since = time.time()
    _run(["systemctl", "start", units.FEISHU_PREFLIGHT_SERVICE_NAME])
    post_start_invocation = _run([
        "systemctl", "show", units.FEISHU_PREFLIGHT_SERVICE_NAME,
        "--property=InvocationID", "--value",
    ]).strip()
    if post_start_invocation and post_start_invocation in excluded_invocations:
        raise RuntimeError("fresh credential preflight invocation was not recorded")
    raw = _run([
        "journalctl", "-u", units.FEISHU_PREFLIGHT_SERVICE_NAME,
        "--since", "@" + str(since), "-o", "json", "--no-pager",
    ])
    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]

    command_rows_by_inv = {}
    last_command_index_by_inv = {}
    job_rows = []
    saw_excluded_rows = False
    for idx, r in enumerate(rows):
        if r.get("UNIT") == units.FEISHU_PREFLIGHT_SERVICE_NAME and "JOB_RESULT" in r:
            row_inv = _row_invocation_id(r)
            if row_inv in excluded_invocations:
                saw_excluded_rows = True
            job_rows.append((idx, row_inv, r.get("JOB_RESULT")))
            continue
        inv = r.get("_SYSTEMD_INVOCATION_ID")
        if inv == "":
            inv = None
        if inv is None:
            if r.get("_SYSTEMD_UNIT") == units.FEISHU_PREFLIGHT_SERVICE_NAME:
                raise RuntimeError("fresh credential preflight missing invocation ID")
            continue
        if not isinstance(inv, str):
            raise RuntimeError("invalid preflight invocation metadata")
        if inv in excluded_invocations:
            saw_excluded_rows = True
            continue
        command_rows_by_inv.setdefault(inv, []).append(r)
        last_command_index_by_inv[inv] = idx

    if len(command_rows_by_inv) != 1:
        raise RuntimeError("fresh credential preflight invocation is missing or ambiguous")
    target_invocation = next(iter(command_rows_by_inv))
    if post_start_invocation and post_start_invocation != target_invocation:
        raise RuntimeError("preflight show InvocationID conflicts with journal invocation")

    target_job_rows = []
    other_attributed_job_rows = []
    unattributed_job_rows = []
    for idx, row_inv, job_result in job_rows:
        if row_inv == target_invocation:
            target_job_rows.append((idx, job_result))
        elif row_inv in excluded_invocations:
            continue
        elif row_inv is not None:
            other_attributed_job_rows.append((idx, row_inv, job_result))
        else:
            unattributed_job_rows.append((idx, job_result))

    if other_attributed_job_rows:
        raise RuntimeError("ambiguous or conflicting preflight job completion records")
    if any(job_result != "done" for _, job_result in unattributed_job_rows):
        raise RuntimeError("preflight job reported non-done completion result")
    if target_job_rows:
        done_ok = all(job_result == "done" for _, job_result in target_job_rows)
    else:
        done_ok = (
            not saw_excluded_rows
            and len(unattributed_job_rows) == 1
            and unattributed_job_rows[0][1] == "done"
            and unattributed_job_rows[0][0] > last_command_index_by_inv[target_invocation]
        )

    by_pid = {}
    for r in command_rows_by_inv[target_invocation]:
        pid = r.get("_PID")
        if not isinstance(pid, str) or not pid:
            raise RuntimeError("fresh credential preflight missing command PID")
        by_pid.setdefault(pid, []).append(r.get("MESSAGE"))
    if (
        not done_ok
        or len(by_pid) != expected_commands
        or not all(_parse_preflight_pid_success(msgs) for msgs in by_pid.values())
    ):
        raise RuntimeError(f"fresh {expected_commands}-command credential preflight did not pass")
    return {
        "ok": True,
        "invocation_id": target_invocation,
        "command_pids": sorted(by_pid),
        "expected_commands": expected_commands,
    }


def _accept(target, active_optional_services=(), *, required_services=units.SERVICES, forbidden_services=(), storage_backend="feishu"):
    deadline = time.monotonic() + 10
    identity_ready = False
    while time.monotonic() < deadline:
        try:
            states = {unit: _show(unit) for unit in (*required_services, *active_optional_services)}
            identity_ready = all(
                info.get("ActiveState") == "active" and info.get("SubState") == "running"
                and info.get("StableEntrypoint")
                and info.get("MainPID", "0").isdigit() and info["MainPID"] != "0"
                and (_PROC_ROOT / info["MainPID"] / "cwd").resolve(strict=True) == target
                for info in states.values()
            )
        except (FileNotFoundError, ProcessLookupError):
            identity_ready = False
        if identity_ready:
            for unit in forbidden_services:
                _ensure_forbidden_service_inactive(
                    unit,
                    _show_optional(unit, check_entrypoint=False),
                    storage_backend=storage_backend,
                )
            try:
                with urlopen("http://127.0.0.1:8765/health", timeout=1) as response:
                    raw = response.read(65537)
                    if len(raw) > 65536:
                        raise ValueError("health response limit")
                    health = json.loads(raw)
                if health.get("success") is True and health.get("status") == "ok":
                    return {"ok": True, "service_states": states}
            except (OSError, ValueError):
                pass
        time.sleep(0.25)
    if not identity_ready:
        raise RuntimeError("service process does not run the accepted release")
    raise RuntimeError("accepted release health check failed")


def _switch(link, target):
    temporary = link.with_name(link.name + ".upgrade-" + uuid4().hex)
    try:
        temporary.symlink_to(target)
        os.replace(temporary, link)
    finally:
        temporary.unlink(missing_ok=True)


def _locked(stack, path, *, create=False, optional=False):
    import fcntl

    # Existing job locks keep their provisioned ownership and access modes.
    flags = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
    try:
        descriptor = os.open(path, flags | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        if optional and not create:
            return False
        raise
    stream = stack.enter_context(os.fdopen(descriptor, "a+" if create else "r"))
    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return True


def activate_release(*, current_link, release_dir, config_dir, runtime_dir, apply=False,
                     confirm=False, expected_plan_sha256=None):
    """Read first. Confirmed apply binds a preview, never invokes business APIs."""
    if not sys.platform.startswith("linux"):
        raise ValueError("controlled activation currently requires Linux/systemd")
    current_link, release_dir, config_dir, runtime_dir = [Path(p).absolute() for p in
                                                        (current_link, release_dir, config_dir, runtime_dir)]
    if not current_link.is_symlink() or not runtime_dir.is_dir() or not config_dir.is_dir():
        raise ValueError("existing, separate runtime directory is required")
    if release_dir.is_symlink() or release_dir != release_dir.resolve(strict=True):
        raise ValueError("target must be a physical release directory")
    release_dir = release_dir.resolve(strict=True)
    config_dir, runtime_dir = config_dir.resolve(strict=True), runtime_dir.resolve(strict=True)
    releases = release_dir.parent
    if any(path.is_relative_to(releases) for path in (config_dir, runtime_dir)):
        raise ValueError("configuration/runtime must be outside the entire releases root")
    if apply and (not confirm or not expected_plan_sha256):
        raise ValueError("apply requires explicit confirmation and preview digest")
    _instance_binding(current_link, config_dir, runtime_dir)
    with ExitStack() as stack:
        if apply:
            _locked(stack, runtime_dir / "release-upgrade.lock", create=True)
        plan = _snapshot(current_link, release_dir, config_dir, runtime_dir)
        digest = _digest(plan)
        out = {"success": True, "status": "dry_run", "changed": False, "plan_sha256": digest, "plan": plan,
               "planned_operations": ["pause active PM timers and acquire existing job locks", "stop PM workers and switch stable link",
                                      "verify fresh credential preflight, process paths and API health", "restore original timer activation",
                                      "maintain older verified releases, protecting current and actual previous"]}
        if not apply:
            return out
        if digest != expected_plan_sha256:
            raise ValueError("upgrade preview changed; create a new preview")
        receipt = runtime_dir / ("release-upgrade-" + uuid4().hex + ".json")
        out.update(status="activating", receipt_path=str(receipt), success=False)
        _write(receipt, out, exclusive=True)
        backend = plan["storage_backend"]
        required_services = tuple(plan["required_services"])
        forbidden_services = units.forbidden_services_for_backend(backend)
        expected_preflight_commands = int(plan["preflight_expected_commands"])
        installed_optional_timers = [
            u for u in units.OPTIONAL_TIMERS if plan["units"][u].get("installed")
        ]
        active_optional_services = [
            u for u in units.OPTIONAL_SERVICES
            if plan["units"][u].get("installed") and plan["units"][u]["ActiveState"] == "active"
        ]
        managed_services = [*required_services, *active_optional_services]
        out["active_optional_services"] = active_optional_services
        managed_timers = [*units.TIMERS, *installed_optional_timers]
        active_timers = [u for u in managed_timers if plan["units"][u]["ActiveState"] == "active"]
        paused = stopped = switched = False
        cancellation = None
        job_stack = ExitStack()
        previous = Path(plan["previous"])
        try:
            paused = True
            if active_timers:
                _run(["systemctl", "stop", *active_timers])
            for path in units.JOB_LOCKS:
                _locked(job_stack, path)
            for path in units.OPTIONAL_JOB_LOCKS:
                _locked(job_stack, path, optional=True)
            if (
                any(_show(unit)["ActiveState"] in BUSY for unit in units.JOBS)
                or any(_show_optional(unit)["ActiveState"] in BUSY for unit in units.OPTIONAL_JOBS)
            ):
                raise RuntimeError("PM write job is still active")
            if _configuration(config_dir) != plan["configuration"] or current_link.resolve() != previous:
                raise ValueError("configuration/current release changed")
            _prepared(release_dir)
            _run([str(release_dir / ".venv/bin/python"), "-I", "-m", "pip", "check"])
            if any(
                _show_optional(unit)["ActiveState"] in BUSY
                for unit in units.OPTIONAL_SERVICES if unit not in active_optional_services
            ):
                raise RuntimeError("unmanaged optional PM service became busy")
            for unit in forbidden_services:
                _ensure_forbidden_service_inactive(
                    unit,
                    _show_optional(unit, check_entrypoint=False),
                    storage_backend=backend,
                )
            stopped = True
            _run(["systemctl", "stop", *managed_services])
            _switch(current_link, release_dir)
            switched = True
            out["preflight"] = _preflight(expected_commands=expected_preflight_commands)
            _run(["systemctl", "start", *managed_services])
            out["acceptance"] = _accept(
                release_dir,
                active_optional_services,
                required_services=required_services,
                forbidden_services=forbidden_services,
                storage_backend=backend,
            )
            if _configuration(config_dir) != plan["configuration"]:
                raise ValueError("production configuration changed during activation")
            out.update(success=True, status="upgraded", changed=True)
        except (Exception, KeyboardInterrupt, SystemExit) as exc:  # noqa: BLE001 -- compensate service transitions before propagating cancellation
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                cancellation = exc
            out.update(success=False, status="activation_failed", error=type(exc).__name__)
            if stopped:
                try:
                    _run(["systemctl", "stop", *managed_services])
                    if current_link.resolve() == release_dir:
                        _switch(current_link, previous)
                    if current_link.resolve() != previous:
                        raise RuntimeError("current link changed outside this transition")
                    prior_inv = out.get("preflight", {}).get("invocation_id")
                    out["rollback_preflight"] = _preflight(
                        expected_commands=expected_preflight_commands,
                        prior_invocations=(prior_inv,) if prior_inv else (),
                    )
                    _run(["systemctl", "start", *managed_services])
                    out["rollback_acceptance"] = _accept(
                        previous,
                        active_optional_services,
                        required_services=required_services,
                        forbidden_services=forbidden_services,
                        storage_backend=backend,
                    )
                    out.update(status="activation_failed_restored", changed=False)
                except Exception as rollback:  # noqa: BLE001 -- preserve failed compensation evidence
                    out.update(status="rollback_failed", rollback_error=type(rollback).__name__, changed=switched)
        finally:
            job_stack.close()
            try:
                if out["status"] == "rollback_failed":
                    out.update(timers_restored=False, timers_left_paused=active_timers)
                    raise RuntimeError("rollback is unverified; automatic triggers remain paused")
                if paused and active_timers:
                    _run(["systemctl", "start", *active_timers])
                for timer in managed_timers:
                    state = _show_optional(timer) if timer in units.OPTIONAL_TIMERS else _show(timer)
                    original = plan["units"][timer]
                    if (state["ActiveState"], state.get("UnitFileState")) != (original["ActiveState"], original.get("UnitFileState")):
                        raise RuntimeError("original timer activation was not restored")
                out["timers_restored"] = True
            except Exception as exc:  # noqa: BLE001 -- preserve timer restoration failures
                out.update(success=False, timers_restored=False, timer_error=type(exc).__name__)
                if out["status"] != "rollback_failed":
                    out["status"] = "timer_restore_failed"
        if out["success"]:
            cleanup = {"ok": True, "deleted_paths": [], "status": "cleaned"}
            try:
                fresh = _cleanup_plan(release_dir.parent, release_dir, previous, config_dir)
                if fresh != plan["cleanup"]:
                    raise ValueError("cleanup plan changed")
                for item in fresh["delete"]:
                    path = Path(item["path"])
                    if current_link.resolve() != release_dir or path in {release_dir, previous} or path.parent != release_dir.parent or path.is_symlink():
                        raise ValueError("unsafe release deletion")
                    _prepared(path)
                    if _references([path]):
                        raise ValueError("release acquired an active reference")
                    cleanup["deleting_path"] = str(path)
                    _write(receipt, {**out, "post_upgrade_cleanup": cleanup})
                    shutil.rmtree(path)
                    if path.exists():
                        raise RuntimeError("release deletion incomplete")
                    cleanup["deleted_paths"].append(str(path))
                    cleanup.pop("deleting_path")
                    _write(receipt, {**out, "post_upgrade_cleanup": cleanup})
            except Exception as exc:  # noqa: BLE001 -- cleanup must not invalidate an accepted upgrade
                cleanup.update(ok=False, status="cleanup_failed", error=type(exc).__name__)
            out["post_upgrade_cleanup"] = cleanup
        out["active_path"] = str(current_link.resolve())
        _write(receipt, out)
        if cancellation is not None:
            raise cancellation
        return out


def cli(argv):
    parser = argparse.ArgumentParser(prog="mino admin service upgrade")
    for flag in ("current-link", "release-dir", "config-dir", "runtime-dir"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--expected-plan-sha256")
    parser.add_argument("--json", action="store_true")
    args = vars(parser.parse_args(argv))
    args.pop("json")
    try:
        result = activate_release(**args)
    except (OSError, ValueError, RuntimeError) as exc:
        result = {"success": False, "status": "upgrade_blocked", "error": str(exc)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["success"] else 1
