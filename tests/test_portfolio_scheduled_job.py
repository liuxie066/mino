from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (REPO_ROOT / "scripts" / "mino_scheduled_job.sh").resolve()
REAL_MINO = (REPO_ROOT / "mino").resolve()


def _fixture(tmp_path: Path):
    calls = tmp_path / "calls.log"
    mino = tmp_path / "mino"
    mino.write_text(
        """#!/usr/bin/env bash
set -u
if [[ "$1" == "admin" && "$2" == "config" && "$3" == "scheduled-scope" ]]; then
  if [[ -n "${MOCK_SCOPE_RAW:-}" ]]; then
    printf '%b' "${MOCK_SCOPE_RAW}"
    exit "${MOCK_SCOPE_EXIT:-0}"
  fi
  if [[ "${MOCK_SCOPE_EXIT:-0}" != "0" ]]; then
    echo "simulated scheduled-scope error" >&2
    exit "${MOCK_SCOPE_EXIT}"
  fi
  nav_val="${MOCK_NAV_ACCOUNTS-}"
  futu_val="${MOCK_FUTU_ACCOUNTS-}"
  nav_cfg="false"
  [[ -n "$nav_val" ]] && nav_cfg="true"
  futu_cfg="false"
  [[ -n "$futu_val" ]] && futu_cfg="true"
  printf 'NAV_CONFIGURED=%s\\nNAV_ACCOUNTS=%s\\nFUTU_CONFIGURED=%s\\nFUTU_ACCOUNTS=%s\\n' \
    "$nav_cfg" "$nav_val" "$futu_cfg" "$futu_val"
  exit 0
fi
printf '%s|port=%s\\n' "$*" "${FUTU_OPEND_PORT:-unset}" >> "$CALLS_LOG"
if [[ "${FAIL_ACCOUNT:-}" != "" && "$*" == *"--account ${FAIL_ACCOUNT}"* ]]; then
  exit 1
fi
""",
        encoding="utf-8",
    )
    mino.chmod(0o755)
    sy_env = tmp_path / "futu-sy.env"
    sy_env.write_text(
        "FUTU_OPEND_HOST=127.0.0.1\nFUTU_OPEND_PORT=11112\nFUTU_ACC_ID=test-sy\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "MINO_BIN": str(mino),
        "PORTFOLIO_FUTU_SY_ENV_FILE": str(sy_env),
        "CALLS_LOG": str(calls),
    }
    env.pop("FUTU_OPEND_PORT", None)
    return calls, sy_env, env


def _run(tmp_path: Path, mode: str, *, env_update=None):
    calls, sy_env, env = _fixture(tmp_path)
    env.update(env_update or {})
    result = subprocess.run(
        [str(SCRIPT), mode],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    lines = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    return result, lines, sy_env


def _run_with_real_scope_config(tmp_path: Path, mode: str, config_yaml: str, *, extra_env=None):
    """Run mino_scheduled_job.sh using real `mino admin config scheduled-scope` and logged write stubs."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(config_yaml, encoding="utf-8")
    calls = tmp_path / "calls.log"
    wrapper = tmp_path / "mino-wrapper"
    wrapper.write_text(
        f"""#!/usr/bin/env bash
set -u
if [[ "${{1:-}}" == "admin" && "${{2:-}}" == "config" && "${{3:-}}" == "scheduled-scope" ]]; then
  exec "{REAL_MINO}" "$@"
fi
printf '%s\\n' "$*" >> "$CALLS_LOG"
if [[ "${{FAIL_ACCOUNT:-}}" != "" && "$*" == *"--account ${{FAIL_ACCOUNT}}"* ]]; then
  exit 1
fi
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MINO_", "PM_", "PORTFOLIO_", "FUTU_"))
    }
    env.update({
        "MINO_BIN": str(wrapper),
        "MINO_CONFIG_FILE": str(cfg),
        "CALLS_LOG": str(calls),
    })
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        [str(SCRIPT), mode],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    lines = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    return result, lines


def test_morning_syncs_configured_accounts_then_runs_one_multi_account_nav_job(tmp_path):
    result, calls, _sy_env = _run(
        tmp_path,
        "morning",
        env_update={"MOCK_NAV_ACCOUNTS": "alpha,beta", "MOCK_FUTU_ACCOUNTS": "alpha,beta"},
    )

    assert result.returncode == 0
    assert calls == [
        "admin audit futu sync --account alpha --write --confirm --json --no-service|port=unset",
        "admin audit futu sync --account beta --write --confirm --json --no-service|port=unset",
        "admin job daily-job --accounts alpha,beta --write --confirm --json --no-service|port=unset",
    ]


def test_evening_only_syncs_configured_futu_accounts(tmp_path):
    result, calls, _sy_env = _run(
        tmp_path,
        "evening",
        env_update={"MOCK_NAV_ACCOUNTS": "alpha,beta", "MOCK_FUTU_ACCOUNTS": "alpha,beta"},
    )

    assert result.returncode == 0
    assert calls == [
        "admin audit futu sync --account alpha --write --confirm --json --no-service|port=unset",
        "admin audit futu sync --account beta --write --confirm --json --no-service|port=unset",
    ]


def test_sync_failure_still_attempts_all_futu_accounts_and_isolates_nav(tmp_path):
    result, calls, _sy_env = _run(
        tmp_path,
        "morning",
        env_update={
            "MOCK_NAV_ACCOUNTS": "alpha,beta",
            "MOCK_FUTU_ACCOUNTS": "alpha,beta",
            "FAIL_ACCOUNT": "alpha",
        },
    )

    assert result.returncode == 1
    assert [line.split("|", 1)[0] for line in calls] == [
        "admin audit futu sync --account alpha --write --confirm --json --no-service",
        "admin audit futu sync --account beta --write --confirm --json --no-service",
        "admin job daily-job --accounts alpha,beta --write --confirm --json --no-service",
    ]
    assert "Futu holdings sync failed for account alpha; continuing isolated NAV accounts" in result.stderr


def test_missing_legacy_sy_env_does_not_affect_explicit_legacy_account_config(tmp_path):
    calls, sy_env, env = _fixture(tmp_path)
    sy_env.unlink()
    env.update({"MOCK_NAV_ACCOUNTS": "lx,sy", "MOCK_FUTU_ACCOUNTS": "lx,sy"})

    result = subprocess.run(
        [str(SCRIPT), "morning"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0
    assert calls.read_text(encoding="utf-8").splitlines() == [
        "admin audit futu sync --account lx --write --confirm --json --no-service|port=unset",
        "admin audit futu sync --account sy --write --confirm --json --no-service|port=unset",
        "admin job daily-job --accounts lx,sy --write --confirm --json --no-service|port=unset",
    ]
    assert result.stderr == ""


def test_morning_resume_preserves_the_confirmed_balance_capture(tmp_path):
    result, calls, _ = _run(
        tmp_path,
        "morning-resume",
        env_update={"MOCK_NAV_ACCOUNTS": "demo,core", "MOCK_FUTU_ACCOUNTS": "demo"},
    )
    assert result.returncode == 0
    assert calls == ["admin job daily-job --accounts demo,core --write --confirm --json --no-service|port=unset"]


def test_real_config_single_multi_hybrid_and_legacy_explicit_scopes(tmp_path):
    # 1. Single account with Futu
    d1 = tmp_path / "solo"
    d1.mkdir()
    r1, c1 = _run_with_real_scope_config(
        d1,
        "morning",
        "nav:\n  accounts: [solo]\nfutu:\n  profiles:\n    solo:\n      host: 127.0.0.1\n      port: 11111\n",
    )
    assert r1.returncode == 0, r1.stderr
    assert c1 == [
        "admin audit futu sync --account solo --write --confirm --json --no-service",
        "admin job daily-job --accounts solo --write --confirm --json --no-service",
    ]

    # 2. Multi-account (3 NAV accounts, 2 Futu accounts)
    d2 = tmp_path / "hybrid"
    d2.mkdir()
    hybrid_cfg = (
        "nav:\n"
        "  accounts: [acct-a, acct-b, acct-c]\n"
        "futu:\n"
        "  profiles:\n"
        "    acct-c:\n"
        "      host: 127.0.0.1\n"
        "      port: 11112\n"
        "    acct-a:\n"
        "      host: 127.0.0.1\n"
        "      port: 11111\n"
    )
    r2_m, c2_m = _run_with_real_scope_config(d2, "morning", hybrid_cfg)
    assert r2_m.returncode == 0, r2_m.stderr
    assert c2_m == [
        "admin audit futu sync --account acct-a --write --confirm --json --no-service",
        "admin audit futu sync --account acct-c --write --confirm --json --no-service",
        "admin job daily-job --accounts acct-a,acct-b,acct-c --write --confirm --json --no-service",
    ]
    d2_e = tmp_path / "hybrid_eve"
    d2_e.mkdir()
    r2_e, c2_e = _run_with_real_scope_config(d2_e, "evening", hybrid_cfg)
    assert r2_e.returncode == 0, r2_e.stderr
    assert c2_e == [
        "admin audit futu sync --account acct-a --write --confirm --json --no-service",
        "admin audit futu sync --account acct-c --write --confirm --json --no-service",
    ]

    # 3. Explicit legacy [lx, sy] config remains fully compatible
    d3 = tmp_path / "legacy_explicit"
    d3.mkdir()
    legacy_cfg = (
        "nav:\n"
        "  accounts: [lx, sy]\n"
        "futu:\n"
        "  profiles:\n"
        "    lx:\n"
        "      host: 127.0.0.1\n"
        "      port: 11111\n"
        "    sy:\n"
        "      host: 127.0.0.1\n"
        "      port: 11112\n"
    )
    r3, c3 = _run_with_real_scope_config(d3, "morning", legacy_cfg)
    assert r3.returncode == 0, r3.stderr
    assert c3 == [
        "admin audit futu sync --account lx --write --confirm --json --no-service",
        "admin audit futu sync --account sy --write --confirm --json --no-service",
        "admin job daily-job --accounts lx,sy --write --confirm --json --no-service",
    ]


def test_real_config_manual_only_accounts_skip_futu_sync_cleanly(tmp_path):
    manual_cfg = "nav:\n  accounts: [manual-1]\nfutu:\n  profiles: {}\n"

    d_m = tmp_path / "manual_morning"
    d_m.mkdir()
    r_m, c_m = _run_with_real_scope_config(d_m, "morning", manual_cfg)
    assert r_m.returncode == 0, r_m.stderr
    assert c_m == ["admin job daily-job --accounts manual-1 --write --confirm --json --no-service"]

    d_r = tmp_path / "manual_resume"
    d_r.mkdir()
    r_r, c_r = _run_with_real_scope_config(d_r, "morning-resume", manual_cfg)
    assert r_r.returncode == 0, r_r.stderr
    assert c_r == ["admin job daily-job --accounts manual-1 --write --confirm --json --no-service"]

    d_e = tmp_path / "manual_evening"
    d_e.mkdir()
    r_e, c_e = _run_with_real_scope_config(d_e, "evening", manual_cfg)
    assert r_e.returncode == 0, r_e.stderr
    assert c_e == []
    assert "skipping evening Futu sync" in r_e.stderr


def test_real_config_empty_and_unconfigured_fail_closed_with_zero_writes(tmp_path):
    empty_cfg = "storage:\n  backend: sqlite\n"
    for mode in ("morning", "morning-resume", "evening"):
        case_dir = tmp_path / f"empty_{mode}"
        case_dir.mkdir()
        res, calls = _run_with_real_scope_config(case_dir, mode, empty_cfg)
        assert res.returncode == 1, f"{mode} should fail closed on empty config"
        assert calls == [], f"{mode} must execute zero writes on empty config"

    # Configured futu.profiles WITHOUT nav.accounts:
    # morning must fail closed BEFORE any Futu sync or NAV write!
    futu_only_cfg = (
        "futu:\n"
        "  profiles:\n"
        "    alpha:\n"
        "      host: 127.0.0.1\n"
        "      port: 11111\n"
    )
    d_fo_m = tmp_path / "futu_only_morning"
    d_fo_m.mkdir()
    r_fo_m, c_fo_m = _run_with_real_scope_config(d_fo_m, "morning", futu_only_cfg)
    assert r_fo_m.returncode == 1
    assert c_fo_m == []
    assert "nav.accounts" in r_fo_m.stderr

    d_fo_r = tmp_path / "futu_only_resume"
    d_fo_r.mkdir()
    r_fo_r, c_fo_r = _run_with_real_scope_config(d_fo_r, "morning-resume", futu_only_cfg)
    assert r_fo_r.returncode == 1
    assert c_fo_r == []

    # Evening only syncs futu.profiles and never starts daily-job
    d_fo_e = tmp_path / "futu_only_evening"
    d_fo_e.mkdir()
    r_fo_e, c_fo_e = _run_with_real_scope_config(d_fo_e, "evening", futu_only_cfg)
    assert r_fo_e.returncode == 0, r_fo_e.stderr
    assert c_fo_e == ["admin audit futu sync --account alpha --write --confirm --json --no-service"]


def test_scheduled_scope_cli_schema_json_shell_kv_and_fail_closed_guards(tmp_path):
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MINO_", "PM_", "PORTFOLIO_", "FUTU_"))
    }
    cfg = tmp_path / "scope.yaml"
    cfg.write_text(
        "nav:\n  accounts: [demo, core]\nfutu:\n  profiles:\n    core:\n      host: 127.0.0.1\n      port: 11111\n",
        encoding="utf-8",
    )
    env = {**clean_env, "MINO_CONFIG_FILE": str(cfg)}

    # 1. --schema
    s_res = subprocess.run(
        [str(REAL_MINO), "admin", "config", "scheduled-scope", "--schema"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert s_res.returncode == 0, s_res.stderr
    schema_obj = json.loads(s_res.stdout)
    assert schema_obj["command"] == "mino admin config scheduled-scope"
    assert schema_obj["admin_only"] is True

    # 2. --json
    j_res = subprocess.run(
        [str(REAL_MINO), "admin", "config", "scheduled-scope", "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert j_res.returncode == 0, j_res.stderr
    j_data = json.loads(j_res.stdout)["data"]
    assert j_data["read_only"] is True
    assert j_data["nav_configured"] is True
    assert j_data["nav_accounts"] == ["demo", "core"]
    assert j_data["futu_configured"] is True
    assert j_data["futu_accounts"] == ["core"]
    assert j_data["issues"] == []

    # 3. --shell-kv
    kv_res = subprocess.run(
        [str(REAL_MINO), "admin", "config", "scheduled-scope", "--shell-kv"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert kv_res.returncode == 0, kv_res.stderr
    assert kv_res.stdout.splitlines() == [
        "NAV_CONFIGURED=true",
        "NAV_ACCOUNTS=demo,core",
        "FUTU_CONFIGURED=true",
        "FUTU_ACCOUNTS=core",
    ]

    # 4. --shell-kv + --json conflict
    cf_res = subprocess.run(
        [str(REAL_MINO), "admin", "config", "scheduled-scope", "--shell-kv", "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert cf_res.returncode == 2

    # 5. Conflicting MINO_CONFIG_FILE vs PORTFOLIO_CONFIG_FILE fails closed (zero writes in script)
    conflict_dir = tmp_path / "conflict_run"
    conflict_dir.mkdir()
    r_conf, c_conf = _run_with_real_scope_config(
        conflict_dir,
        "morning",
        "nav:\n  accounts: [demo]\n",
        extra_env={"PORTFOLIO_CONFIG_FILE": str(tmp_path / "other.yaml")},
    )
    assert r_conf.returncode == 1
    assert c_conf == []

    # 6. Malicious / malformed shell-kv output is rejected without executing anything
    for idx, bad_raw in enumerate((
        "NAV_CONFIGURED=true\nNAV_ACCOUNTS=$(touch /tmp/should_not_run)\nFUTU_CONFIGURED=false\nFUTU_ACCOUNTS=\n",
        "NAV_CONFIGURED=true\nNAV_ACCOUNTS=alpha,\nFUTU_CONFIGURED=false\nFUTU_ACCOUNTS=\n",
        "NAV_CONFIGURED=true\nNAV_ACCOUNTS=--inject\nFUTU_CONFIGURED=false\nFUTU_ACCOUNTS=\n",
        "UNEXPECTED_KEY=1\nNAV_ACCOUNTS=alpha\nFUTU_ACCOUNTS=\n",
    )):
        case_dir = tmp_path / f"bad_kv_{idx}"
        case_dir.mkdir()
        res, calls, _ = _run(case_dir, "morning", env_update={"MOCK_SCOPE_RAW": bad_raw})
        assert res.returncode == 1, f"expected fail-closed on {bad_raw!r}"
        assert calls == []


@pytest.mark.parametrize("bad_yaml", [
    "nav:\n  accounts: 123\n",
    "nav:\n  accounts: [demo, true]\n",
    "nav:\n  accounts: [demo, null]\n",
    "nav:\n  accounts: [demo, 123]\n",
    "futu:\n  profiles: bad-scalar\n",
    "nav: [unclosed\n",
])
def test_scheduled_scope_rejects_malformed_config_files(tmp_path, bad_yaml):
    res, calls = _run_with_real_scope_config(tmp_path, "morning", bad_yaml)
    assert res.returncode == 1
    assert calls == []


def test_p1_non_mapping_and_invalid_key_futu_profiles_fail_closed_across_all_modes(tmp_path):
    """P1: non-mapping entries and non-str/whitespace keys in futu.profiles fail closed with zero writes."""
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MINO_", "PM_", "PORTFOLIO_", "FUTU_"))
    }

    # 1. Mixed valid + non-mapping string entry fails closed in morning, evening, and morning-resume
    mixed_bad_cfg = (
        "nav:\n"
        "  accounts: [acct-a, acct-b]\n"
        "futu:\n"
        "  profiles:\n"
        "    acct-a:\n"
        "      host: 127.0.0.1\n"
        "      port: 11111\n"
        "    acct-b: '127.0.0.1:11112'\n"
    )
    for mode in ("morning", "evening", "morning-resume"):
        case_dir = tmp_path / f"mixed_bad_{mode}"
        case_dir.mkdir()
        res, calls = _run_with_real_scope_config(case_dir, mode, mixed_bad_cfg)
        assert res.returncode != 0, f"expected fail-closed for {mode}"
        assert calls == [], f"expected zero writes for {mode}, got {calls}"

    # 2. Null entry in futu.profiles fails closed in both morning & evening (never treated as manual-only)
    null_profile_cfg = (
        "nav:\n"
        "  accounts: [acct-a]\n"
        "futu:\n"
        "  profiles:\n"
        "    acct-a: null\n"
    )
    for mode in ("morning", "evening"):
        case_dir = tmp_path / f"null_profile_{mode}"
        case_dir.mkdir()
        res, calls = _run_with_real_scope_config(case_dir, mode, null_profile_cfg)
        assert res.returncode != 0, f"null futu.profiles entry must fail closed in {mode}"
        assert calls == [], f"expected zero writes for null entry in {mode}"

    # 3. YAML bool key (yes -> True) and whitespace-padded key (" acct-a ") fail closed in CLI & script
    for label, bad_key_cfg in (
        (
            "bool_key",
            "nav:\n  accounts: [acct-a]\nfutu:\n  profiles:\n    yes:\n      host: 127.0.0.1\n      port: 11111\n",
        ),
        (
            "whitespace_key",
            'nav:\n  accounts: [acct-a]\nfutu:\n  profiles:\n    " acct-a ":\n      host: 127.0.0.1\n      port: 11111\n',
        ),
    ):
        cfg_file = tmp_path / f"{label}.yaml"
        cfg_file.write_text(bad_key_cfg, encoding="utf-8")
        env = {**clean_env, "MINO_CONFIG_FILE": str(cfg_file)}

        for flag in ("--json", "--shell-kv"):
            cli_res = subprocess.run(
                [str(REAL_MINO), "admin", "config", "scheduled-scope", flag],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert cli_res.returncode != 0, f"{label} ({flag}) must fail closed"

        for mode in ("morning", "evening", "morning-resume"):
            case_dir = tmp_path / f"{label}_{mode}"
            case_dir.mkdir()
            res, calls = _run_with_real_scope_config(case_dir, mode, bad_key_cfg)
            assert res.returncode != 0, f"{label} must fail closed in {mode}"
            assert calls == [], f"{label} must execute zero writes in {mode}"


def test_sqlite_backup_mode_invokes_consistent_recovery_with_online_quiesce_defaults(tmp_path):
    backup_root = tmp_path / "backups"
    result, calls, _ = _run(
        tmp_path,
        "sqlite-backup",
        env_update={"MINO_BACKUP_DIR": str(backup_root)},
    )
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    cmd = calls[0].split("|", 1)[0]
    assert cmd.startswith(
        f"admin storage backup --mode consistent-recovery --out {backup_root}/consistent-recovery-"
    )
    assert "--quiesce-mode online --timeout 30 --json" in cmd


def test_sqlite_backup_mode_respects_maintenance_quiesce_and_rejects_invalid_mode(tmp_path):
    backup_root = tmp_path / "backups"
    result, calls, _ = _run(
        tmp_path,
        "sqlite-backup",
        env_update={
            "MINO_BACKUP_DIR": str(backup_root),
            "MINO_BACKUP_QUIESCE_MODE": "maintenance",
            "MINO_BACKUP_TIMEOUT": "45",
        },
    )
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    assert "--quiesce-mode maintenance --timeout 45 --json" in calls[0]

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad_result, bad_calls, _ = _run(
        bad_dir,
        "sqlite-backup",
        env_update={"MINO_BACKUP_QUIESCE_MODE": "invalid-mode"},
    )
    assert bad_result.returncode == 2
    assert bad_calls == []
    assert "unsupported MINO_BACKUP_QUIESCE_MODE" in bad_result.stderr


def test_sqlite_backup_mode_rejects_empty_uppercase_and_empty_timeout(tmp_path):
    for idx, env_update in enumerate(
        (
            {"MINO_BACKUP_QUIESCE_MODE": ""},
            {"MINO_BACKUP_QUIESCE_MODE": "MAINTENANCE"},
            {"MINO_BACKUP_QUIESCE_MODE": "ONLINE"},
            {"MINO_BACKUP_QUIESCE_MODE": " maintenance "},
            {"MINO_BACKUP_TIMEOUT": ""},
        )
    ):
        case_dir = tmp_path / f"case-{idx}"
        case_dir.mkdir()
        result, calls, _ = _run(case_dir, "sqlite-backup", env_update=env_update)
        assert result.returncode == 2, f"expected exit 2 for {env_update}, got {result.returncode}"
        assert calls == []
