"""Offline Linux Web deployment and controlled upgrade regressions."""
from dataclasses import replace
import os
from pathlib import Path
import pwd
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from scripts import install_linux as install
from src.maintenance import service_units as units
from tests.test_release_upgrade import create_deployment


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    return create_deployment(tmp_path, monkeypatch)


@pytest.fixture
def installation(tmp_path, monkeypatch):
    args = install.build_parser().parse_args([
        '--app-dir', str(tmp_path / 'app'), '--config-dir', str(tmp_path / 'etc'),
        '--data-dir', str(tmp_path / 'data'), '--reports-dir', str(tmp_path / 'reports'),
        '--systemd-dir', str(tmp_path / 'systemd'), '--launcher', str(tmp_path / 'bin/pm'),
        '--run-user', pwd.getpwuid(os.getuid()).pw_name,
        '--options-monitor-env-file', str(tmp_path / 'absent.env'),
    ])
    paths = install.build_paths(args)
    paths.config_dir.mkdir()
    config = {'storage': {'backend': 'sqlite'}, 'notifications': {'feishu': {'enabled': False}},
              'web': {'state_dir': str(tmp_path / 'web')}}
    paths.config_file.write_text(yaml.safe_dump(config))
    commands = []
    monkeypatch.setattr(install.subprocess, 'run', lambda command, **kw: commands.append(command))
    monkeypatch.setattr(install, 'verify_systemd_calendar_expressions', lambda *a, **k: {})
    return args, paths, config, commands


def auth_files(paths, config):
    state = Path(config['web']['state_dir'])
    auth = state / 'auth'
    auth.mkdir(parents=True, mode=0o700)
    db = auth / 'auth.sqlite3'
    db.touch(mode=0o600)
    return state, auth, db


def test_legacy_without_web_renders_disabled(installation, monkeypatch):
    args, paths, config, commands = installation
    del config['web']
    paths.config_file.write_text(yaml.safe_dump(config))
    paths.env_file.write_text('PM_DATA_DIR=' + str(paths.data_dir) + '\n')
    monkeypatch.setattr(install, '_prepare_web_state', lambda *a, **k: pytest.fail('legacy state creation'))
    install.apply_install(args)
    assert (paths.systemd_dir / units.WEB_SERVICE_NAME).is_file()
    assert commands == [['systemctl', 'daemon-reload']]
    assert not args.enable_web_service


@pytest.mark.parametrize('field,value', [('listen_host', 'localhost'), ('port', 0),
    ('allowed_cidrs', ['10.0.0.1/24']), ('default_account', 'hidden'), ('password', 'forbidden')])
def test_explicit_web_fail_closed(installation, field, value):
    args, paths, config, commands = installation
    config['web'][field] = value
    paths.config_file.write_text(yaml.safe_dump(config))
    with pytest.raises(ValueError):
        install.apply_install(args)
    assert not commands
    assert not paths.systemd_dir.exists()


@pytest.mark.parametrize('read,write,expected', [('/opt/pm', '/var/lib/web', 'yes'),
    ('/home/pm/app', '/var/lib/web', 'read-only'), ('/opt/pm', '/home/pm/web', 'no'),
    ('/root/app', '/var/lib/web', 'read-only'), ('/opt/pm', '/run/user/1000/web', 'no')])
def test_dynamic_hardening(installation, read, write, expected):
    _, paths, _, _ = installation
    paths = replace(paths, app_dir=Path(read), python_bin=Path(read) / '.venv/bin/python')
    settings = SimpleNamespace(state_dir=Path(write), data_dir=Path('/var/lib/data'),
        sqlite_db_path=Path('/srv/main/portfolio.sqlite3'), effects_db_path=Path('/srv/effects/e.sqlite3'),
        operation_state_db_path=Path('/srv/operations/o.sqlite3'))
    text = install.render_web_service_unit(paths, run_user='pm', settings=settings)
    assert f'ProtectHome={expected}\n' in text
    assert f'ReadWritePaths={write} /var/lib/data /srv/main -/srv/effects -/srv/operations\n' in text
    for line in ('Type=simple', 'NoNewPrivileges=yes', 'PrivateTmp=yes', 'ProtectSystem=strict',
                 'ProtectKernelTunables=yes', 'ProtectKernelModules=yes', 'ProtectControlGroups=yes',
                 'RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX', 'CapabilityBoundingSet=',
                 'MemoryHigh=96M', 'MemoryMax=160M'):
        assert line + '\n' in text
    assert 'LoadCredentialEncrypted' not in text


@pytest.mark.parametrize('bad', ['missing', 'auth_mode', 'db_mode', 'auth_owner', 'db_owner',
                                'state_link', 'auth_link', 'db_link', 'hardlink', 'directory'])
def test_auth_preflight_rejects_before_writes(installation, monkeypatch, bad):
    args, paths, config, commands = installation
    args.enable_web_service = True
    state, auth, db = auth_files(paths, config)
    if bad == 'missing':
        db.unlink()
    elif bad == 'auth_mode':
        auth.chmod(0o755)
    elif bad == 'db_mode':
        db.chmod(0o644)
    elif bad.endswith('_owner'):
        original = Path.lstat
        target = auth if bad == 'auth_owner' else db
        def wrong_owner(path, *a, **k):
            result = original(path, *a, **k)
            if path == target:
                return SimpleNamespace(st_mode=result.st_mode, st_nlink=result.st_nlink, st_uid=os.getuid() + 1)
            return result
        monkeypatch.setattr(Path, 'lstat', wrong_owner)
    elif bad.endswith('_link'):
        target = {'state_link': state, 'auth_link': auth, 'db_link': db}[bad]
        moved = target.with_name(target.name + '-actual')
        target.rename(moved)
        target.symlink_to(moved)
    elif bad == 'hardlink':
        os.link(db, auth / 'extra')
    else:
        db.unlink()
        db.mkdir()
    with pytest.raises(RuntimeError, match='mino admin auth init'):
        install.apply_install(args)
    assert not commands
    assert not paths.systemd_dir.exists()


def test_enable_only_web_and_custom_paths(installation):
    args, paths, config, commands = installation
    args.enable_web_service = True
    state, _, _ = auth_files(paths, config)
    paths.env_file.write_text('PM_SQLITE_DB_PATH=/srv/custom/main.sqlite3\nPM_OPERATION_STATE_DB_PATH=/srv/ops/state.sqlite3\n')
    result = install.apply_install(args)
    assert commands == [['systemctl', 'daemon-reload'], ['systemctl', 'enable', '--now', units.WEB_SERVICE_NAME]]
    assert state.stat().st_mode & 0o777 == 0o700
    assert state.stat().st_uid == os.getuid()
    text = (paths.systemd_dir / units.WEB_SERVICE_NAME).read_text()
    assert '/srv/custom' in text and '/srv/ops' in text and str(state) in text
    assert result['systemd']['enable_web_service']


def test_shell_option_parsing_and_forwarding():
    script = Path('scripts/install.sh').read_text()
    help_result = subprocess.run(['bash', 'scripts/install.sh', '--enable-web-service', '--help'], capture_output=True, text=True)
    assert help_result.returncode == 0 and '--enable-web-service' in help_result.stdout
    # Execute the actual forwarding function with a fake interpreter, never the bootstrap body.
    function = script.split('run_asset_installer() {', 1)[1].split('\n}', 1)[0]
    shell = 'set -u\nAPP_DIR=/fake\nCONFIG_DIR=/etc/pm\nDATA_DIR=/data\nREPORTS_DIR=/reports\nSYSTEMD_DIR=/units\nLAUNCHER=/bin/pm\nRUN_USER=pm\n'
    for flag in ('APPLY', 'ENABLE_TIMER', 'ENABLE_API_SERVICE', 'ENABLE_QUALITY_TIMER', 'ENABLE_HOLDINGS_EVENT_LISTENER', 'OVERWRITE_CONFIG', 'ENABLE_WEB_SERVICE'):
        shell += f'{flag}=' + ('true' if flag == 'ENABLE_WEB_SERVICE' else 'false') + '\n'
    shell += 'function /fake/.venv/bin/python() { printf "%s\\n" "$@"; }\n' + function
    result = subprocess.run(['bash', '-c', shell], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert '--enable-web-service' in result.stdout.splitlines()


@pytest.mark.parametrize('installed,active', [(False, 'inactive'), (True, 'inactive'), (True, 'active')])
def test_upgrade_optional_web_lifecycle(deployment, installed, active):
    c = deployment
    c.web_installed, c.web_active = installed, active
    result = c.apply(c.preview()['plan_sha256'])
    assert result['success'], result
    expected = [units.WEB_SERVICE_NAME] if active == 'active' else []
    assert result['active_optional_services'] == expected
    assert (units.WEB_SERVICE_NAME in result['acceptance']['service_states']) == bool(expected)
    for action in ('stop', 'start'):
        calls = [cmd for cmd in c.calls if cmd[:2] == ['systemctl', action]]
        assert any(units.WEB_SERVICE_NAME in cmd for cmd in calls) == bool(expected)


@pytest.mark.parametrize('failure', ['cwd', 'entry'])
def test_upgrade_web_failure_rolls_back(deployment, failure):
    c = deployment
    c.web_installed, c.web_active, c.web_failure = True, 'active', failure
    result = c.apply(c.preview()['plan_sha256'])
    assert result['status'] == 'activation_failed_restored'
    assert c.current.resolve() == c.previous
    assert units.WEB_SERVICE_NAME in result['rollback_acceptance']['service_states']
    assert c.web_active == 'active'


@pytest.mark.parametrize('failure', ['cwd', 'entry', 'working_directory'])
def test_upgrade_snapshot_rejects_wrong_web_identity(deployment, monkeypatch, failure):
    from src.maintenance import release_upgrade as upgrade
    c = deployment
    c.web_installed, c.web_active = True, 'active'
    if failure == 'working_directory':
        original = upgrade._show_optional
        def show(unit):
            result = original(unit)
            if unit == units.WEB_SERVICE_NAME:
                result['WorkingDirectory'] = '/wrong'
            return result
        monkeypatch.setattr(upgrade, '_show_optional', show)
    elif failure == 'cwd':
        (c.proc / '102/cwd').unlink()
        (c.proc / '102/cwd').symlink_to(c.old)
    else:
        (c.proc / '102/cmdline').write_bytes(b'/bad/python\0/bad/script\0')
    with pytest.raises(ValueError):
        c.preview()
    assert not any(cmd[:2] in (['systemctl', 'stop'], ['systemctl', 'start']) for cmd in c.calls)


def test_enable_without_web_still_validates_environment(installation):
    args, paths, config, commands = installation
    del config['web']
    args.enable_web_service = True
    paths.config_file.write_text(yaml.safe_dump(config))
    paths.env_file.write_text('PM_WEB_LISTEN_HOST=localhost\n')
    with pytest.raises(ValueError):
        install.apply_install(args)
    assert not commands


def test_existing_environment_preserves_yaml_data_path(installation):
    args, paths, config, _ = installation
    yaml_data = paths.data_dir.parent / 'yaml-data'
    config['data'] = {'dir': str(yaml_data)}
    config['storage']['sqlite'] = {'path': '/srv/yaml-main/db.sqlite3'}
    config['cash_flow'] = {'effects': {'db_path': '/srv/yaml-effects/db.sqlite3'}}
    paths.config_file.write_text(yaml.safe_dump(config))
    paths.env_file.write_text('PM_WEB_PORT=8768\n')
    settings, _ = install._load_install_web_settings(paths)
    assert settings.data_dir == yaml_data
    assert settings.data_dir != paths.data_dir
    assert settings.sqlite_db_path.parent == Path('/srv/yaml-main')
    assert settings.effects_db_path.parent == Path('/srv/yaml-effects')
    assert settings.port == 8768
    with pytest.raises(RuntimeError, match='conflicts with --data-dir'):
        install.apply_install(args)
    args.data_dir = str(yaml_data)
    install.apply_install(args)
    assert Path(config['web']['state_dir']).stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize('state', ['activating', 'deactivating', 'reloading'])
def test_web_transitional_states_block_preview(deployment, state):
    c = deployment
    c.web_installed, c.web_active = True, state
    with pytest.raises(ValueError, match='optional PM worker'):
        c.preview()
    assert not any(cmd[:2] in (['systemctl', 'stop'], ['systemctl', 'start']) for cmd in c.calls)


@pytest.mark.parametrize('substate', ['auto-restart', 'exited', 'dead'])
def test_web_active_requires_running(deployment, substate):
    c = deployment
    c.web_installed, c.web_active, c.web_substate = True, 'active', substate
    with pytest.raises(ValueError, match='optional PM worker'):
        c.preview()


@pytest.mark.parametrize('installed', [False, True])
@pytest.mark.parametrize('state', ['active', 'activating', 'deactivating', 'reloading'])
def test_web_started_during_pip_check_blocks_switch(deployment, monkeypatch, installed, state):
    from src.maintenance import release_upgrade as upgrade
    c = deployment
    c.web_installed = installed
    digest = c.preview()['plan_sha256']
    original = upgrade._run
    def run(command):
        result = original(command)
        if command[-2:] == ['pip', 'check']:
            c.web_installed, c.web_active = True, state
        return result
    monkeypatch.setattr(upgrade, '_run', run)
    result = c.apply(digest)
    assert result['status'] == 'activation_failed'
    assert c.current.resolve() == c.previous
    assert not any(cmd[:2] == ['systemctl', 'stop'] and units.API_SERVICE_NAME in cmd for cmd in c.calls)


@pytest.mark.parametrize('field,expected', [('app_dir', 'read-only'), ('python_bin', 'read-only'),
                                          ('data_dir', 'no')])
def test_protect_home_resolves_symlink_targets(installation, tmp_path, field, expected):
    _, paths, _, _ = installation
    settings, _ = install._load_install_web_settings(paths)
    link = tmp_path / 'link'
    link.symlink_to('/home/pm/linked-target')
    if field == 'data_dir':
        settings = replace(settings, data_dir=link)
    else:
        paths = replace(paths, **{field: link})
    text = install.render_web_service_unit(paths, run_user='pm', settings=settings)
    assert f'ProtectHome={expected}\n' in text


def test_home_prefix_boundary_and_optional_paths(installation, tmp_path):
    _, paths, _, _ = installation
    settings, _ = install._load_install_web_settings(paths)
    optional = tmp_path / 'missing effects'
    settings = replace(settings, effects_db_path=optional / 'db.sqlite3',
                       operation_state_db_path=optional / 'ops.sqlite3')
    paths = replace(paths, python_bin=Path('/home2/python'))
    text = install.render_web_service_unit(paths, run_user='pm', settings=settings)
    assert 'ProtectHome=yes\n' in text
    assert f'"-{optional}"' in text
    assert text.count(str(optional)) == 1
    optional.mkdir()
    text = install.render_web_service_unit(paths, run_user='pm', settings=settings)
    assert f'"{optional}"' in text and f'"-{optional}"' not in text


def test_systemd_path_quotes_and_control_characters():
    assert install._systemd_path_argument(Path('/srv/a "b\\c'), optional=True) == '"-/srv/a \\"b\\\\c"'
    assert install._systemd_path_argument(Path('/srv/10%')) == '/srv/10%%'
    for char in ('\n', '\r', '\t', '\x00'):
        with pytest.raises(ValueError, match='control'):
            install._systemd_path_argument(Path('/srv/a' + char))


@pytest.mark.parametrize('enabled', [False, True])
def test_state_dotdot_through_symlink_rejected_without_writes(installation, tmp_path, enabled):
    args, paths, config, commands = installation
    args.enable_web_service = enabled
    state, _, _ = auth_files(paths, config)
    (state / 'sub').mkdir()
    link = tmp_path / 'evil_link'
    link.symlink_to(state)
    config['web']['state_dir'] = str(link / 'sub' / '..')
    paths.config_file.write_text(yaml.safe_dump(config))
    with pytest.raises((ValueError, RuntimeError)):
        install.apply_install(args)
    assert not commands
    for directory in (paths.data_dir, paths.reports_dir, paths.systemd_dir, paths.launcher_path.parent):
        assert not directory.exists()


@pytest.mark.parametrize('bad', ['symlink', 'file', 'owner', 'unknown_user'])
def test_disabled_invalid_state_has_zero_creation(installation, tmp_path, monkeypatch, bad):
    args, paths, config, commands = installation
    state = Path(config['web']['state_dir'])
    if bad == 'symlink':
        state.symlink_to(tmp_path / 'destination')
    elif bad == 'file':
        state.touch()
    elif bad == 'owner':
        state.mkdir()
        monkeypatch.setattr(install.os, 'geteuid', lambda: os.getuid())
        monkeypatch.setattr(install.pwd, 'getpwnam', lambda name: SimpleNamespace(pw_uid=os.getuid() + 1))
    else:
        def unknown(name):
            raise KeyError(name)
        monkeypatch.setattr(install.pwd, 'getpwnam', unknown)
    with pytest.raises((ValueError, RuntimeError, KeyError)):
        install.apply_install(args)
    assert not commands
    assert not paths.systemd_dir.exists() and not paths.data_dir.exists()


def test_state_ownership_change_does_not_dereference(installation, monkeypatch):
    args, paths, _, commands = installation
    settings, _ = install._load_install_web_settings(paths)
    monkeypatch.setattr(install.os, 'geteuid', lambda: 0)
    install._prepare_web_state(settings, run_user=args.run_user)
    assert commands == [['chown', '-h', args.run_user, str(settings.state_dir.resolve())]]


def test_env_only_reapply_preserves_hardening(installation):
    args, paths, config, commands = installation
    state, _, _ = auth_files(paths, config)
    del config['web']
    paths.config_file.write_text(yaml.safe_dump(config))
    paths.env_file.write_text(f'PM_WEB_STATE_DIR={state}\nPM_WEB_PORT=8768\n')
    args.enable_web_service = True
    install.apply_install(args)
    first = (paths.systemd_dir / units.WEB_SERVICE_NAME).read_text()
    args.enable_web_service = False
    commands.clear()
    install.apply_install(args)
    assert (paths.systemd_dir / units.WEB_SERVICE_NAME).read_text() == first
    assert str(state) in first
    assert commands == [['systemctl', 'daemon-reload']]


def test_missing_target_config_never_reads_app_config(installation):
    args, paths, _, commands = installation
    paths.config_file.unlink()
    paths.app_dir.mkdir()
    (paths.app_dir / 'config.yaml').write_text('web:\n  listen_host: localhost\n')
    settings, configured = install._load_install_web_settings(paths)
    assert settings.port == 8767 and not configured
    install.build_plan(args)
    assert not commands


def test_first_enable_prepares_state_before_auth(installation):
    from src.web.auth import AuthStore
    args, paths, config, _ = installation
    state = Path(config['web']['state_dir'])
    assert not state.exists()
    install.apply_install(args)
    assert state.is_dir() and state.stat().st_mode & 0o777 == 0o700
    AuthStore.initialize(state / 'auth/auth.sqlite3', 'offline-test-password')
    args.enable_web_service = True
    install.apply_install(args)
    for filename, variable in [('scripts/install.sh', '$RUN_USER'), ('docs/deploy-linux.md', '${PM_RUN_USER}')]:
        text = Path(filename).read_text()
        text = text[text.index('To enable the read-only Web dashboard'):] if filename.endswith('.sh') else text[text.index('## 可选只读 Web 服务'):]
        prepare = text.index('--apply')
        init = text.index(f'sudo -u "{variable}"')
        enable = text.index('--apply --enable-web-service')
        assert prepare < init < enable


def test_installer_read_text_always_explicit_utf8():
    import ast
    tree = ast.parse(Path('scripts/install_linux.py').read_text(encoding='utf-8'))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == 'read_text']
    assert calls
    assert all(any(kw.arg == 'encoding' and isinstance(kw.value, ast.Constant)
                   and kw.value.value == 'utf-8' for kw in call.keywords) for call in calls)


def test_r2_api_base_url_environment_preflight(installation):
    _, paths, _, _ = installation
    paths.env_file.write_text('PM_WEB_PORT=8765\nPM_WEB_API_BASE_URL=http://127.0.0.1:8766\n')
    settings, configured = install._load_install_web_settings(paths)
    assert configured and settings.api_base_url == 'http://127.0.0.1:8766' and settings.port == 8765
    paths.env_file.write_text('PM_WEB_API_BASE_URL=http://example.com:8765\n')
    with pytest.raises(ValueError):
        install._load_install_web_settings(paths)


def test_r46_web_unit_and_settings_align_with_mino_default_data_dir(tmp_path, monkeypatch):
    """R46 P1-3: With HOME=/R46/home, comment-only mino.env, SQLite YAML without data.dir, and
    --data-dir /R46/A, API unit, Web unit (Environment + ReadWritePaths), load_web_settings, and
    launcher all align on /R46/A/portfolio.sqlite3 instead of /R46/home/.mino/data."""
    from src.web.config import load_web_settings

    fake_home = tmp_path / 'home'
    fake_home.mkdir()
    monkeypatch.setenv('HOME', str(fake_home))

    dir_a = tmp_path / 'A'
    dir_a.mkdir()
    web_state = tmp_path / 'web'
    etc_dir = tmp_path / 'etc'
    etc_dir.mkdir()
    cfg_file = etc_dir / 'config.yaml'
    cfg_file.write_text(
        yaml.safe_dump({
            'storage': {'backend': 'sqlite'},
            'notifications': {'feishu': {'enabled': False}},
            'web': {'state_dir': str(web_state)},
        }),
        encoding='utf-8',
    )
    env_file = etc_dir / 'mino.env'
    env_file.write_text('# existing\n', encoding='utf-8')

    args = install.build_parser().parse_args([
        '--app-dir', str(tmp_path / 'app'),
        '--config-dir', str(etc_dir),
        '--data-dir', str(dir_a),
        '--reports-dir', str(tmp_path / 'reports'),
        '--systemd-dir', str(tmp_path / 'systemd'),
        '--launcher', str(tmp_path / 'bin' / 'mino'),
        '--run-user', pwd.getpwuid(os.getuid()).pw_name,
        '--options-monitor-env-file', str(tmp_path / 'absent.env'),
    ])
    paths = install.build_paths(args)

    settings, configured = install._load_install_web_settings(paths)
    assert configured is True
    assert settings.data_dir.resolve() == dir_a.resolve()
    assert settings.sqlite_db_path.resolve() == (dir_a / 'portfolio.sqlite3').resolve()

    web_unit = install.render_web_service_unit(paths, run_user=args.run_user, settings=settings)
    api_unit = install.render_api_service_unit(paths, run_user=args.run_user, require_feishu_agent=False)
    launcher = install.render_launcher(paths)

    assert f'Environment=MINO_DEFAULT_DATA_DIR={paths.data_dir}' in web_unit
    assert f'Environment=MINO_DEFAULT_DATA_DIR={paths.data_dir}' in api_unit
    assert f'export MINO_DEFAULT_DATA_DIR="{paths.data_dir}"' in launcher
    rw_line = next(line for line in web_unit.splitlines() if line.startswith('ReadWritePaths='))
    assert str(paths.data_dir) in rw_line
    assert str(fake_home / '.mino' / 'data') not in rw_line

    # Direct runtime load_web_settings with unit env (MINO_DEFAULT_DATA_DIR only) resolves to dir_a,
    # while explicit MINO_DATA_DIR or YAML data.dir still takes precedence.
    runtime_settings = load_web_settings(
        cfg_file,
        environ={'MINO_DEFAULT_DATA_DIR': str(paths.data_dir)},
        repo_root=paths.app_dir,
    )
    assert runtime_settings.data_dir.resolve() == dir_a.resolve()
    assert runtime_settings.sqlite_db_path.resolve() == (dir_a / 'portfolio.sqlite3').resolve()

    explicit_dir = tmp_path / 'explicit'
    explicit_settings = load_web_settings(
        cfg_file,
        environ={'MINO_DEFAULT_DATA_DIR': str(paths.data_dir), 'MINO_DATA_DIR': str(explicit_dir)},
        repo_root=paths.app_dir,
    )
    assert explicit_settings.data_dir.resolve() == explicit_dir.resolve()
