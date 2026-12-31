"""Offline regression tests for Mino #191: SQLite-mode `mino admin service upgrade`."""
from __future__ import annotations

import fcntl
import io
import json
import os
import pwd
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts import install_linux, mino
from src.maintenance import release_upgrade as upgrade
from src.maintenance import service_units as units
from tests.test_release_upgrade import prepared


def _render_real_preflight_unit(
    paths: install_linux.InstallPaths,
    *,
    storage_backend: str,
    feishu_notifications_enabled: bool = False,
    enable_lynx_api: bool = False,
) -> tuple[str, str, list[str]]:
    """Render real preflight unit via scripts/install_linux.py and parse Type + ExecStart lines."""
    unit_text = install_linux.render_feishu_preflight_service_unit(
        paths,
        run_user="portfolio",
        storage_backend=storage_backend,
        feishu_notifications_enabled=feishu_notifications_enabled,
        enable_lynx_api=enable_lynx_api,
    )
    unit_type = ""
    exec_starts: list[str] = []
    for line in unit_text.splitlines():
        if line.startswith("Type="):
            unit_type = line.split("=", 1)[1].strip()
        elif line.startswith("ExecStart="):
            exec_starts.append(line.split("=", 1)[1].strip())
    return unit_text, unit_type, exec_starts


def _envelope_lines(
    *,
    command: str,
    success: bool = True,
    status: str | None = None,
    data: dict | None = None,
    error: dict | None = None,
) -> list[str]:
    payload = {
        "version": "1.0",
        "success": success,
        "status": status or ("ok" if success else "error"),
        "data": data if data is not None else {},
        "meta": {
            "timestamp_utc": "2026-12-30T00:00:00Z",
            "command": command,
            "admin_only": True,
        },
        "warnings": [],
        "error": error,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).splitlines()


def _journal_rows_for_pid(pid: str, invocation: str, lines: list[str]) -> list[dict]:
    return [
        {
            "_PID": pid,
            "_SYSTEMD_UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
            "_SYSTEMD_INVOCATION_ID": invocation,
            "MESSAGE": line,
        }
        for line in lines
    ]


def create_managed_deployment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    storage_backend: str = "sqlite",
    feishu_notifications_enabled: bool = False,
    config_yaml_override: dict | None = None,
    env_file_content: str | None = None,
    create_env_file: bool = True,
    proc_extra_env: dict[str, str] | None = None,
    listener_load_state: str = "loaded",
    listener_active: str = "inactive",
    listener_substate: str = "dead",
    listener_unit_file_state: str = "disabled",
    web_installed: bool = False,
    web_active: str = "inactive",
    web_substate: str | None = None,
    preflight_unit_backend: str | None = None,
    preflight_type_override: str | None = None,
    backup_installed: bool = True,
    backup_active: str = "active",
    create_backup_lock: bool = True,
    use_dot_data: bool = False,
):
    monkeypatch.setattr(upgrade.sys, "platform", "linux")
    releases = tmp_path / "releases"
    old, previous, target, future = [
        prepared(releases / version) for version in ("0.2.47", "0.2.48", "0.2.49", "0.3.0")
    ]
    current = tmp_path / "current"
    current.symlink_to(previous)

    config_dir = tmp_path / "etc"
    config_dir.mkdir()
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    data_dir = runtime_dir / (".data" if use_dot_data else "data")
    data_dir.mkdir()
    reports_dir = runtime_dir / "reports"
    reports_dir.mkdir()
    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    launcher_path = tmp_path / "bin" / "mino"

    cfg_payload = (
        dict(config_yaml_override)
        if config_yaml_override is not None
        else {
            "storage": {"backend": storage_backend},
            "notifications": {"feishu": {"enabled": feishu_notifications_enabled}},
            "data": {"dir": str(data_dir)},
            "nav": {"accounts": ["acct-a"]},
        }
    )
    config_file = config_dir / "config.yaml"
    config_file.write_text(yaml.safe_dump(cfg_payload, sort_keys=False), encoding="utf-8")

    args = install_linux.build_parser().parse_args([
        "--app-dir", str(current),
        "--config-dir", str(config_dir),
        "--data-dir", str(data_dir),
        "--reports-dir", str(reports_dir),
        "--systemd-dir", str(systemd_dir),
        "--launcher", str(launcher_path),
        "--run-user", pwd.getpwuid(os.getuid()).pw_name,
        "--options-monitor-env-file", str(tmp_path / "absent.env"),
    ])
    install_paths = install_linux.build_paths(args)

    env_file = config_dir / "mino.env"
    if create_env_file:
        rendered_env = (
            env_file_content
            if env_file_content is not None
            else install_linux.render_env_file(install_paths)
        )
        env_file.write_text(rendered_env, encoding="utf-8")
        env_file.chmod(0o600)

    rendered_preflight_text, rendered_preflight_type, rendered_preflight_execs = (
        _render_real_preflight_unit(
            install_paths,
            storage_backend=preflight_unit_backend or storage_backend,
            feishu_notifications_enabled=feishu_notifications_enabled,
        )
    )
    rendered_api_text = install_linux.render_api_service_unit(
        install_paths,
        run_user="portfolio",
        require_feishu_agent=(storage_backend == "feishu" or feishu_notifications_enabled),
    )
    rendered_listener_text = install_linux.render_holdings_event_service_unit(
        install_paths,
        run_user="portfolio",
    )
    rendered_backup_text = install_linux.render_sqlite_backup_service_unit(
        install_paths,
        run_user="portfolio",
    )

    locks = tuple(str(tmp_path / f"lock-{i}") for i in range(3))
    for path in locks:
        Path(path).touch()
    monkeypatch.setattr(units, "JOB_LOCKS", locks)

    backup_lock = tmp_path / "optional-sqlite-backup.lock"
    if create_backup_lock:
        backup_lock.touch()
    monkeypatch.setattr(units, "OPTIONAL_JOB_LOCKS", (str(backup_lock),))

    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr(upgrade, "_PROC_ROOT", proc)

    calls: list[list[str]] = []
    forbidden: list[list[str]] = []
    case = SimpleNamespace(
        old=old,
        previous=previous,
        target=target,
        future=future,
        releases=releases,
        current=current,
        config=config_dir,
        config_file=config_file,
        env_file=env_file,
        runtime=runtime_dir,
        data_dir=data_dir,
        reports_dir=reports_dir,
        install_paths=install_paths,
        proc=proc,
        locks=locks,
        backup_lock=backup_lock,
        calls=calls,
        forbidden=forbidden,
        storage_backend=storage_backend,
        rendered_preflight_text=rendered_preflight_text,
        rendered_api_text=rendered_api_text,
        rendered_listener_text=rendered_listener_text,
        rendered_backup_text=rendered_backup_text,
        preflight_type=preflight_type_override or rendered_preflight_type,
        preflight_execs=list(rendered_preflight_execs),
        preflight_active="inactive",
        invocation="inv-before",
        show_invocation_provider=None,
        stale_preflight=False,
        preflight_journal_builder=None,
        listener_load_state=listener_load_state,
        listener_active=listener_active,
        listener_substate=listener_substate,
        listener_unit_file_state=listener_unit_file_state,
        web_installed=web_installed,
        web_active=web_active,
        web_substate=web_substate,
        web_failure=None,
        backup_installed=backup_installed,
        backup_active=backup_active,
        backup_job_busy=False,
        jobs_busy=False,
        failure=None,
        fail_once=False,
        timers={u: "active" for u in units.TIMERS},
    )
    case.timers[units.TIMERS[-1]] = "inactive"

    def _unit_exec_line(text: str) -> str:
        return next(
            line.split("=", 1)[1].strip()
            for line in text.splitlines()
            if line.startswith("ExecStart=")
        )

    api_exec = _unit_exec_line(rendered_api_text)
    listener_exec = _unit_exec_line(rendered_listener_text)
    backup_exec = _unit_exec_line(rendered_backup_text)

    def process_paths(target_path: Path) -> None:
        base_env = {
            "MINO_CONFIG_FILE": str(config_file),
            "MINO_DATA_DIR": str(data_dir),
            "MINO_REPORTS_DIR": str(reports_dir),
        }
        if proc_extra_env:
            base_env.update(proc_extra_env)
        env_bytes = "".join(f"{k}={v}\0" for k, v in base_env.items()).encode("utf-8")

        for pid, script in (
            ("100", "scripts/serve.py"),
            ("101", "scripts/mino.py"),
            ("102", "scripts/serve_web.py"),
        ):
            p = proc / pid
            p.mkdir(exist_ok=True)
            for name, dest in (
                ("cwd", target_path),
                ("exe", target_path / ".venv/bin/python"),
            ):
                link = p / name
                link.unlink(missing_ok=True)
                link.symlink_to(dest)
            (p / "fd").mkdir(exist_ok=True)
            (p / "maps").write_text("", encoding="utf-8")
            (p / "cmdline").write_bytes(
                f"{current / '.venv/bin/python'}\0{current / script}\0".encode("utf-8")
            )
            if pid == "100" and target_path == target and case.failure == "cmdline":
                (p / "cmdline").write_bytes(b"/usr/bin/python\0/tmp/wrong.py\0")
            if pid == "102" and target_path == target:
                if case.web_failure == "entry":
                    (p / "cmdline").write_bytes(b"/bad/python\0/bad/web.py\0")
                elif case.web_failure == "cwd":
                    (p / "cwd").unlink()
                    (p / "cwd").symlink_to(previous)
            (p / "environ").write_bytes(env_bytes)

    process_paths(previous)

    def _completed(command: list[str], stdout: str = "", code: int = 0):
        return subprocess.CompletedProcess(command, code, stdout, "")

    def _default_preflight_rows(invocation: str) -> list[dict]:
        rows: list[dict] = []
        if len(case.preflight_execs) >= 1:
            rows.extend(
                _journal_rows_for_pid(
                    "2001",
                    invocation,
                    _envelope_lines(
                        command="mino admin config doctor",
                        success=True,
                        data={"storage_backend": case.storage_backend, "issues": []},
                    ),
                )
            )
        if len(case.preflight_execs) >= 2:
            rows.extend(
                _journal_rows_for_pid(
                    "2002",
                    invocation,
                    _envelope_lines(
                        command="mino admin audit events status",
                        success=True,
                        data={"read_only": True, "sdk_available": True},
                    ),
                )
            )
        rows.append(
            {
                "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                "JOB_RESULT": "done",
                "INVOCATION_ID": invocation,
                "_PID": "1",
            }
        )
        return rows

    def run(command: list[str], **kwargs):
        calls.append(list(command))
        assert kwargs["timeout"] == 60
        if command[0] == "systemctl":
            action = command[1]
            names = command[2:]
            if action == "show":
                unit = names[0]
                if unit in units.LEGACY_ALL_UNITS:
                    return _completed(command, "LoadState=not-found\nActiveState=inactive\n")
                if "--property=InvocationID" in names:
                    shown = (
                        case.show_invocation_provider(case.invocation, current.resolve())
                        if case.show_invocation_provider is not None
                        else case.invocation
                    )
                    return _completed(command, shown + "\n")
                if unit == units.FEISHU_PREFLIGHT_SERVICE_NAME:
                    lines = [
                        "LoadState=loaded",
                        f"ActiveState={case.preflight_active}",
                        "SubState=dead",
                        f"Type={case.preflight_type}",
                        "UnitFileState=static",
                        f"WorkingDirectory={current}",
                    ]
                    for exec_cmd in case.preflight_execs:
                        lines.append(f"ExecStart={exec_cmd}")
                    return _completed(command, "\n".join(lines) + "\n")
                if unit == units.HOLDINGS_EVENT_SERVICE_NAME:
                    if case.listener_load_state in {"not-found", "masked"} and case.listener_active not in upgrade.BUSY:
                        return _completed(
                            command,
                            f"LoadState={case.listener_load_state}\n"
                            f"ActiveState={case.listener_active}\n"
                            f"SubState={case.listener_substate}\n"
                            "MainPID=0\n"
                            f"UnitFileState={case.listener_unit_file_state}\n"
                            "WorkingDirectory=\n"
                            "ExecStart=\n",
                        )
                    pid = "101" if case.listener_active == "active" else "0"
                    return _completed(
                        command,
                        f"LoadState={case.listener_load_state}\n"
                        f"ActiveState={case.listener_active}\n"
                        f"SubState={case.listener_substate}\n"
                        f"MainPID={pid}\n"
                        f"UnitFileState={case.listener_unit_file_state}\n"
                        f"WorkingDirectory={current}\n"
                        f"ExecStart={listener_exec}\n",
                    )
                if unit == units.WEB_SERVICE_NAME:
                    if not case.web_installed:
                        return _completed(
                            command,
                            "LoadState=not-found\nActiveState=inactive\nSubState=dead\n"
                            "MainPID=0\nUnitFileState=\nWorkingDirectory=\nExecStart=\n",
                        )
                    sub = case.web_substate or ("running" if case.web_active == "active" else "dead")
                    pid = "102" if case.web_active == "active" else "0"
                    return _completed(
                        command,
                        f"LoadState=loaded\nActiveState={case.web_active}\nSubState={sub}\n"
                        f"MainPID={pid}\nUnitFileState=disabled\n"
                        f"WorkingDirectory={current}\nExecStart=web\n",
                    )
                if unit in (*units.OPTIONAL_TIMERS, *units.OPTIONAL_JOBS):
                    if not case.backup_installed:
                        return _completed(
                            command,
                            "LoadState=not-found\nActiveState=inactive\nSubState=dead\n"
                            "MainPID=0\nUnitFileState=\nWorkingDirectory=\nExecStart=\n",
                        )
                    is_timer = unit in units.OPTIONAL_TIMERS
                    active = case.backup_active if is_timer else ("active" if case.backup_job_busy else "inactive")
                    uf_state = "enabled" if is_timer and case.backup_active == "active" else "disabled" if is_timer else "static"
                    return _completed(
                        command,
                        f"LoadState=loaded\nActiveState={active}\n"
                        f"SubState={'waiting' if is_timer else 'dead'}\n"
                        f"MainPID=0\nUnitFileState={uf_state}\n"
                        f"WorkingDirectory={current}\nExecStart={backup_exec}\n",
                    )
                if unit == units.API_SERVICE_NAME:
                    return _completed(
                        command,
                        "LoadState=loaded\nActiveState=active\nSubState=running\n"
                        "MainPID=100\nUnitFileState=enabled\n"
                        f"WorkingDirectory={current}\nExecStart={api_exec}\n",
                    )
                if unit in units.TIMERS:
                    uf = "disabled" if unit == units.TIMERS[-1] else "enabled"
                    return _completed(
                        command,
                        f"LoadState=loaded\nActiveState={case.timers[unit]}\nSubState=waiting\n"
                        f"MainPID=0\nUnitFileState={uf}\nWorkingDirectory={current}\nExecStart=timer\n",
                    )
                # Regular JOBS
                active = "active" if case.jobs_busy else "inactive"
                return _completed(
                    command,
                    f"LoadState=loaded\nActiveState={active}\nSubState=dead\n"
                    f"MainPID=0\nUnitFileState=static\nWorkingDirectory={current}\nExecStart=job\n",
                )
            if action in {"start", "stop"}:
                if (
                    case.failure == "restart"
                    and units.API_SERVICE_NAME in names
                    and action == "start"
                    and current.resolve() == target
                    and not case.fail_once
                ):
                    case.fail_once = True
                    return _completed(command, code=1)
                if units.WEB_SERVICE_NAME in names:
                    case.web_active = "active" if action == "start" else "inactive"
                if units.HOLDINGS_EVENT_SERVICE_NAME in names:
                    case.listener_active = "active" if action == "start" else "inactive"
                for unit in names:
                    if unit in units.TIMERS:
                        if case.failure == "timer" and action == "start" and current.resolve() == target:
                            return _completed(command, code=1)
                        case.timers[unit] = "active" if action == "start" else "inactive"
                    elif unit in units.OPTIONAL_TIMERS:
                        if case.failure == "timer" and action == "start" and current.resolve() == target:
                            return _completed(command, code=1)
                        case.backup_active = "active" if action == "start" else "inactive"
                if units.FEISHU_PREFLIGHT_SERVICE_NAME in names and not case.stale_preflight:
                    case.invocation = f"inv-{current.resolve().name}-{len(calls)}"
                if units.API_SERVICE_NAME in names and action == "start":
                    dest = previous if case.failure == "cwd" and current.resolve() == target else current.resolve()
                    process_paths(dest)
                return _completed(command)
        if command[0] == "journalctl":
            rows = (
                case.preflight_journal_builder(case.invocation, current.resolve())
                if case.preflight_journal_builder is not None
                else _default_preflight_rows(case.invocation)
            )
            return _completed(command, "\n".join(json.dumps(row) for row in rows))
        if command == [str(target / ".venv/bin/python"), "-I", "-m", "pip", "check"]:
            return _completed(command)
        forbidden.append(list(command))
        raise AssertionError(f"unexpected subprocess: {command}")

    def urlopen(url: str, **kwargs):
        assert url == "http://127.0.0.1:8765/health" and kwargs == {"timeout": 1}
        if case.failure == "health" and current.resolve() == target:
            raise OSError("fixture health unavailable")
        return io.BytesIO(b'{"success":true,"status":"ok"}')

    monkeypatch.setattr(upgrade.subprocess, "run", run)
    monkeypatch.setattr(upgrade, "urlopen", urlopen)
    clock = [0.0]
    monkeypatch.setattr(upgrade.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(upgrade.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))

    case.arguments = {
        "current_link": current,
        "release_dir": target,
        "config_dir": config_dir,
        "runtime_dir": runtime_dir,
    }
    case.preview = lambda: upgrade.activate_release(**case.arguments)
    case.apply = lambda digest: upgrade.activate_release(
        **case.arguments,
        apply=True,
        confirm=True,
        expected_plan_sha256=digest,
    )
    return case


def _listener_lifecycle_commands(calls: list[list[str]]) -> list[list[str]]:
    return [
        cmd
        for cmd in calls
        if cmd[:2] in (["systemctl", "start"], ["systemctl", "stop"])
        and units.HOLDINGS_EVENT_SERVICE_NAME in cmd[2:]
    ]


# =====================================================================
# 1. SQLite Preview & Confirmed Activation (listener disabled/inactive)
# =====================================================================


@pytest.mark.parametrize(
    "load_state,unit_file_state,notifications_enabled",
    [
        ("loaded", "disabled", False),
        ("loaded", "disabled", True),
        ("loaded", "static", False),
        ("masked", "masked", False),
        ("not-found", "", False),
    ],
)
def test_sqlite_preview_and_apply_with_disabled_inactive_listener(
    tmp_path,
    monkeypatch,
    capsys,
    load_state,
    unit_file_state,
    notifications_enabled,
):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        feishu_notifications_enabled=notifications_enabled,
        listener_load_state=load_state,
        listener_active="inactive",
        listener_substate="dead",
        listener_unit_file_state=unit_file_state,
    )
    # Verify real installer rendered Type=oneshot with strictly 1 ExecStart for SQLite
    assert "Type=oneshot\n" in c.rendered_preflight_text
    assert len(c.preflight_execs) == 1
    assert "admin config doctor" in c.preflight_execs[0]
    assert "events status" not in c.rendered_preflight_text

    argv = [
        "admin", "service", "upgrade",
        "--current-link", str(c.current),
        "--release-dir", str(c.target),
        "--config-dir", str(c.config),
        "--runtime-dir", str(c.runtime),
        "--json",
    ]
    assert mino.main(argv) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["success"] is True
    assert preview["status"] == "dry_run"
    assert preview["plan"]["storage_backend"] == "sqlite"
    assert preview["plan"]["required_services"] == [units.API_SERVICE_NAME]
    assert preview["plan"]["preflight_expected_commands"] == 1
    assert c.current.resolve() == c.previous
    assert _listener_lifecycle_commands(c.calls) == []

    assert (
        mino.main([
            *argv,
            "--apply",
            "--confirm",
            "--expected-plan-sha256",
            preview["plan_sha256"],
        ])
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["success"] is True
    assert result["status"] == "upgraded"
    assert result["timers_restored"] is True
    assert result["preflight"]["ok"] is True
    assert result["preflight"]["command_pids"] == ["2001"]
    assert result["preflight"]["expected_commands"] == 1
    assert list(result["acceptance"]["service_states"]) == [units.API_SERVICE_NAME]
    assert units.HOLDINGS_EVENT_SERVICE_NAME not in result["acceptance"]["service_states"]
    assert c.current.resolve() == c.target
    assert not c.old.exists()
    assert c.previous.is_dir() and c.target.is_dir() and c.future.is_dir()
    assert _listener_lifecycle_commands(c.calls) == []
    assert c.listener_active == "inactive"
    assert stat.S_IMODE(c.env_file.lstat().st_mode) == 0o600
    assert c.forbidden == []


# =====================================================================
# 2. SQLite Abnormal Listener Handling (never start listener)
# =====================================================================


@pytest.mark.parametrize(
    "active_state,substate,unit_file_state",
    [
        ("active", "running", "enabled"),
        ("active", "running", "disabled"),
        ("activating", "auto-restart", "disabled"),
        ("deactivating", "stop-sigterm", "disabled"),
        ("reloading", "reload", "disabled"),
        ("failed", "failed", "disabled"),
        ("inactive", "dead", "enabled"),
        ("inactive", "dead", "enabled-runtime"),
    ],
)
def test_sqlite_abnormal_listener_blocks_preview_without_mutations(
    tmp_path,
    monkeypatch,
    active_state,
    substate,
    unit_file_state,
):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        listener_load_state="loaded",
        listener_active=active_state,
        listener_substate=substate,
        listener_unit_file_state=unit_file_state,
    )
    with pytest.raises(ValueError, match="mino-holdings-event-listener.service"):
        c.preview()
    assert c.current.resolve() == c.previous
    assert not any(cmd[:2] in (["systemctl", "stop"], ["systemctl", "start"]) for cmd in c.calls)


def test_sqlite_listener_started_during_pip_check_blocks_before_switch(tmp_path, monkeypatch):
    c = create_managed_deployment(tmp_path, monkeypatch, storage_backend="sqlite")
    digest = c.preview()["plan_sha256"]
    orig_run = upgrade._run

    def _run_with_listener_race(cmd):
        out = orig_run(cmd)
        if cmd[-2:] == ["pip", "check"]:
            c.listener_active = "active"
            c.listener_substate = "running"
        return out

    monkeypatch.setattr(upgrade, "_run", _run_with_listener_race)
    result = c.apply(digest)
    assert result["success"] is False
    assert result["status"] == "activation_failed"
    assert result["timers_restored"] is True
    assert c.current.resolve() == c.previous
    assert c.old.is_dir()
    assert _listener_lifecycle_commands(c.calls) == []
    assert not any(
        cmd[:2] == ["systemctl", "stop"] and units.API_SERVICE_NAME in cmd[2:]
        for cmd in c.calls
    )


# =====================================================================
# 3. SQLite Web Start/Stop Combinations per Contract
# =====================================================================


@pytest.mark.parametrize(
    "web_installed,web_active",
    [
        (False, "inactive"),
        (True, "inactive"),
        (True, "active"),
    ],
)
def test_sqlite_web_lifecycle_combinations_match_contract_and_never_start_listener(
    tmp_path,
    monkeypatch,
    web_installed,
    web_active,
):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        web_installed=web_installed,
        web_active=web_active,
    )
    preview = c.preview()
    result = c.apply(preview["plan_sha256"])
    assert result["success"] is True and result["status"] == "upgraded"
    expected_web = [units.WEB_SERVICE_NAME] if web_active == "active" else []
    assert result["active_optional_services"] == expected_web
    assert (units.WEB_SERVICE_NAME in result["acceptance"]["service_states"]) == bool(expected_web)
    for action in ("stop", "start"):
        action_calls = [cmd for cmd in c.calls if cmd[:2] == ["systemctl", action]]
        assert any(units.WEB_SERVICE_NAME in cmd[2:] for cmd in action_calls) == bool(expected_web)
    assert _listener_lifecycle_commands(c.calls) == []


@pytest.mark.parametrize("web_failure", ["cwd", "entry"])
def test_sqlite_web_failure_rolls_back_api_and_web_without_starting_listener(
    tmp_path,
    monkeypatch,
    web_failure,
):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        web_installed=True,
        web_active="active",
    )
    c.web_failure = web_failure
    preview = c.preview()
    result = c.apply(preview["plan_sha256"])
    assert result["success"] is False
    assert result["status"] == "activation_failed_restored"
    assert result["timers_restored"] is True
    assert result["rollback_preflight"]["ok"] is True
    assert result["rollback_preflight"]["expected_commands"] == 1
    assert set(result["rollback_acceptance"]["service_states"]) == {
        units.API_SERVICE_NAME,
        units.WEB_SERVICE_NAME,
    }
    assert c.current.resolve() == c.previous
    assert c.web_active == "active"
    assert c.old.is_dir()
    assert _listener_lifecycle_commands(c.calls) == []


@pytest.mark.parametrize("state", ["activating", "deactivating", "reloading"])
def test_sqlite_web_transitional_state_blocks_preview(tmp_path, monkeypatch, state):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        web_installed=True,
        web_active=state,
    )
    with pytest.raises(ValueError, match="optional PM worker"):
        c.preview()
    assert _listener_lifecycle_commands(c.calls) == []


# =====================================================================
# 4. Type=oneshot & Strict Journalctl JSON Verification + Rollback
# =====================================================================


def test_preflight_non_oneshot_type_blocks_preview(tmp_path, monkeypatch):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        preflight_type_override="simple",
    )
    with pytest.raises(ValueError, match="Type=oneshot"):
        c.preview()
    assert not any(cmd[:2] in (["systemctl", "stop"], ["systemctl", "start"]) for cmd in c.calls)


def test_sqlite_stale_two_exec_preflight_unit_blocks_preview(tmp_path, monkeypatch):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        preflight_unit_backend="feishu",
    )
    assert len(c.preflight_execs) == 2
    with pytest.raises(ValueError, match="ExecStart count"):
        c.preview()


def test_feishu_single_exec_preflight_unit_blocks_preview(tmp_path, monkeypatch):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="feishu",
        feishu_notifications_enabled=True,
        listener_active="active",
        listener_substate="running",
        listener_unit_file_state="enabled",
        preflight_unit_backend="sqlite",
    )
    assert len(c.preflight_execs) == 1
    with pytest.raises(ValueError, match="ExecStart count"):
        c.preview()


@pytest.mark.parametrize(
    "bad_mode",
    [
        "zero_commands",
        "two_commands_on_sqlite",
        "top_level_false_with_nested_true",
        "bare_legacy_fragment",
        "truncated_json",
        "string_true",
        "status_error",
        "missing_done",
        "wrong_done_invocation",
    ],
)
def test_sqlite_preflight_strict_json_failures_roll_back_cleanly(
    tmp_path,
    monkeypatch,
    bad_mode,
):
    c = create_managed_deployment(tmp_path, monkeypatch, storage_backend="sqlite")
    preview = c.preview()

    def _journal(inv: str, resolved_target: Path) -> list[dict]:
        # Fail on target activation; succeed cleanly on rollback to previous
        if resolved_target != c.target:
            return [
                *_journal_rows_for_pid(
                    "2099",
                    inv,
                    _envelope_lines(command="mino admin config doctor", success=True),
                ),
                {
                    "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                    "JOB_RESULT": "done",
                    "INVOCATION_ID": inv,
                },
            ]
        done = {
            "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
            "JOB_RESULT": "done",
            "INVOCATION_ID": inv,
        }
        if bad_mode == "zero_commands":
            return [done]
        if bad_mode == "two_commands_on_sqlite":
            return [
                *_journal_rows_for_pid("2001", inv, _envelope_lines(command="c1", success=True)),
                *_journal_rows_for_pid("2002", inv, _envelope_lines(command="c2", success=True)),
                done,
            ]
        if bad_mode == "top_level_false_with_nested_true":
            return [
                *_journal_rows_for_pid(
                    "2001",
                    inv,
                    _envelope_lines(
                        command="mino admin config doctor",
                        success=False,
                        status="error",
                        data={"nested": {"success": True, "other": 1}},
                        error={"code": "FAIL", "message": "bad"},
                    ),
                ),
                done,
            ]
        if bad_mode == "bare_legacy_fragment":
            return [
                {"_PID": "2001", "_SYSTEMD_INVOCATION_ID": inv, "MESSAGE": '"success": true,'},
                done,
            ]
        if bad_mode == "truncated_json":
            return [
                *_journal_rows_for_pid("2001", inv, ["{", '  "success": true,']),
                done,
            ]
        if bad_mode == "string_true":
            return [
                *_journal_rows_for_pid("2001", inv, ['{"success": "true", "status": "ok"}']),
                done,
            ]
        if bad_mode == "status_error":
            return [
                *_journal_rows_for_pid("2001", inv, ['{"success": true, "status": "error"}']),
                done,
            ]
        if bad_mode == "missing_done":
            return _journal_rows_for_pid(
                "2001", inv, _envelope_lines(command="mino admin config doctor", success=True)
            )
        # wrong_done_invocation
        return [
            *_journal_rows_for_pid(
                "2001", inv, _envelope_lines(command="mino admin config doctor", success=True)
            ),
            {
                "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                "JOB_RESULT": "done",
                "INVOCATION_ID": "inv-other",
            },
        ]

    c.preflight_journal_builder = _journal
    result = c.apply(preview["plan_sha256"])
    assert result["success"] is False
    assert result["status"] == "activation_failed_restored"
    assert result["rollback_preflight"]["ok"] is True
    assert result["rollback_acceptance"]["ok"] is True
    assert result["timers_restored"] is True
    assert c.current.resolve() == c.previous
    assert c.old.is_dir()
    assert "post_upgrade_cleanup" not in result
    assert _listener_lifecycle_commands(c.calls) == []


def test_sqlite_preflight_allows_stderr_warning_around_single_valid_json_block(
    tmp_path,
    monkeypatch,
):
    c = create_managed_deployment(tmp_path, monkeypatch, storage_backend="sqlite")
    preview = c.preview()

    def _journal(inv: str, _resolved: Path) -> list[dict]:
        lines = [
            "WARNING third_party: harmless deprecation",
            *_envelope_lines(command="mino admin config doctor", success=True),
        ]
        return [
            *_journal_rows_for_pid("2001", inv, lines),
            {
                "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                "JOB_RESULT": "done",
                "INVOCATION_ID": inv,
            },
        ]

    c.preflight_journal_builder = _journal
    result = c.apply(preview["plan_sha256"])
    assert result["success"] is True
    assert result["status"] == "upgraded"
    assert _listener_lifecycle_commands(c.calls) == []


@pytest.mark.parametrize("failure", ["restart", "health", "cwd", "cmdline"])
def test_sqlite_runtime_failures_roll_back_and_never_start_listener(
    tmp_path,
    monkeypatch,
    failure,
):
    c = create_managed_deployment(tmp_path, monkeypatch, storage_backend="sqlite")
    preview = c.preview()
    c.failure = failure
    result = c.apply(preview["plan_sha256"])
    assert result["success"] is False
    assert result["status"] == "activation_failed_restored"
    assert result["rollback_preflight"]["ok"] is True
    assert result["rollback_acceptance"]["ok"] is True
    assert result["timers_restored"] is True
    assert c.current.resolve() == c.previous
    assert c.old.is_dir()
    assert _listener_lifecycle_commands(c.calls) == []


def test_sqlite_rollback_preflight_failure_leaves_timers_paused_and_no_listener(
    tmp_path,
    monkeypatch,
):
    c = create_managed_deployment(tmp_path, monkeypatch, storage_backend="sqlite")
    preview = c.preview()
    c.stale_preflight = True
    result = c.apply(preview["plan_sha256"])
    assert result["success"] is False
    assert result["status"] == "rollback_failed"
    assert result["timers_restored"] is False
    assert all(state == "inactive" for state in c.timers.values())
    assert c.backup_active == "inactive"
    assert c.old.is_dir()
    assert _listener_lifecycle_commands(c.calls) == []


# =====================================================================
# 5. Lock Semantics, Backup Rollback, 0600 mino.env & Backend Conflicts
# =====================================================================


def test_sqlite_locks_use_o_rdonly_nofollow_and_held_backup_lock_blocks(
    tmp_path,
    monkeypatch,
):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        backup_installed=True,
        backup_active="active",
        create_backup_lock=True,
    )
    opened_flags: list[tuple[str, int]] = []
    real_open = os.open

    def _spy_open(path, flags, *args, **kwargs):
        opened_flags.append((str(path), flags))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(upgrade.os, "open", _spy_open)
    preview = c.preview()
    with c.backup_lock.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = c.apply(preview["plan_sha256"])

    assert result["success"] is False
    assert result["timers_restored"] is True
    assert c.backup_active == "active"
    assert c.current.resolve() == c.previous
    assert _listener_lifecycle_commands(c.calls) == []
    lock_opens = [
        flags
        for path, flags in opened_flags
        if path in (*c.locks, str(c.backup_lock))
    ]
    assert lock_opens
    for flags in lock_opens:
        assert (flags & os.O_ACCMODE) == os.O_RDONLY
        assert bool(flags & os.O_NOFOLLOW)


def test_sqlite_backend_from_0600_mino_env_override_preserves_mode(tmp_path, monkeypatch):
    config_file = tmp_path / "etc" / "config.yaml"
    data_dir = tmp_path / "runtime" / "data"
    reports_dir = tmp_path / "runtime" / "reports"
    env_text = "\n".join([
        f"MINO_CONFIG_FILE={config_file}",
        f"MINO_DATA_DIR={data_dir}",
        f"MINO_REPORTS_DIR={reports_dir}",
        "MINO_STORAGE_BACKEND=sqlite",
        "",
    ])
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        config_yaml_override={"nav": {"accounts": ["acct-a"]}},
        env_file_content=env_text,
        proc_extra_env={"MINO_STORAGE_BACKEND": "sqlite"},
    )
    assert stat.S_IMODE(c.env_file.lstat().st_mode) == 0o600
    preview = c.preview()
    assert preview["plan"]["storage_backend"] == "sqlite"
    assert preview["plan"]["required_services"] == [units.API_SERVICE_NAME]
    result = c.apply(preview["plan_sha256"])
    assert result["success"] is True and result["status"] == "upgraded"
    assert stat.S_IMODE(c.env_file.lstat().st_mode) == 0o600
    assert _listener_lifecycle_commands(c.calls) == []


@pytest.mark.parametrize(
    "case_kind,expected_match",
    [
        ("conflicting_env_backend", "conflicting configuration env keys"),
        ("invalid_yaml_backend", "unsupported storage.backend"),
        ("whitespace_env_backend", "unsupported storage.backend"),
        ("dotted_yaml_backend", "unsupported dotted YAML key"),
        ("running_api_backend_mismatch", "running Mino storage backend does not match"),
        ("env_config_file_mismatch", "conflicts with config-dir"),
    ],
)
def test_backend_resolution_conflicts_fail_closed(
    tmp_path,
    monkeypatch,
    case_kind,
    expected_match,
):
    config_file = tmp_path / "etc" / "config.yaml"
    data_dir = tmp_path / "runtime" / "data"
    reports_dir = tmp_path / "runtime" / "reports"

    yaml_override = None
    env_content = None
    proc_extra = None

    if case_kind == "conflicting_env_backend":
        env_content = (
            f"MINO_CONFIG_FILE={config_file}\n"
            "MINO_STORAGE_BACKEND=sqlite\n"
            "PM_STORAGE_BACKEND=feishu\n"
        )
    elif case_kind == "invalid_yaml_backend":
        yaml_override = {"storage": {"backend": "postgres"}}
    elif case_kind == "whitespace_env_backend":
        env_content = f"MINO_CONFIG_FILE={config_file}\nMINO_STORAGE_BACKEND=   \n"
    elif case_kind == "dotted_yaml_backend":
        yaml_override = {"storage.backend": "sqlite"}
    elif case_kind == "running_api_backend_mismatch":
        proc_extra = {"MINO_STORAGE_BACKEND": "feishu"}
    elif case_kind == "env_config_file_mismatch":
        other_cfg = tmp_path / "other.yaml"
        other_cfg.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")
        env_content = f"MINO_CONFIG_FILE={other_cfg}\nMINO_DATA_DIR={data_dir}\nMINO_REPORTS_DIR={reports_dir}\n"

    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        config_yaml_override=yaml_override,
        env_file_content=env_content,
        proc_extra_env=proc_extra,
    )
    with pytest.raises(ValueError, match=expected_match):
        c.preview()
    assert not any(cmd[:2] in (["systemctl", "stop"], ["systemctl", "start"]) for cmd in c.calls)


def test_sqlite_listener_started_during_accept_triggers_rollback_without_touching_listener(
    tmp_path,
    monkeypatch,
):
    c = create_managed_deployment(tmp_path, monkeypatch, storage_backend="sqlite")
    digest = c.preview()["plan_sha256"]
    orig_urlopen = upgrade.urlopen
    tripped = [False]

    def _urlopen_with_listener_intrusion(url, **kwargs):
        if c.current.resolve() == c.target and not tripped[0]:
            tripped[0] = True
            c.listener_active = "active"
            c.listener_substate = "running"
            raise OSError("wait one poll")
        return orig_urlopen(url, **kwargs)

    # Restore listener inactive before rollback acceptance so compensation verifies cleanly
    orig_switch = upgrade._switch

    def _switch_spy(link, dest):
        orig_switch(link, dest)
        if dest == c.previous:
            c.listener_active = "inactive"
            c.listener_substate = "dead"

    monkeypatch.setattr(upgrade, "urlopen", _urlopen_with_listener_intrusion)
    monkeypatch.setattr(upgrade, "_switch", _switch_spy)
    result = c.apply(digest)
    assert result["success"] is False
    assert result["status"] == "activation_failed_restored"
    assert c.current.resolve() == c.previous
    assert result["timers_restored"] is True
    assert _listener_lifecycle_commands(c.calls) == []


def test_sqlite_web_started_during_pip_check_blocks_before_switch(tmp_path, monkeypatch):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="sqlite",
        web_installed=True,
        web_active="inactive",
    )
    digest = c.preview()["plan_sha256"]
    orig_run = upgrade._run

    def _run_with_web_race(cmd):
        out = orig_run(cmd)
        if cmd[-2:] == ["pip", "check"]:
            c.web_active = "active"
        return out

    monkeypatch.setattr(upgrade, "_run", _run_with_web_race)
    result = c.apply(digest)
    assert result["success"] is False
    assert result["status"] == "activation_failed"
    assert result["timers_restored"] is True
    assert c.current.resolve() == c.previous
    assert _listener_lifecycle_commands(c.calls) == []
    assert not any(
        cmd[:2] == ["systemctl", "stop"] and units.API_SERVICE_NAME in cmd[2:]
        for cmd in c.calls
    )


# =====================================================================
# 6. Feishu Dual-Service Behavior Remains Unchanged
# =====================================================================


def test_feishu_dual_service_and_strict_two_command_preflight_unchanged(
    tmp_path,
    monkeypatch,
):
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend="feishu",
        feishu_notifications_enabled=True,
        listener_load_state="loaded",
        listener_active="active",
        listener_substate="running",
        listener_unit_file_state="enabled",
    )
    assert "Type=oneshot\n" in c.rendered_preflight_text
    assert len(c.preflight_execs) == 2

    preview = c.preview()
    assert preview["plan"]["storage_backend"] == "feishu"
    assert preview["plan"]["required_services"] == [
        units.API_SERVICE_NAME,
        units.HOLDINGS_EVENT_SERVICE_NAME,
    ]
    assert preview["plan"]["preflight_expected_commands"] == 2

    result = c.apply(preview["plan_sha256"])
    assert result["success"] is True and result["status"] == "upgraded"
    assert result["preflight"]["command_pids"] == ["2001", "2002"]
    assert result["preflight"]["expected_commands"] == 2
    assert set(result["acceptance"]["service_states"]) == {
        units.API_SERVICE_NAME,
        units.HOLDINGS_EVENT_SERVICE_NAME,
    }
    assert any(
        cmd[:2] == ["systemctl", "start"]
        and units.HOLDINGS_EVENT_SERVICE_NAME in cmd[2:]
        for cmd in c.calls
    )


def test_feishu_blocks_when_listener_inactive_or_preflight_not_two_commands(
    tmp_path,
    monkeypatch,
):
    # 1. Inactive listener still blocks Feishu preview
    c_inactive = create_managed_deployment(
        tmp_path / "inactive",
        monkeypatch,
        storage_backend="feishu",
        feishu_notifications_enabled=True,
        listener_load_state="loaded",
        listener_active="inactive",
        listener_substate="dead",
        listener_unit_file_state="disabled",
    )
    with pytest.raises(ValueError, match="both existing PM workers running"):
        c_inactive.preview()

    # 2. 1-command or 3-command journalctl output fails Feishu preflight and rolls back
    for count in (1, 3):
        c_bad = create_managed_deployment(
            tmp_path / f"count-{count}",
            monkeypatch,
            storage_backend="feishu",
            feishu_notifications_enabled=True,
            listener_load_state="loaded",
            listener_active="active",
            listener_substate="running",
            listener_unit_file_state="enabled",
        )
        preview = c_bad.preview()

        def _make_journal(n):
            def _journal(inv: str, resolved: Path) -> list[dict]:
                pid_count = n if resolved == c_bad.target else 2
                rows = []
                for idx in range(pid_count):
                    rows.extend(
                        _journal_rows_for_pid(
                            str(3000 + idx),
                            inv,
                            _envelope_lines(command=f"cmd-{idx}", success=True),
                        )
                    )
                rows.append(
                    {
                        "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                        "JOB_RESULT": "done",
                        "INVOCATION_ID": inv,
                    }
                )
                return rows
            return _journal

        c_bad.preflight_journal_builder = _make_journal(count)
        res = c_bad.apply(preview["plan_sha256"])
        assert res["success"] is False
        assert res["status"] == "activation_failed_restored"
        assert c_bad.current.resolve() == c_bad.previous


# =====================================================================
# 7. R2 Regressions: Strict Per-PID Single JSON & Oneshot Invocation Lifecycle
# =====================================================================


@pytest.mark.parametrize("backend", ["sqlite", "feishu"])
@pytest.mark.parametrize(
    "mixed_kind",
    [
        "pretty_success_then_inline_failure",
        "inline_success_then_pretty_success",
        "truncated_parent_then_pretty_success",
        "same_line_concatenated_json",
        "stray_json_fragment_before_success",
        "inline_json_in_error_prefix_before_success",
    ],
)
def test_r2_preflight_rejects_mixed_duplicate_or_truncated_same_pid_output_and_rolls_back(
    tmp_path,
    monkeypatch,
    backend,
    mixed_kind,
):
    is_feishu = backend == "feishu"
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend=backend,
        feishu_notifications_enabled=is_feishu,
        listener_load_state="loaded",
        listener_active="active" if is_feishu else "inactive",
        listener_substate="running" if is_feishu else "dead",
        listener_unit_file_state="enabled" if is_feishu else "disabled",
    )
    preview = c.preview()

    def _bad_lines() -> list[str]:
        pretty_ok = _envelope_lines(command="mino admin config doctor", success=True)
        if mixed_kind == "pretty_success_then_inline_failure":
            return [*pretty_ok, '{"success": false, "status": "error"}']
        if mixed_kind == "inline_success_then_pretty_success":
            return ['{"success": true, "status": "ok"}', *pretty_ok]
        if mixed_kind == "truncated_parent_then_pretty_success":
            return ['{"success": false, "data":', *pretty_ok]
        if mixed_kind == "same_line_concatenated_json":
            return ['{"success": true, "status": "ok"}{"success": false}']
        if mixed_kind == "stray_json_fragment_before_success":
            return ['"extra_key": false,', *pretty_ok]
        return ['ERROR payload={"success": false}', *pretty_ok]

    def _journal(inv: str, resolved: Path) -> list[dict]:
        done = {
            "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
            "JOB_RESULT": "done",
            "INVOCATION_ID": inv,
        }
        if resolved != c.target:
            rows = _journal_rows_for_pid(
                "4001", inv, _envelope_lines(command="mino admin config doctor", success=True)
            )
            if is_feishu:
                rows.extend(
                    _journal_rows_for_pid(
                        "4002", inv, _envelope_lines(command="mino admin audit events status", success=True)
                    )
                )
            rows.append(done)
            return rows
        rows = _journal_rows_for_pid("4001", inv, _bad_lines())
        if is_feishu:
            rows.extend(
                _journal_rows_for_pid(
                    "4002", inv, _envelope_lines(command="mino admin audit events status", success=True)
                )
            )
        rows.append(done)
        return rows

    c.preflight_journal_builder = _journal
    res = c.apply(preview["plan_sha256"])
    assert res["success"] is False
    assert res["status"] == "activation_failed_restored"
    assert res["rollback_preflight"]["ok"] is True
    assert res["timers_restored"] is True
    assert c.current.resolve() == c.previous
    assert c.old.is_dir()
    if not is_feishu:
        assert _listener_lifecycle_commands(c.calls) == []


@pytest.mark.parametrize("backend", ["sqlite", "feishu"])
@pytest.mark.parametrize("json_style", ["pretty", "single_line"])
def test_r2_preflight_allows_plain_warnings_around_single_complete_json(
    tmp_path,
    monkeypatch,
    backend,
    json_style,
):
    is_feishu = backend == "feishu"
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend=backend,
        feishu_notifications_enabled=is_feishu,
        listener_load_state="loaded",
        listener_active="active" if is_feishu else "inactive",
        listener_substate="running" if is_feishu else "dead",
        listener_unit_file_state="enabled" if is_feishu else "disabled",
    )
    preview = c.preview()

    def _wrapped(cmd_name: str) -> list[str]:
        body = (
            _envelope_lines(command=cmd_name, success=True)
            if json_style == "pretty"
            else [json.dumps({"version": "1.0", "success": True, "status": "ok", "meta": {"command": cmd_name}})]
        )
        return [
            "/opt/mino/lib/pkg.py:12: DeprecationWarning: legacy API",
            *body,
            "WARNING third_party: trailing plain diagnostic note",
        ]

    def _journal(inv: str, _resolved: Path) -> list[dict]:
        rows = _journal_rows_for_pid("4101", inv, _wrapped("mino admin config doctor"))
        if is_feishu:
            rows.extend(_journal_rows_for_pid("4102", inv, _wrapped("mino admin audit events status")))
        rows.append(
            {
                "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                "JOB_RESULT": "done",
                "INVOCATION_ID": inv,
            }
        )
        return rows

    c.preflight_journal_builder = _journal
    res = c.apply(preview["plan_sha256"])
    assert res["success"] is True
    assert res["status"] == "upgraded"
    if not is_feishu:
        assert _listener_lifecycle_commands(c.calls) == []


@pytest.mark.parametrize("backend", ["sqlite", "feishu"])
def test_r2_oneshot_empty_show_invocation_id_passes_forward_and_rollback(
    tmp_path,
    monkeypatch,
    backend,
):
    is_feishu = backend == "feishu"

    # 1. Forward upgrade succeeds even when systemd clears oneshot InvocationID (show returns "")
    c_ok = create_managed_deployment(
        tmp_path / "forward",
        monkeypatch,
        storage_backend=backend,
        feishu_notifications_enabled=is_feishu,
        listener_load_state="loaded",
        listener_active="active" if is_feishu else "inactive",
        listener_substate="running" if is_feishu else "dead",
        listener_unit_file_state="enabled" if is_feishu else "disabled",
    )
    c_ok.show_invocation_provider = lambda _inv, _resolved: ""
    preview = c_ok.preview()
    res = c_ok.apply(preview["plan_sha256"])
    assert res["success"] is True
    assert res["status"] == "upgraded"
    assert res["preflight"]["ok"] is True
    assert res["preflight"]["invocation_id"] == c_ok.invocation
    assert res["timers_restored"] is True
    if not is_feishu:
        assert _listener_lifecycle_commands(c_ok.calls) == []

    # 2. Rollback after health failure also succeeds cleanly when show returns "" on both runs
    c_rb = create_managed_deployment(
        tmp_path / "rollback",
        monkeypatch,
        storage_backend=backend,
        feishu_notifications_enabled=is_feishu,
        listener_load_state="loaded",
        listener_active="active" if is_feishu else "inactive",
        listener_substate="running" if is_feishu else "dead",
        listener_unit_file_state="enabled" if is_feishu else "disabled",
    )
    c_rb.show_invocation_provider = lambda _inv, _resolved: ""
    c_rb.failure = "health"
    preview_rb = c_rb.preview()
    res_rb = c_rb.apply(preview_rb["plan_sha256"])
    assert res_rb["success"] is False
    assert res_rb["status"] == "activation_failed_restored"
    assert res_rb["preflight"]["ok"] is True
    assert res_rb["rollback_preflight"]["ok"] is True
    assert res_rb["rollback_preflight"]["invocation_id"] != res_rb["preflight"]["invocation_id"]
    assert res_rb["rollback_acceptance"]["ok"] is True
    assert res_rb["timers_restored"] is True
    assert c_rb.current.resolve() == c_rb.previous
    if not is_feishu:
        assert _listener_lifecycle_commands(c_rb.calls) == []


@pytest.mark.parametrize("backend", ["sqlite", "feishu"])
def test_r2_oneshot_empty_show_rollback_rejects_replayed_forward_invocation(
    tmp_path,
    monkeypatch,
    backend,
):
    is_feishu = backend == "feishu"
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend=backend,
        feishu_notifications_enabled=is_feishu,
        listener_load_state="loaded",
        listener_active="active" if is_feishu else "inactive",
        listener_substate="running" if is_feishu else "dead",
        listener_unit_file_state="enabled" if is_feishu else "disabled",
    )
    c.show_invocation_provider = lambda _inv, _resolved: ""
    c.failure = "health"
    first_inv = [None]

    def _journal(inv: str, resolved: Path) -> list[dict]:
        if resolved == c.target:
            first_inv[0] = inv
            used_inv = inv
        else:
            # Rollback replays stale forward invocation ID even though show is ""
            used_inv = first_inv[0]
        rows = _journal_rows_for_pid(
            "4201", used_inv, _envelope_lines(command="mino admin config doctor", success=True)
        )
        if is_feishu:
            rows.extend(
                _journal_rows_for_pid(
                    "4202", used_inv, _envelope_lines(command="mino admin audit events status", success=True)
                )
            )
        rows.append(
            {
                "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                "JOB_RESULT": "done",
                "INVOCATION_ID": used_inv,
            }
        )
        return rows

    c.preflight_journal_builder = _journal
    res = c.apply(c.preview()["plan_sha256"])
    assert res["success"] is False
    assert res["status"] == "rollback_failed"
    assert res["timers_restored"] is False
    if not is_feishu:
        assert _listener_lifecycle_commands(c.calls) == []


@pytest.mark.parametrize("backend", ["sqlite", "feishu"])
@pytest.mark.parametrize(
    "bad_completion",
    [
        "unattributed_done_cannot_mask_attributed_failed",
        "unattributed_done_before_command_output",
        "unattributed_done_ambiguous_with_previous_invocation",
        "unattributed_failed_with_attributed_done",
        "show_invocation_conflicts_with_journal",
        "ambiguous_two_fresh_journal_invocations_when_show_empty",
        "foreign_attributed_done_present",
    ],
)
def test_r2_preflight_completion_conflicts_and_ambiguities_fail_closed_and_roll_back(
    tmp_path,
    monkeypatch,
    backend,
    bad_completion,
):
    is_feishu = backend == "feishu"
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend=backend,
        feishu_notifications_enabled=is_feishu,
        listener_load_state="loaded",
        listener_active="active" if is_feishu else "inactive",
        listener_substate="running" if is_feishu else "dead",
        listener_unit_file_state="enabled" if is_feishu else "disabled",
    )
    preview = c.preview()

    def _ok_cmd_rows(inv: str, pid_base: int) -> list[dict]:
        rows = _journal_rows_for_pid(
            str(pid_base), inv, _envelope_lines(command="mino admin config doctor", success=True)
        )
        if is_feishu:
            rows.extend(
                _journal_rows_for_pid(
                    str(pid_base + 1), inv, _envelope_lines(command="mino admin audit events status", success=True)
                )
            )
        return rows

    if bad_completion == "show_invocation_conflicts_with_journal":
        c.show_invocation_provider = (
            lambda inv, resolved: "inv-conflicting-show" if resolved == c.target else inv
        )
    elif bad_completion == "ambiguous_two_fresh_journal_invocations_when_show_empty":
        c.show_invocation_provider = lambda _inv, _resolved: ""

    def _journal(inv: str, resolved: Path) -> list[dict]:
        if resolved != c.target:
            return [
                *_ok_cmd_rows(inv, 4500),
                {
                    "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                    "JOB_RESULT": "done",
                    "INVOCATION_ID": inv,
                },
            ]
        if bad_completion == "unattributed_done_cannot_mask_attributed_failed":
            return [
                {"UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME, "JOB_RESULT": "done"},
                *_ok_cmd_rows(inv, 4300),
                {
                    "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                    "JOB_RESULT": "failed",
                    "INVOCATION_ID": inv,
                },
            ]
        if bad_completion == "unattributed_done_before_command_output":
            return [
                {"UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME, "JOB_RESULT": "done"},
                *_ok_cmd_rows(inv, 4310),
            ]
        if bad_completion == "unattributed_done_ambiguous_with_previous_invocation":
            return [
                *_ok_cmd_rows("inv-before", 4320),
                *_ok_cmd_rows(inv, 4330),
                {"UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME, "JOB_RESULT": "done"},
            ]
        if bad_completion == "unattributed_failed_with_attributed_done":
            return [
                *_ok_cmd_rows(inv, 4340),
                {
                    "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                    "JOB_RESULT": "done",
                    "INVOCATION_ID": inv,
                },
                {"UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME, "JOB_RESULT": "failed"},
            ]
        if bad_completion == "show_invocation_conflicts_with_journal":
            return [
                *_ok_cmd_rows(inv, 4350),
                {
                    "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                    "JOB_RESULT": "done",
                    "INVOCATION_ID": inv,
                },
            ]
        if bad_completion == "ambiguous_two_fresh_journal_invocations_when_show_empty":
            return [
                *_ok_cmd_rows(inv, 4360),
                {
                    "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                    "JOB_RESULT": "done",
                    "INVOCATION_ID": inv,
                },
                *_ok_cmd_rows("inv-second-ambiguous", 4370),
                {
                    "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                    "JOB_RESULT": "done",
                    "INVOCATION_ID": "inv-second-ambiguous",
                },
            ]
        # foreign_attributed_done_present
        return [
            *_ok_cmd_rows(inv, 4380),
            {
                "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                "JOB_RESULT": "done",
                "INVOCATION_ID": inv,
            },
            {
                "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                "JOB_RESULT": "done",
                "INVOCATION_ID": "inv-foreign",
            },
        ]

    c.preflight_journal_builder = _journal
    res = c.apply(preview["plan_sha256"])
    assert res["success"] is False
    assert res["status"] == "activation_failed_restored"
    assert res["rollback_preflight"]["ok"] is True
    assert res["timers_restored"] is True
    assert c.current.resolve() == c.previous
    assert c.old.is_dir()
    if not is_feishu:
        assert _listener_lifecycle_commands(c.calls) == []


@pytest.mark.parametrize("backend", ["sqlite", "feishu"])
def test_r2_same_second_previous_invocation_plus_fresh_attributed_done_passes(
    tmp_path,
    monkeypatch,
    backend,
):
    is_feishu = backend == "feishu"
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend=backend,
        feishu_notifications_enabled=is_feishu,
        listener_load_state="loaded",
        listener_active="active" if is_feishu else "inactive",
        listener_substate="running" if is_feishu else "dead",
        listener_unit_file_state="enabled" if is_feishu else "disabled",
    )
    preview = c.preview()

    def _cmd_rows(inv: str, base: int) -> list[dict]:
        rows = _journal_rows_for_pid(
            str(base), inv, _envelope_lines(command="mino admin config doctor", success=True)
        )
        if is_feishu:
            rows.extend(
                _journal_rows_for_pid(
                    str(base + 1), inv, _envelope_lines(command="mino admin audit events status", success=True)
                )
            )
        return rows

    def _journal(inv: str, _resolved: Path) -> list[dict]:
        return [
            *_cmd_rows("inv-before", 4600),
            {
                "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                "JOB_RESULT": "done",
                "INVOCATION_ID": "inv-before",
            },
            *_cmd_rows(inv, 4610),
            {
                "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                "JOB_RESULT": "done",
                "INVOCATION_ID": inv,
            },
        ]

    c.preflight_journal_builder = _journal
    res = c.apply(preview["plan_sha256"])
    assert res["success"] is True
    assert res["status"] == "upgraded"
    assert res["preflight"]["invocation_id"] == c.invocation
    if not is_feishu:
        assert _listener_lifecycle_commands(c.calls) == []


# =====================================================================
# 8. R3 Regressions: Message/Line Index Sync, Bracket Warnings, JSON Arrays & Scalars
# =====================================================================


@pytest.mark.parametrize("backend", ["sqlite", "feishu"])
@pytest.mark.parametrize(
    "warning_lines",
    [
        ["[WARNING] third_party: deprecated"],
        ["[2026-12-30 08:10:00] [WARNING] third_party: deprecated"],
    ],
)
def test_r3_preflight_allows_bracket_prefixed_warning_around_single_json(
    tmp_path,
    monkeypatch,
    backend,
    warning_lines,
):
    is_feishu = backend == "feishu"
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend=backend,
        feishu_notifications_enabled=is_feishu,
        listener_load_state="loaded",
        listener_active="active" if is_feishu else "inactive",
        listener_substate="running" if is_feishu else "dead",
        listener_unit_file_state="enabled" if is_feishu else "disabled",
    )
    preview = c.preview()

    def _journal(inv: str, _resolved: Path) -> list[dict]:
        rows = _journal_rows_for_pid(
            "5001",
            inv,
            [*warning_lines, *_envelope_lines(command="mino admin config doctor", success=True)],
        )
        if is_feishu:
            rows.extend(
                _journal_rows_for_pid(
                    "5002",
                    inv,
                    [*warning_lines, *_envelope_lines(command="mino admin audit events status", success=True)],
                )
            )
        rows.append(
            {
                "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
                "JOB_RESULT": "done",
                "INVOCATION_ID": inv,
            }
        )
        return rows

    c.preflight_journal_builder = _journal
    res = c.apply(preview["plan_sha256"])
    assert res["success"] is True
    assert res["status"] == "upgraded"
    if not is_feishu:
        assert _listener_lifecycle_commands(c.calls) == []


@pytest.mark.parametrize("backend", ["sqlite", "feishu"])
@pytest.mark.parametrize(
    "bad_messages_kind",
    [
        "single_message_embedded_newline_two_objects",
        "multiline_pretty_message_then_failure_message",
        "multiline_pretty_message_then_second_success_message",
        "success_plus_scalar_false",
        "success_plus_scalar_true",
        "success_plus_scalar_null",
        "success_plus_scalar_number",
        "success_plus_scalar_string",
        "bracket_tag_followed_by_scalar_false",
        "json_array_single_line_before_success",
        "json_array_multiline_before_success",
        "json_array_truncated_before_success",
        "bare_bracket_tag_without_message",
    ],
)
def test_r3_preflight_rejects_embedded_newline_multiline_arrays_and_scalars_with_rollback(
    tmp_path,
    monkeypatch,
    backend,
    bad_messages_kind,
):
    is_feishu = backend == "feishu"
    c = create_managed_deployment(
        tmp_path,
        monkeypatch,
        storage_backend=backend,
        feishu_notifications_enabled=is_feishu,
        listener_load_state="loaded",
        listener_active="active" if is_feishu else "inactive",
        listener_substate="running" if is_feishu else "dead",
        listener_unit_file_state="enabled" if is_feishu else "disabled",
    )
    preview = c.preview()

    def _bad_messages() -> list[str]:
        pretty_lines = _envelope_lines(command="mino admin config doctor", success=True)
        pretty_blob = "\n".join(pretty_lines)
        if bad_messages_kind == "single_message_embedded_newline_two_objects":
            return ['{"success":true}\n{"success":false}']
        if bad_messages_kind == "multiline_pretty_message_then_failure_message":
            return [pretty_blob, '{"success": false, "status": "error"}']
        if bad_messages_kind == "multiline_pretty_message_then_second_success_message":
            return [pretty_blob, '{"success": true, "status": "ok"}']
        if bad_messages_kind == "success_plus_scalar_false":
            return [*pretty_lines, "false"]
        if bad_messages_kind == "success_plus_scalar_true":
            return ["true", *pretty_lines]
        if bad_messages_kind == "success_plus_scalar_null":
            return [*pretty_lines, "null"]
        if bad_messages_kind == "success_plus_scalar_number":
            return ["0", *pretty_lines]
        if bad_messages_kind == "success_plus_scalar_string":
            return ['"warning"', *pretty_lines]
        if bad_messages_kind == "bracket_tag_followed_by_scalar_false":
            return ["[WARNING] false", *pretty_lines]
        if bad_messages_kind == "json_array_single_line_before_success":
            return ['["WARNING"]', *pretty_lines]
        if bad_messages_kind == "json_array_multiline_before_success":
            return ["[", '  "WARNING"', "]", *pretty_lines]
        if bad_messages_kind == "json_array_truncated_before_success":
            return ["[1, 2,", *pretty_lines]
        return ["[WARNING]", *pretty_lines]

    def _journal(inv: str, resolved: Path) -> list[dict]:
        done = {
            "UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME,
            "JOB_RESULT": "done",
            "INVOCATION_ID": inv,
        }
        if resolved != c.target:
            rows = _journal_rows_for_pid(
                "5101", inv, _envelope_lines(command="mino admin config doctor", success=True)
            )
            if is_feishu:
                rows.extend(
                    _journal_rows_for_pid(
                        "5102", inv, _envelope_lines(command="mino admin audit events status", success=True)
                    )
                )
            rows.append(done)
            return rows
        rows = _journal_rows_for_pid("5101", inv, _bad_messages())
        if is_feishu:
            rows.extend(
                _journal_rows_for_pid(
                    "5102", inv, _envelope_lines(command="mino admin audit events status", success=True)
                )
            )
        rows.append(done)
        return rows

    c.preflight_journal_builder = _journal
    res = c.apply(preview["plan_sha256"])
    assert res["success"] is False
    assert res["status"] == "activation_failed_restored"
    assert res["rollback_preflight"]["ok"] is True
    assert res["timers_restored"] is True
    assert c.current.resolve() == c.previous
    assert c.old.is_dir()
    if not is_feishu:
        assert _listener_lifecycle_commands(c.calls) == []
