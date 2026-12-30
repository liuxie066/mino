"""Regression tests for #197 Solution A: SystemdSystemReadOnlyBackend handling of
permission-denied ``EnvironmentFile`` (``root:root 0600`` under ``User=liuxie``).

Uses real ``scripts/install_linux.py`` renderers (``render_service_unit``,
``render_timer_unit``, ``render_api_service_unit``, ``render_env_file``) and a
real unreadable ``mino.env`` fixture (verified ``PermissionError``, with a
root-CI-safe fallback only when uid 0 bypasses ``0o000``).
"""
from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat
from typing import Callable, Iterator, Optional, Sequence

import pytest

from scripts.install_linux import (
    DEFAULT_MORNING_ON_CALENDAR,
    SERVICE_NAME,
    InstallPaths,
    render_api_service_unit,
    render_env_file,
    render_service_unit,
    render_timer_unit,
)
from src.maintenance.schedule_manager import (
    LINUX_NAV_SERVICE_UNIT,
    LINUX_NAV_TIMER_UNIT,
    CommandOutput,
    SystemdSystemReadOnlyBackend,
    SystemdUserBackend,
)


@contextmanager
def _unreadable_env_file(
    env_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Make ``env_file`` genuinely permission-denied and assert ``PermissionError``.

    On non-root hosts (macOS / standard Linux CI), ``chmod(0o000)`` produces a real
    OS ``PermissionError`` without any monkeypatch. On root CI containers where
    ``CAP_DAC_OVERRIDE`` allows reading ``0o000``, a surgical ``Path.read_text``
    patch scoped strictly to ``env_file`` enforces ``PermissionError``.
    """
    env_file.chmod(0o000)
    patched = False
    orig_read_text = Path.read_text
    try:
        try:
            env_file.read_text(encoding="utf-8")
        except PermissionError:
            pass
        else:
            if os.geteuid() != 0:
                pytest.fail(f"expected real OS PermissionError for 0o000 file under uid={os.geteuid()}: {env_file}")
            # Root CI (uid 0) bypasses 0o000; emulate EACCES only for this exact file.
            target = os.path.normpath(str(env_file))

            def _deny_env_read(self_p: Path, *args, **kwargs):
                if os.path.normpath(str(self_p)) == target:
                    raise PermissionError(errno.EACCES, "Permission denied", str(self_p))
                return orig_read_text(self_p, *args, **kwargs)

            monkeypatch.setattr(Path, "read_text", _deny_env_read)
            patched = True

        with pytest.raises(PermissionError):
            env_file.read_text(encoding="utf-8")

        yield
    finally:
        if patched:
            monkeypatch.setattr(Path, "read_text", orig_read_text)
        if env_file.exists():
            env_file.chmod(0o600)


def _build_real_managed_fixture(
    root: Path,
    *,
    use_current_symlink: bool = True,
    require_feishu_agent: bool = False,
    run_user: str = "liuxie",
    config_yaml_text: str = "storage:\n  backend: sqlite\n",
) -> dict[str, Path | str]:
    rel_cur = root / "opt/mino/releases/0.2.53"
    rel_other = root / "opt/mino/releases/0.2.52"
    current_link = root / "opt/mino/current"
    cfg_file = root / "etc/mino/config.yaml"
    env_file = root / "etc/mino/mino.env"
    data_dir = root / "var/lib/mino/data"
    reports_dir = root / "var/lib/mino/reports"
    sd_dir = root / "etc/systemd/system"

    for p in (
        rel_cur / "scripts",
        rel_cur / ".venv/bin",
        rel_other / "scripts",
        rel_other / ".venv/bin",
        cfg_file.parent,
        data_dir,
        reports_dir,
        sd_dir,
    ):
        p.mkdir(parents=True, exist_ok=True)

    for rel in (rel_cur, rel_other):
        (rel / "scripts/mino_scheduled_job.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (rel / "scripts/serve.py").write_text("# stub\n", encoding="utf-8")
        (rel / ".venv/bin/python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    if use_current_symlink:
        current_link.symlink_to(rel_cur)
        unit_app_dir = current_link
        expected_app_dir = rel_cur.resolve()
    else:
        unit_app_dir = rel_cur
        expected_app_dir = rel_cur.resolve()

    cfg_file.write_text(config_yaml_text, encoding="utf-8")

    paths = InstallPaths(
        app_dir=unit_app_dir,
        config_dir=cfg_file.parent,
        config_file=cfg_file,
        env_file=env_file,
        data_dir=data_dir,
        reports_dir=reports_dir,
        systemd_dir=sd_dir,
        python_bin=unit_app_dir / ".venv/bin/python",
        launcher_path=root / "usr/local/bin/mino",
        web_state_dir=root / "var/lib/mino/web_state",
    )

    env_text = render_env_file(paths)
    env_file.write_text(env_text, encoding="utf-8")

    nav_service_text = render_service_unit(
        paths,
        run_user=run_user,
        mode="morning",
        require_feishu_agent=require_feishu_agent,
    )
    nav_timer_text = render_timer_unit(
        on_calendar=DEFAULT_MORNING_ON_CALENDAR,
        service_name=SERVICE_NAME,
        description="Run Mino morning Futu sync and NAV job",
    )
    api_service_text = render_api_service_unit(
        paths,
        run_user=run_user,
        require_feishu_agent=require_feishu_agent,
    )

    (sd_dir / LINUX_NAV_SERVICE_UNIT).write_text(nav_service_text, encoding="utf-8")
    (sd_dir / LINUX_NAV_TIMER_UNIT).write_text(nav_timer_text, encoding="utf-8")
    (sd_dir / "mino-api.service").write_text(api_service_text, encoding="utf-8")

    return {
        "root": root,
        "rel_cur": rel_cur,
        "rel_other": rel_other,
        "current_link": current_link,
        "unit_app_dir": unit_app_dir,
        "expected_app_dir": expected_app_dir,
        "cfg_file": cfg_file,
        "env_file": env_file,
        "data_dir": data_dir,
        "reports_dir": reports_dir,
        "sd_dir": sd_dir,
        "nav_service_text": nav_service_text,
        "nav_timer_text": nav_timer_text,
        "api_service_text": api_service_text,
        "env_text": env_text,
    }


def _make_readonly_systemctl_runner(
    *,
    api_cat_stdout: Optional[str],
    api_cat_rc: int = 0,
    nav_cat_stdout: Optional[str] = None,
    nav_cat_rc: int = 0,
    nav_unit_path: Optional[Path] = None,
    main_pid: Optional[int] = None,
    invocation_id: str = "inv197abcdef0123456789abcdef0123",
    load_state: str = "loaded",
    active_state: str = "active",
    sub_state: str = "running",
    need_daemon_reload: str = "no",
    show_rc: int = 0,
    recorded_cmds: Optional[list[list[str]]] = None,
) -> Callable[[Sequence[str]], CommandOutput]:
    resolved_pid = os.getpid() if main_pid is None else main_pid

    def _runner(argv: Sequence[str]) -> CommandOutput:
        cmd = [str(a) for a in argv]
        if recorded_cmds is not None:
            recorded_cmds.append(cmd)
        # Strict guard: never invoke privilege escalation or file-permission tools
        assert cmd[0] == "systemctl", f"unexpected non-systemctl command: {cmd}"
        assert cmd[1] in {"is-active", "is-enabled", "cat", "show"}, f"non-readonly systemctl subcommand: {cmd}"

        if cmd[1] == "is-enabled" and cmd[-1] == LINUX_NAV_TIMER_UNIT:
            return CommandOutput(0, stdout="enabled\n")
        if cmd[1] == "is-active" and cmd[-1] == LINUX_NAV_TIMER_UNIT:
            return CommandOutput(0, stdout="active\n")
        if cmd[1] == "cat" and cmd[-1] == LINUX_NAV_SERVICE_UNIT:
            if nav_cat_rc != 0:
                return CommandOutput(nav_cat_rc, stderr="No files found for mino-nav-daily.service.\n")
            text = nav_cat_stdout
            if text is None and nav_unit_path is not None and nav_unit_path.is_file():
                text = nav_unit_path.read_text(encoding="utf-8")
            if text is None:
                return CommandOutput(1, stderr="No files found for mino-nav-daily.service.\n")
            return CommandOutput(0, stdout=f"# /etc/systemd/system/{LINUX_NAV_SERVICE_UNIT}\n{text}")
        if cmd[1] == "cat" and cmd[-1] == "mino-api.service":
            if api_cat_rc != 0 or api_cat_stdout is None:
                return CommandOutput(api_cat_rc or 1, stderr="No files found for mino-api.service.\n")
            return CommandOutput(0, stdout=f"# /etc/systemd/system/mino-api.service\n{api_cat_stdout}")
        if cmd[1] == "show" and "mino-api.service" in cmd:
            if show_rc != 0:
                return CommandOutput(show_rc, stderr="Failed to get properties\n")
            return CommandOutput(
                0,
                stdout=(
                    f"LoadState={load_state}\n"
                    f"ActiveState={active_state}\n"
                    f"SubState={sub_state}\n"
                    f"MainPID={resolved_pid}\n"
                    f"InvocationID={invocation_id}\n"
                    f"NeedDaemonReload={need_daemon_reload}\n"
                ),
            )
        return CommandOutput(1, stderr=f"unexpected command: {cmd}")

    return _runner


def _set_active_api_process_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cfg_file: Path,
    data_dir: Path,
    invocation_id: str = "inv197abcdef0123456789abcdef0123",
    include_explicit_data_dir: bool = True,
) -> None:
    monkeypatch.setenv("INVOCATION_ID", invocation_id)
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_file))
    monkeypatch.delenv("PORTFOLIO_CONFIG_FILE", raising=False)
    monkeypatch.setenv("MINO_DEFAULT_DATA_DIR", str(data_dir))
    monkeypatch.delenv("PM_DATA_DIR", raising=False)
    if include_explicit_data_dir:
        monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    else:
        monkeypatch.delenv("MINO_DATA_DIR", raising=False)


# ==============================================================================
# 1. Positive: real install_linux units + real permission-denied mino.env
# ==============================================================================

@pytest.mark.parametrize("require_feishu_agent", [False, True])
@pytest.mark.parametrize("use_current_symlink", [True, False])
def test_197_permission_denied_envfile_verified_via_active_managed_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_feishu_agent: bool,
    use_current_symlink: bool,
):
    fx = _build_real_managed_fixture(
        tmp_path / f"pos_{int(require_feishu_agent)}_{int(use_current_symlink)}",
        use_current_symlink=use_current_symlink,
        require_feishu_agent=require_feishu_agent,
    )
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    recorded: list[list[str]] = []
    runner = _make_readonly_systemctl_runner(
        api_cat_stdout=str(fx["api_service_text"]),
        nav_unit_path=fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT,
        recorded_cmds=recorded,
    )
    be = SystemdSystemReadOnlyBackend(
        systemd_dir=fx["sd_dir"],
        command_runner=runner,
        host="ecs-prod",
        expected_app_dir=fx["expected_app_dir"],
        expected_config_file=fx["cfg_file"],
        expected_data_dir=fx["data_dir"],
    )

    with _unreadable_env_file(env_file, monkeypatch):
        mode_before = stat.S_IMODE(env_file.stat().st_mode)
        res = be.probe()
        mode_after = stat.S_IMODE(env_file.stat().st_mode)

    assert res.state == "enabled_healthy", res
    assert res.enabled is True
    assert res.rule_verified is True
    assert res.error is None
    assert mode_after == mode_before == 0o000
    assert any(cmd[:2] == ["systemctl", "cat"] and cmd[-1] == "mino-api.service" for cmd in recorded)


def test_197_permission_denied_envfile_normalized_path_optional_and_default_data_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "norm_opt", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    opt_missing = fx["cfg_file"].parent / "optional_absent.env"

    # Both units declare identical normalized list: optional absent file first, then redundant-slash mino.env
    nav_text = str(fx["nav_service_text"]).replace(
        f"EnvironmentFile={env_file}",
        f"EnvironmentFile=-{opt_missing}\nEnvironmentFile=-{env_file.parent}//{env_file.name}",
    )
    api_text = str(fx["api_service_text"]).replace(
        f"EnvironmentFile={env_file}",
        f"EnvironmentFile=-{opt_missing}\nEnvironmentFile=-{env_file.parent}/./{env_file.name}",
    )
    (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_text, encoding="utf-8")

    # Calling process resolves data dir via MINO_DEFAULT_DATA_DIR (no explicit MINO_DATA_DIR)
    _set_active_api_process_env(
        monkeypatch,
        cfg_file=fx["cfg_file"],
        data_dir=fx["data_dir"],
        include_explicit_data_dir=False,
    )
    runner = _make_readonly_systemctl_runner(
        api_cat_stdout=api_text,
        nav_unit_path=fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT,
    )
    be = SystemdSystemReadOnlyBackend(
        systemd_dir=fx["sd_dir"],
        command_runner=runner,
        host="ecs-prod",
        expected_app_dir=fx["expected_app_dir"],
        expected_config_file=fx["cfg_file"],
        expected_data_dir=fx["data_dir"],
    )
    with _unreadable_env_file(env_file, monkeypatch):
        res = be.probe()

    assert res.state == "enabled_healthy", res
    assert res.enabled is True
    assert res.rule_verified is True


# ==============================================================================
# 2. Priority: explicit NAV / inline config conflicts MUST stay registered_broken
# ==============================================================================

def test_197_explicit_nav_or_inline_conflict_returns_registered_broken_over_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "broken_priority", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])
    runner = _make_readonly_systemctl_runner(
        api_cat_stdout=str(fx["api_service_text"]),
        nav_unit_path=fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT,
    )

    be = SystemdSystemReadOnlyBackend(
        systemd_dir=fx["sd_dir"],
        command_runner=runner,
        host="ecs-prod",
        expected_app_dir=fx["expected_app_dir"],
        expected_config_file=fx["cfg_file"],
        expected_data_dir=fx["data_dir"],
    )

    with _unreadable_env_file(env_file, monkeypatch):
        # 2a. Explicit inline MINO_CONFIG_FILE conflict on NAV service -> registered_broken
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(
            str(fx["nav_service_text"]).replace(
                f"MINO_CONFIG_FILE={fx['cfg_file']}",
                f"MINO_CONFIG_FILE={tmp_path / 'other-config.yaml'}",
            ),
            encoding="utf-8",
        )
        res_cfg = be.probe()
        assert res_cfg.state == "registered_broken", res_cfg
        assert res_cfg.enabled is False

        # 2b. Explicit inline MINO_DEFAULT_DATA_DIR conflict on NAV service -> registered_broken
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(
            str(fx["nav_service_text"]).replace(
                f"MINO_DEFAULT_DATA_DIR={fx['data_dir']}",
                f"MINO_DEFAULT_DATA_DIR={tmp_path / 'other-data'}",
            ),
            encoding="utf-8",
        )
        res_data = be.probe()
        assert res_data.state == "registered_broken", res_data
        assert res_data.enabled is False

        # 2c. Explicit NAV ExecStart pointing to wrong app dir -> registered_broken
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(
            str(fx["nav_service_text"]).replace(
                str(fx["unit_app_dir"]),
                str(fx["rel_other"]),
            ),
            encoding="utf-8",
        )
        res_app = be.probe()
        assert res_app.state == "registered_broken", res_app
        assert res_app.enabled is False

        # 2d. Broken current symlink on NAV service -> registered_broken
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(
            str(fx["nav_service_text"]), encoding="utf-8"
        )
        fx["current_link"].unlink()
        fx["current_link"].symlink_to(tmp_path / "opt/mino/releases/9.9.9-missing")
        res_broken_link = be.probe()
        assert res_broken_link.state == "registered_broken", res_broken_link
        assert res_broken_link.enabled is False


# ==============================================================================
# 3. Counterexamples: API mismatch/missing/unreadable, EnvironmentFile diffs,
#    broken API symlink, external process spoofing -> ALL MUST return unknown
# ==============================================================================

def test_197_api_unit_and_envfile_declaration_counterexamples_return_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "api_neg", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    extra_env = fx["cfg_file"].parent / "extra.env"
    extra_env.write_text("EXTRA=1\n", encoding="utf-8")
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    base_nav = str(fx["nav_service_text"])
    base_api = str(fx["api_service_text"])

    def _probe_with(nav_text: str, api_text: Optional[str], *, api_cat_rc: int = 0) -> str:
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_text, encoding="utf-8")
        runner = _make_readonly_systemctl_runner(
            api_cat_stdout=api_text,
            api_cat_rc=api_cat_rc,
            nav_unit_path=fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT,
        )
        be = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=runner,
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res = be.probe()
        assert res.enabled is False, res
        return res.state

    with _unreadable_env_file(env_file, monkeypatch):
        # 3a. API unit missing / unreadable via systemctl cat
        assert _probe_with(base_nav, None, api_cat_rc=1) == "unknown"

        # 3b. API points to another app release
        assert _probe_with(
            base_nav,
            base_api.replace(str(fx["unit_app_dir"]), str(fx["rel_other"])),
        ) == "unknown"

        # 3c. API ExecStart uses broken symlink while NAV points directly to rel_cur
        broken_link = tmp_path / "broken_api_link"
        broken_link.symlink_to(tmp_path / "does_not_exist_release")
        nav_direct = base_nav.replace(str(fx["unit_app_dir"]), str(fx["rel_cur"]))
        api_broken_link = base_api.replace(str(fx["unit_app_dir"]), str(broken_link))
        assert _probe_with(nav_direct, api_broken_link) == "unknown"

        # 3d. API inline config points to another config file
        assert _probe_with(
            base_nav,
            base_api.replace(f"MINO_CONFIG_FILE={fx['cfg_file']}", f"MINO_CONFIG_FILE={tmp_path / 'other.yaml'}"),
        ) == "unknown"

        # 3e. API inline data dir points to another data dir
        assert _probe_with(
            base_nav,
            base_api.replace(f"MINO_DEFAULT_DATA_DIR={fx['data_dir']}", f"MINO_DEFAULT_DATA_DIR={tmp_path / 'other_data'}"),
        ) == "unknown"

        # 3f. NAV missing inline MINO_CONFIG_FILE while API declares it (unreadable env cannot prove NAV gets it)
        nav_no_cfg = "\n".join(
            ln for ln in base_nav.splitlines() if "MINO_CONFIG_FILE=" not in ln
        ) + "\n"
        assert _probe_with(nav_no_cfg, base_api) == "unknown"

        # 3g. EnvironmentFile path different
        assert _probe_with(
            base_nav,
            base_api.replace(f"EnvironmentFile={env_file}", f"EnvironmentFile={extra_env}"),
        ) == "unknown"

        # 3h. Extra EnvironmentFile in API (including via drop-in appended by systemctl cat)
        api_with_dropin = (
            base_api
            + "\n# /etc/systemd/system/mino-api.service.d/override.conf\n"
            + "[Service]\n"
            + f"EnvironmentFile={extra_env}\n"
        )
        assert _probe_with(base_nav, api_with_dropin) == "unknown"

        # 3i. Fewer / missing EnvironmentFile in API (0 vs 1, and 1 vs 2)
        api_no_envfile = "\n".join(
            ln for ln in base_api.splitlines() if not ln.startswith("EnvironmentFile=")
        ) + "\n"
        assert _probe_with(base_nav, api_no_envfile) == "unknown"
        nav_two_extra = base_nav.replace(
            f"EnvironmentFile={env_file}",
            f"EnvironmentFile={extra_env}\nEnvironmentFile={env_file}",
        )
        assert _probe_with(nav_two_extra, base_api) == "unknown"

        # 3i-2. Drop-in resets EnvironmentFile= and points elsewhere
        api_reset_dropin = (
            base_api
            + "\n# /etc/systemd/system/mino-api.service.d/reset.conf\n"
            + "[Service]\n"
            + "EnvironmentFile=\n"
            + f"EnvironmentFile={extra_env}\n"
        )
        assert _probe_with(base_nav, api_reset_dropin) == "unknown"

        # 3j. Order differs ([extra, mino] vs [mino, extra])
        nav_two = base_nav.replace(
            f"EnvironmentFile={env_file}",
            f"EnvironmentFile={extra_env}\nEnvironmentFile={env_file}",
        )
        api_two_swapped = base_api.replace(
            f"EnvironmentFile={env_file}",
            f"EnvironmentFile={env_file}\nEnvironmentFile={extra_env}",
        )
        assert _probe_with(nav_two, api_two_swapped) == "unknown"

        # 3k. Optionality '-' differs (required vs optional, and optional vs required)
        api_opt = base_api.replace(f"EnvironmentFile={env_file}", f"EnvironmentFile=-{env_file}")
        assert _probe_with(base_nav, api_opt) == "unknown"
        nav_opt = base_nav.replace(f"EnvironmentFile={env_file}", f"EnvironmentFile=-{env_file}")
        assert _probe_with(nav_opt, base_api) == "unknown"

        # 3l. API ExecStart uses /usr/bin/env -i (clears EnvironmentFile variables) -> unknown
        api_env_clear = base_api.replace(
            "ExecStart=",
            "ExecStart=/usr/bin/env -i ",
            1,
        )
        assert _probe_with(base_nav, api_env_clear) == "unknown"


def test_197_process_provenance_and_external_spoofing_counterexamples_return_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "proc_neg", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    api_text = str(fx["api_service_text"])
    nav_unit = fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    with _unreadable_env_file(env_file, monkeypatch):
        # 4a. External process spoofing: MainPID != current PID (even with forged INVOCATION_ID + config/data env!)
        other_pid = os.getpid() + 10000
        be_ext = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_unit_path=nav_unit,
                main_pid=other_pid,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_ext = be_ext.probe()
        assert res_ext.state == "unknown", res_ext
        assert res_ext.enabled is False

        # 4b. API service is inactive / not running
        be_inactive = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_unit_path=nav_unit,
                active_state="inactive",
                sub_state="dead",
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        assert be_inactive.probe().state == "unknown"

        # 4c. API service needs daemon-reload (unit on disk diverged from loaded systemd state)
        be_reload = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_unit_path=nav_unit,
                need_daemon_reload="yes",
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        assert be_reload.probe().state == "unknown"

        # 4d. systemctl show fails
        be_show_err = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_unit_path=nav_unit,
                show_rc=1,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        assert be_show_err.probe().state == "unknown"

        # 4e. Missing or mismatched INVOCATION_ID in calling process env
        monkeypatch.setenv("INVOCATION_ID", "wrong-invocation-id")
        be_bad_inv = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_unit_path=nav_unit,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        assert be_bad_inv.probe().state == "unknown"

        # 4f. Calling process config env differs from expected_config_file
        _set_active_api_process_env(
            monkeypatch,
            cfg_file=tmp_path / "different-config.yaml",
            data_dir=fx["data_dir"],
        )
        be_diff_cfg = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_unit_path=nav_unit,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        assert be_diff_cfg.probe().state == "unknown"

        # 4g. Calling process MINO_DATA_DIR differs from expected_data_dir
        _set_active_api_process_env(
            monkeypatch,
            cfg_file=fx["cfg_file"],
            data_dir=tmp_path / "different-data-dir",
        )
        be_diff_data = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_unit_path=nav_unit,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        assert be_diff_data.probe().state == "unknown"

        # 4g-2. Calling process lacks explicit MINO_DATA_DIR and config.yaml data.dir points elsewhere
        _set_active_api_process_env(
            monkeypatch,
            cfg_file=fx["cfg_file"],
            data_dir=fx["data_dir"],
            include_explicit_data_dir=False,
        )
        orig_cfg_text = fx["cfg_file"].read_text(encoding="utf-8")
        fx["cfg_file"].write_text(
            f"storage:\n  backend: sqlite\ndata:\n  dir: {tmp_path / 'yaml-other-data'}\n",
            encoding="utf-8",
        )
        be_yaml_diff = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_unit_path=nav_unit,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        assert be_yaml_diff.probe().state == "unknown"
        fx["cfg_file"].write_text(orig_cfg_text, encoding="utf-8")

        # 4h. expected_app_dir missing (None) -> cannot prove both app dirs match -> unknown
        _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])
        be_no_app = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_unit_path=nav_unit,
            ),
            host="ecs-prod",
            expected_app_dir=None,
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        assert be_no_app.probe().state == "unknown"


# ==============================================================================
# 4. Scope & Unchanged Behavior: missing env file, SystemdUserBackend, readable env
# ==============================================================================

def test_197_missing_envfile_stays_unknown_and_user_backend_never_uses_api_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "scope_check", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    # 5a. Missing (ENOENT) required EnvironmentFile is NOT permission-denied -> stays unknown (no API fallback!)
    env_file.unlink()
    recorded_missing: list[list[str]] = []
    be_missing = SystemdSystemReadOnlyBackend(
        systemd_dir=fx["sd_dir"],
        command_runner=_make_readonly_systemctl_runner(
            api_cat_stdout=str(fx["api_service_text"]),
            recorded_cmds=recorded_missing,
        ),
        host="ecs-prod",
        expected_app_dir=fx["expected_app_dir"],
        expected_config_file=fx["cfg_file"],
        expected_data_dir=fx["data_dir"],
    )
    res_missing = be_missing.probe()
    assert res_missing.state == "unknown", res_missing
    assert not any(cmd[:2] == ["systemctl", "cat"] for cmd in recorded_missing)

    # 5b. SystemdUserBackend MUST NOT use mino-api.service fallback on PermissionError
    env_file.write_text(str(fx["env_text"]), encoding="utf-8")
    user_cmds: list[list[str]] = []

    def _user_runner(argv: Sequence[str]) -> CommandOutput:
        cmd = [str(a) for a in argv]
        user_cmds.append(cmd)
        if "is-enabled" in cmd:
            return CommandOutput(0, stdout="enabled\n")
        if "is-active" in cmd:
            return CommandOutput(0, stdout="active\n")
        return CommandOutput(1)

    be_user = SystemdUserBackend(
        systemd_dir=fx["sd_dir"],
        command_runner=_user_runner,
        host="linux-user",
        expected_app_dir=fx["expected_app_dir"],
        expected_config_file=fx["cfg_file"],
        expected_data_dir=fx["data_dir"],
    )
    with _unreadable_env_file(env_file, monkeypatch):
        res_user = be_user.probe()
    assert res_user.state == "registered_broken", res_user
    assert not any("cat" in cmd for cmd in user_cmds)


def test_197_readable_envfile_behavior_unchanged_without_calling_api_cat(
    tmp_path: Path,
):
    fx = _build_real_managed_fixture(tmp_path / "readable_ok", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)

    recorded: list[list[str]] = []
    be = SystemdSystemReadOnlyBackend(
        systemd_dir=fx["sd_dir"],
        command_runner=_make_readonly_systemctl_runner(
            api_cat_stdout=str(fx["api_service_text"]),
            recorded_cmds=recorded,
        ),
        host="ecs-prod",
        expected_app_dir=fx["expected_app_dir"],
        expected_config_file=fx["cfg_file"],
        expected_data_dir=fx["data_dir"],
    )

    # Readable matching env_file -> enabled_healthy without calling systemctl cat/show on mino-api.service
    res_ok = be.probe()
    assert res_ok.state == "enabled_healthy", res_ok
    assert res_ok.enabled is True
    assert not any(cmd[:2] == ["systemctl", "cat"] for cmd in recorded)
    assert not any(cmd[:2] == ["systemctl", "show"] for cmd in recorded)

    # Readable conflicting env_file -> registered_broken without calling systemctl cat/show
    env_file.write_text(
        str(fx["env_text"]).replace(
            f"MINO_DATA_DIR={fx['data_dir']}",
            f"MINO_DATA_DIR={tmp_path / 'wrong-data'}",
        ),
        encoding="utf-8",
    )
    recorded.clear()
    res_bad = be.probe()
    assert res_bad.state == "registered_broken", res_bad
    assert res_bad.enabled is False
    assert not any(cmd[:2] == ["systemctl", "cat"] for cmd in recorded)


# ==============================================================================
# 5. R2 Blocker Counterexamples (B1–B6)
# ==============================================================================

def test_197_r2_b1_nav_dropin_and_dynamic_specifier_envfile_return_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "r2_b1", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    base_nav = str(fx["nav_service_text"])
    base_api = str(fx["api_service_text"])
    another_env = fx["cfg_file"].parent / "another.env"
    another_env.write_text("OTHER=1\n", encoding="utf-8")

    with _unreadable_env_file(env_file, monkeypatch):
        # B1a: NAV main file stays real template, but systemctl cat mino-nav-daily.service
        # includes a drop-in adding an extra EnvironmentFile -> MUST be unknown!
        nav_with_dropin = (
            base_nav
            + "\n# /etc/systemd/system/mino-nav-daily.service.d/override.conf\n"
            + "[Service]\n"
            + f"EnvironmentFile={another_env}\n"
        )
        be_dropin = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=base_api,
                nav_cat_stdout=nav_with_dropin,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_dropin = be_dropin.probe()
        assert res_dropin.state == "unknown", res_dropin
        assert res_dropin.enabled is False

        # B1b: systemctl cat mino-nav-daily.service unavailable -> MUST be unknown!
        be_nav_cat_fail = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=base_api,
                nav_cat_rc=1,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_cat_fail = be_nav_cat_fail.probe()
        assert res_cat_fail.state == "unknown", res_cat_fail
        assert res_cat_fail.enabled is False

        # B1c: Both NAV and API declare dynamic systemd specifier %n -> expands differently -> MUST be unknown!
        spec_env = f"-{fx['cfg_file'].parent}/%n.env"
        nav_spec_text = base_nav.replace(
            f"EnvironmentFile={env_file}",
            f"EnvironmentFile={env_file}\nEnvironmentFile={spec_env}",
        )
        api_spec_text = base_api.replace(
            f"EnvironmentFile={env_file}",
            f"EnvironmentFile={env_file}\nEnvironmentFile={spec_env}",
        )
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_spec_text, encoding="utf-8")
        be_spec = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_spec_text,
                nav_cat_stdout=nav_spec_text,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_spec = be_spec.probe()
        assert res_spec.state == "unknown", res_spec
        assert res_spec.enabled is False

        # B1d: Both NAV and API declare glob wildcard EnvironmentFile -> MUST be unknown!
        glob_env = f"-{fx['cfg_file'].parent}/*.env"
        nav_glob_text = base_nav.replace(
            f"EnvironmentFile={env_file}",
            f"EnvironmentFile={env_file}\nEnvironmentFile={glob_env}",
        )
        api_glob_text = base_api.replace(
            f"EnvironmentFile={env_file}",
            f"EnvironmentFile={env_file}\nEnvironmentFile={glob_env}",
        )
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_glob_text, encoding="utf-8")
        be_glob = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_glob_text,
                nav_cat_stdout=nav_glob_text,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_glob = be_glob.probe()
        assert res_glob.state == "unknown", res_glob
        assert res_glob.enabled is False


def test_197_r2_b2_known_installer_exec_forms_and_inheritance_breakers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "r2_b2", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    base_nav = str(fx["nav_service_text"])
    base_api = str(fx["api_service_text"])

    def _probe(nav_text: str, api_text: str):
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_text, encoding="utf-8")
        be = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_cat_stdout=nav_text,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        return be.probe()

    with _unreadable_env_file(env_file, monkeypatch):
        # B2a: "...mino_scheduled_job.sh evening morning" ($1 is evening!) -> registered_broken
        res_evening = _probe(
            base_nav.replace("mino_scheduled_job.sh morning", "mino_scheduled_job.sh evening morning"),
            base_api,
        )
        assert res_evening.state == "registered_broken", res_evening
        assert res_evening.enabled is False

        # B2b: ExecStart prefixed with /usr/bin/true -> NOT enabled_healthy (unknown)
        res_true = _probe(
            base_nav.replace("ExecStart=", "ExecStart=/usr/bin/true ", 1),
            base_api,
        )
        assert res_true.state == "unknown", res_true
        assert res_true.enabled is False

        # B2c: ExecStart prefixed with /usr/bin/env -- MINO_DATA_DIR=/else -> registered_broken
        res_env_dash = _probe(
            base_nav.replace("ExecStart=", "ExecStart=/usr/bin/env -- MINO_DATA_DIR=/else ", 1),
            base_api,
        )
        assert res_env_dash.state == "registered_broken", res_env_dash
        assert res_env_dash.enabled is False

        # B2d: UnsetEnvironment removing instance-identity vars on NAV -> registered_broken
        res_unset_nav = _probe(
            base_nav + "UnsetEnvironment=MINO_CONFIG_FILE MINO_DATA_DIR MINO_DEFAULT_DATA_DIR\n",
            base_api,
        )
        assert res_unset_nav.state == "registered_broken", res_unset_nav
        assert res_unset_nav.enabled is False

        # B2e: PassEnvironment on NAV -> unknown
        res_pass_nav = _probe(
            base_nav + "PassEnvironment=MINO_CONFIG_FILE\n",
            base_api,
        )
        assert res_pass_nav.state == "unknown", res_pass_nav
        assert res_pass_nav.enabled is False

        # B2f: API ExecStart prefixed with /other/launcher -> unknown
        res_api_launcher = _probe(
            base_nav,
            base_api.replace("ExecStart=", "ExecStart=/other/launcher ", 1),
        )
        assert res_api_launcher.state == "unknown", res_api_launcher
        assert res_api_launcher.enabled is False

        # B2g: API [Service] includes UnsetEnvironment -> unknown
        res_unset_api = _probe(
            base_nav,
            base_api.replace("[Install]", "UnsetEnvironment=MINO_CONFIG_FILE\n\n[Install]", 1),
        )
        assert res_unset_api.state == "unknown", res_unset_api
        assert res_unset_api.enabled is False


def test_197_r2_b3_missing_any_expected_path_returns_unknown_without_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "r2_b3", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    runner = _make_readonly_systemctl_runner(
        api_cat_stdout=str(fx["api_service_text"]),
        nav_cat_stdout=str(fx["nav_service_text"]),
    )

    with _unreadable_env_file(env_file, monkeypatch):
        # B3a: Only expected_app_dir set, both expected_config_file & expected_data_dir None, cleared env
        for k in ("INVOCATION_ID", "MINO_CONFIG_FILE", "PORTFOLIO_CONFIG_FILE", "MINO_DATA_DIR", "PM_DATA_DIR", "MINO_DEFAULT_DATA_DIR"):
            monkeypatch.delenv(k, raising=False)
        be_both_none = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=runner,
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=None,
            expected_data_dir=None,
        )
        res_both_none = be_both_none.probe()
        assert res_both_none.state == "unknown", res_both_none
        assert res_both_none.enabled is False

        # B3b: Missing expected_config_file while process MINO_CONFIG_FILE=/else -> unknown
        _set_active_api_process_env(monkeypatch, cfg_file=Path("/else/config.yaml"), data_dir=fx["data_dir"])
        be_no_cfg = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=runner,
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=None,
            expected_data_dir=fx["data_dir"],
        )
        res_no_cfg = be_no_cfg.probe()
        assert res_no_cfg.state == "unknown", res_no_cfg
        assert res_no_cfg.enabled is False

        # B3c: Missing expected_data_dir while process MINO_DATA_DIR=/else -> unknown
        _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=Path("/else/data"))
        be_no_data = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=runner,
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=None,
        )
        res_no_data = be_no_data.probe()
        assert res_no_data.state == "unknown", res_no_data
        assert res_no_data.enabled is False


def test_197_r2_b4_nav_inline_conflict_not_masked_by_extra_env_or_precedence_on_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "r2_b4", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    extra_env = fx["cfg_file"].parent / "extra.env"
    extra_env.write_text(f"MINO_CONFIG_FILE={fx['cfg_file']}\n", encoding="utf-8")
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    base_nav = str(fx["nav_service_text"])
    base_api = str(fx["api_service_text"])

    with _unreadable_env_file(env_file, monkeypatch):
        # B4a: NAV inline MINO_CONFIG_FILE=/else + identical [denied mino.env, readable extra.env(expected)]
        # -> MUST report registered_broken, NOT unknown!
        nav_4a = (
            base_nav
            .replace(f"MINO_CONFIG_FILE={fx['cfg_file']}", "MINO_CONFIG_FILE=/else/config.yaml")
            .replace(f"EnvironmentFile={env_file}", f"EnvironmentFile={env_file}\nEnvironmentFile={extra_env}")
        )
        api_4a = base_api.replace(
            f"EnvironmentFile={env_file}",
            f"EnvironmentFile={env_file}\nEnvironmentFile={extra_env}",
        )
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_4a, encoding="utf-8")
        be_4a = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(api_cat_stdout=api_4a, nav_cat_stdout=nav_4a),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_4a = be_4a.probe()
        assert res_4a.state == "registered_broken", res_4a
        assert res_4a.enabled is False

        # B4b: NAV inline MINO_DEFAULT_DATA_DIR=/wrong + inline MINO_DATA_DIR=<expected>, API keeps template
        # -> MUST report registered_broken, NOT unknown!
        nav_4b = base_nav.replace(
            f"MINO_DEFAULT_DATA_DIR={fx['data_dir']}",
            f"MINO_DEFAULT_DATA_DIR=/wrong/data\nEnvironment=MINO_DATA_DIR={fx['data_dir']}",
        )
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_4b, encoding="utf-8")
        be_4b = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(api_cat_stdout=base_api, nav_cat_stdout=nav_4b),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_4b = be_4b.probe()
        assert res_4b.state == "registered_broken", res_4b
        assert res_4b.enabled is False

    # B4c: Full readable EnvironmentFile preserves original effective-env precedence
    # (readable mino.env overrides inline MINO_DEFAULT_DATA_DIR with expected MINO_DATA_DIR -> enabled_healthy)
    (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_4b, encoding="utf-8")
    be_4c = SystemdSystemReadOnlyBackend(
        systemd_dir=fx["sd_dir"],
        command_runner=_make_readonly_systemctl_runner(api_cat_stdout=base_api),
        host="ecs-prod",
        expected_app_dir=fx["expected_app_dir"],
        expected_config_file=fx["cfg_file"],
        expected_data_dir=fx["data_dir"],
    )
    res_4c = be_4c.probe()
    assert res_4c.state == "enabled_healthy", res_4c
    assert res_4c.enabled is True


def test_197_r2_b5_readable_and_user_backend_preserve_env_u_lang_and_working_dir(
    tmp_path: Path,
):
    fx = _build_real_managed_fixture(tmp_path / "r2_b5", use_current_symlink=True)
    base_nav = str(fx["nav_service_text"])
    base_api = str(fx["api_service_text"])

    def _user_runner(argv: Sequence[str]) -> CommandOutput:
        cmd = [str(a) for a in argv]
        if "is-enabled" in cmd:
            return CommandOutput(0, stdout="enabled\n")
        if "is-active" in cmd:
            return CommandOutput(0, stdout="active\n")
        return CommandOutput(1)

    for variant_name, nav_text in (
        ("env_u_lang", base_nav.replace("ExecStart=", "ExecStart=/usr/bin/env -u LANG ", 1)),
        ("working_dir_root", base_nav.replace(f"WorkingDirectory={fx['unit_app_dir']}", "WorkingDirectory=/")),
    ):
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_text, encoding="utf-8")

        # Readable SystemdSystemReadOnlyBackend MUST remain enabled_healthy
        be_sys = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(api_cat_stdout=base_api),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_sys = be_sys.probe()
        assert res_sys.state == "enabled_healthy", (variant_name, res_sys)
        assert res_sys.enabled is True

        # SystemdUserBackend MUST remain enabled_healthy
        be_user = SystemdUserBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_user_runner,
            host="linux-user",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_user = be_user.probe()
        assert res_user.state == "enabled_healthy", (variant_name, res_user)
        assert res_user.enabled is True


def test_197_r2_b6_unexpandable_tilde_user_path_no_runtime_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "r2_b6", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    base_nav = str(fx["nav_service_text"])
    base_api = str(fx["api_service_text"])
    bad_tilde = "~nosuchmino197/file"

    # B6a-readable: NAV MINO_CONFIG_FILE=~nosuchmino197/file with readable env -> registered_broken (no RuntimeError!)
    nav_bad_tilde = base_nav.replace(f"MINO_CONFIG_FILE={fx['cfg_file']}", f"MINO_CONFIG_FILE={bad_tilde}")
    env_file.write_text(f"MINO_DATA_DIR={fx['data_dir']}\n", encoding="utf-8")
    (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_bad_tilde, encoding="utf-8")
    be_nav_readable = SystemdSystemReadOnlyBackend(
        systemd_dir=fx["sd_dir"],
        command_runner=_make_readonly_systemctl_runner(api_cat_stdout=base_api),
        host="ecs-prod",
        expected_app_dir=fx["expected_app_dir"],
        expected_config_file=fx["cfg_file"],
        expected_data_dir=fx["data_dir"],
    )
    res_nav_r = be_nav_readable.probe()
    assert res_nav_r.state == "registered_broken", res_nav_r
    assert res_nav_r.enabled is False

    env_file.write_text(str(fx["env_text"]), encoding="utf-8")
    with _unreadable_env_file(env_file, monkeypatch):
        # B6a-denied: NAV MINO_CONFIG_FILE=~nosuchmino197/file with denied env -> registered_broken (no RuntimeError!)
        be_nav_denied = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(api_cat_stdout=base_api, nav_cat_stdout=nav_bad_tilde),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_nav_d = be_nav_denied.probe()
        assert res_nav_d.state == "registered_broken", res_nav_d
        assert res_nav_d.enabled is False

        # B6b: API MINO_CONFIG_FILE=~nosuchmino197/file with denied env -> unknown (no RuntimeError!)
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(base_nav, encoding="utf-8")
        api_bad_tilde = base_api.replace(f"MINO_CONFIG_FILE={fx['cfg_file']}", f"MINO_CONFIG_FILE={bad_tilde}")
        be_api_tilde = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(api_cat_stdout=api_bad_tilde, nav_cat_stdout=base_nav),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_api_t = be_api_tilde.probe()
        assert res_api_t.state == "unknown", res_api_t
        assert res_api_t.enabled is False

        # B6c: config.yaml data.dir: ~nosuchmino197/data (no explicit MINO_DATA_DIR) -> unknown (no RuntimeError!)
        _set_active_api_process_env(
            monkeypatch,
            cfg_file=fx["cfg_file"],
            data_dir=fx["data_dir"],
            include_explicit_data_dir=False,
        )
        orig_cfg_text = fx["cfg_file"].read_text(encoding="utf-8")
        fx["cfg_file"].write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {bad_tilde}\n", encoding="utf-8")
        be_yaml_tilde = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(api_cat_stdout=base_api, nav_cat_stdout=base_nav),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_yaml_t = be_yaml_tilde.probe()
        fx["cfg_file"].write_text(orig_cfg_text, encoding="utf-8")
        assert res_yaml_t.state == "unknown", res_yaml_t
        assert res_yaml_t.enabled is False


# ==============================================================================
# 6. R3 Blocker Counterexamples (R2 review B1 & B2)
# ==============================================================================

def test_197_r3_b1_nav_dropin_undecodable_envfile_returns_unknown_without_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "r3_b1", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    base_nav = str(fx["nav_service_text"])
    base_api = str(fx["api_service_text"])
    bad_utf8_env = fx["cfg_file"].parent / "other.env"
    bad_utf8_env.write_bytes(b"\xff\xfe\x80")

    with _unreadable_env_file(env_file, monkeypatch):
        # B1-r3a: NAV drop-in appends non-UTF-8 EnvironmentFile -> MUST return unknown, no UnicodeDecodeError!
        nav_with_bad_utf8 = (
            base_nav
            + "\n# /etc/systemd/system/mino-nav-daily.service.d/override.conf\n"
            + "[Service]\n"
            + f"EnvironmentFile={bad_utf8_env}\n"
        )
        be_utf8 = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=base_api,
                nav_cat_stdout=nav_with_bad_utf8,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_utf8 = be_utf8.probe()
        assert res_utf8.state == "unknown", res_utf8
        assert res_utf8.enabled is False

        # B1-r3b: Explicit NAV defect (evening morning) + undecodable drop-in -> registered_broken still wins!
        nav_broken_and_utf8 = nav_with_bad_utf8.replace(
            "mino_scheduled_job.sh morning",
            "mino_scheduled_job.sh evening morning",
        )
        be_broken_utf8 = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=base_api,
                nav_cat_stdout=nav_broken_and_utf8,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        res_broken_utf8 = be_broken_utf8.probe()
        assert res_broken_utf8.state == "registered_broken", res_broken_utf8
        assert res_broken_utf8.enabled is False


def test_197_r3_b2_api_python_wrapper_conditional_unset_long_unset_and_broken_priority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fx = _build_real_managed_fixture(tmp_path / "r3_b2", use_current_symlink=True)
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    base_nav = str(fx["nav_service_text"])
    base_api = str(fx["api_service_text"])
    orig_python_bin = str(fx["unit_app_dir"] / ".venv/bin/python")

    def _probe(nav_text: str, api_text: str):
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(nav_text, encoding="utf-8")
        be = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=api_text,
                nav_cat_stdout=nav_text,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        return be.probe()

    with _unreadable_env_file(env_file, monkeypatch):
        # B2-r3a: API interpreter replaced with /other/python-wrapper -> MUST be unknown!
        res_py_wrap = _probe(
            base_nav,
            base_api.replace(orig_python_bin, "/other/python-wrapper", 1),
        )
        assert res_py_wrap.state == "unknown", res_py_wrap
        assert res_py_wrap.enabled is False

        # B2-r3a positive: standard versioned interpreter /usr/bin/python3.12 -> still enabled_healthy!
        res_py_ver = _probe(
            base_nav,
            base_api.replace(orig_python_bin, "/usr/bin/python3.12", 1),
        )
        assert res_py_ver.state == "enabled_healthy", res_py_ver
        assert res_py_ver.enabled is True

        # B2-r3b: Conditional UnsetEnvironment=MINO_CONFIG_FILE=/never -> MUST be unknown (NOT broken)!
        res_cond_unset = _probe(
            base_nav + "UnsetEnvironment=MINO_CONFIG_FILE=/never\n",
            base_api,
        )
        assert res_cond_unset.state == "unknown", res_cond_unset
        assert res_cond_unset.enabled is False

        # B2-r3c: /usr/bin/env --unset MINO_CONFIG_FILE (two-token form) -> MUST be registered_broken!
        res_long_unset = _probe(
            base_nav.replace("ExecStart=", "ExecStart=/usr/bin/env --unset MINO_CONFIG_FILE ", 1),
            base_api,
        )
        assert res_long_unset.state == "registered_broken", res_long_unset
        assert res_long_unset.enabled is False

        # B2-r3d: evening morning + unrelated UnsetEnvironment=LANG -> explicit wrong action registered_broken wins!
        res_evening_plus_lang = _probe(
            base_nav.replace(
                "mino_scheduled_job.sh morning",
                "mino_scheduled_job.sh evening morning",
            ) + "UnsetEnvironment=LANG\n",
            base_api,
        )
        assert res_evening_plus_lang.state == "registered_broken", res_evening_plus_lang
        assert res_evening_plus_lang.enabled is False


# ==============================================================================
# 7. R4 Blocker Counterexamples (R3 review B1: mixed permission-denied +
#    undecodable/invalid EnvironmentFile in main unit vs drop-in)
# ==============================================================================

@pytest.mark.parametrize("bad_env_kind", ["undecodable_other_env", "invalid_directive"])
@pytest.mark.parametrize("placement", ["main_unit", "drop_in"])
def test_197_r4_b1_mixed_denied_and_bad_or_invalid_envfile_explicit_broken_priority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_env_kind: str,
    placement: str,
):
    fx = _build_real_managed_fixture(
        tmp_path / f"r4_b1_{bad_env_kind}_{placement}",
        use_current_symlink=True,
    )
    env_file = fx["env_file"]
    assert isinstance(env_file, Path)
    _set_active_api_process_env(monkeypatch, cfg_file=fx["cfg_file"], data_dir=fx["data_dir"])

    base_nav = str(fx["nav_service_text"])
    base_api = str(fx["api_service_text"])
    bad_utf8_env = fx["cfg_file"].parent / "other.env"
    bad_utf8_env.write_bytes(b"\xff\xfe\x80")

    bad_env_line = (
        f"EnvironmentFile={bad_utf8_env}"
        if bad_env_kind == "undecodable_other_env"
        else "EnvironmentFile=-"
    )

    def _build_nav_units(mutated_base_nav: str) -> tuple[str, str]:
        if placement == "main_unit":
            main_text = mutated_base_nav + f"{bad_env_line}\n"
            return main_text, main_text
        dropin_cat = (
            mutated_base_nav
            + "\n# /etc/systemd/system/mino-nav-daily.service.d/override.conf\n"
            + "[Service]\n"
            + f"{bad_env_line}\n"
        )
        return mutated_base_nav, dropin_cat

    def _probe(mutated_base_nav: str):
        main_text, cat_text = _build_nav_units(mutated_base_nav)
        (fx["sd_dir"] / LINUX_NAV_SERVICE_UNIT).write_text(main_text, encoding="utf-8")
        be = SystemdSystemReadOnlyBackend(
            systemd_dir=fx["sd_dir"],
            command_runner=_make_readonly_systemctl_runner(
                api_cat_stdout=base_api,
                nav_cat_stdout=cat_text,
            ),
            host="ecs-prod",
            expected_app_dir=fx["expected_app_dir"],
            expected_config_file=fx["cfg_file"],
            expected_data_dir=fx["data_dir"],
        )
        return be.probe()

    with _unreadable_env_file(env_file, monkeypatch):
        # 1. Explicit wrong action 'evening morning' -> MUST be registered_broken
        res_evening = _probe(
            base_nav.replace("mino_scheduled_job.sh morning", "mino_scheduled_job.sh evening morning")
        )
        assert res_evening.state == "registered_broken", (bad_env_kind, placement, res_evening)
        assert res_evening.enabled is False

        # 2. Explicit unconditional UnsetEnvironment=MINO_CONFIG_FILE -> MUST be registered_broken
        res_unset = _probe(base_nav + "UnsetEnvironment=MINO_CONFIG_FILE\n")
        assert res_unset.state == "registered_broken", (bad_env_kind, placement, res_unset)
        assert res_unset.enabled is False

        # 3. Explicit /usr/bin/env --unset MINO_CONFIG_FILE -> MUST be registered_broken
        res_env_unset = _probe(
            base_nav.replace("ExecStart=", "ExecStart=/usr/bin/env --unset MINO_CONFIG_FILE ", 1)
        )
        assert res_env_unset.state == "registered_broken", (bad_env_kind, placement, res_env_unset)
        assert res_env_unset.enabled is False

        # 4. No explicit NAV error -> mixed unreadable/invalid MUST stay unknown (never enabled_healthy)
        res_clean = _probe(base_nav)
        assert res_clean.state == "unknown", (bad_env_kind, placement, res_clean)
        assert res_clean.enabled is False
