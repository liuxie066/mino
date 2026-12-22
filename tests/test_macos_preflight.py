from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from scripts import mino


ROOT = Path(__file__).resolve().parents[1]


def test_strict_mino_launcher_rejects_missing_venv(tmp_path):
    shutil.copy2(ROOT / "mino", tmp_path / "mino")
    result = subprocess.run(
        [str(tmp_path / "mino"), "admin", "config", "futu-preflight"],
        env={**os.environ, "MINO_REQUIRE_VENV": "1"},
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 1
    assert "venv Python is unavailable" in result.stderr
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").symlink_to(sys.executable)
    result = subprocess.run(
        [str(tmp_path / "mino"), "admin", "config", "futu-preflight"],
        env={**os.environ, "MINO_REQUIRE_VENV": "1"},
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 1
    assert "venv Python is unavailable" in result.stderr


def test_feishu_preflight_propagates_each_failure(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts/macos_preflight.sh", tmp_path / "scripts/macos_preflight.sh")
    launcher = tmp_path / "mino"
    launcher.write_text("#!/bin/bash\nprintf '%s\\n' \"$*\" >> \"$CALLS\"\n[[ \"$*\" != \"$FAIL_COMMAND\" ]]\n")
    launcher.chmod(0o700)
    calls = tmp_path / "calls"
    first = "admin config doctor --require-secure-feishu --json"
    second = "admin audit events status --json"
    for failure, expected in ((first, [first]), (second, [first, second]), ("none", [first, second])):
        calls.unlink(missing_ok=True)
        result = subprocess.run(
            ["/bin/bash", str(tmp_path / "scripts/macos_preflight.sh")],
            env={**os.environ, "CALLS": str(calls), "FAIL_COMMAND": failure},
            capture_output=True, text=True, check=False, timeout=30,
        )
        assert result.returncode == (0 if failure == "none" else 1)
        assert calls.read_text().splitlines() == expected


def test_futu_preflight_requires_same_interpreter_sdk_and_ready_opend(monkeypatch, capsys):
    from src import config

    profiles = {
        "alpha": {"acc_id": 11, "host": "127.0.0.1", "port": 11111, "trd_env": "REAL", "trd_market": "HK"},
        "beta": {"acc_id": 22, "host": "127.0.0.1", "port": 11111, "trd_env": "REAL", "trd_market": "US"},
    }
    original_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: profiles if key == "futu.profiles" else original_get(key, default),
    )
    monkeypatch.setattr(config, "get_futu_account_settings", lambda account: profiles[account])

    class Context:
        state = {"program_status_type": "READY", "qot_logined": True, "trd_logined": True}

        def __init__(self, **_kwargs):
            pass

        def get_global_state(self):
            return 0, self.state

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "futu", types.SimpleNamespace(RET_OK=0, __version__="test", OpenQuoteContext=Context))
    assert mino.main(["admin", "config", "futu-preflight", "--json"]) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["success"] is True
    result = envelope["data"]
    assert result["accounts"] == ["alpha", "beta"]
    assert len(result["opend"]) == 1

    Context.state = {"program_status_type": "READY", "qot_logined": True, "trd_logined": False}
    assert mino.main(["admin", "config", "futu-preflight", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["details"]["issues"][0]["key"] == "futu.opend"

    monkeypatch.setitem(sys.modules, "futu", None)
    monkeypatch.setitem(sys.modules, "moomoo", None)
    assert mino.main(["admin", "config", "futu-preflight", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["details"]["issues"][0]["key"] == "futu.sdk"


def test_futu_preflight_supports_single_multi_empty_and_duplicate_acc_ids(monkeypatch, capsys):
    from src import config

    class Context:
        def __init__(self, **_kwargs):
            pass

        def get_global_state(self):
            return 0, {"program_status_type": "READY", "qot_logined": True, "trd_logined": True}

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "futu", types.SimpleNamespace(RET_OK=0, __version__="test", OpenQuoteContext=Context))
    original_get = config.get

    # 1. Empty / unconfigured futu.profiles (manual-only) fails closed with clear message
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: {} if key == "futu.profiles" else original_get(key, default),
    )
    assert mino.main(["admin", "config", "futu-preflight", "--json"]) == 1
    empty_err = json.loads(capsys.readouterr().out)["error"]["details"]
    assert empty_err["accounts"] == []
    assert empty_err["issues"] == [{"key": "futu.profiles", "error": "no Futu profiles configured"}]

    # 2. Single custom account succeeds
    solo = {"solo": {"acc_id": 101, "host": "127.0.0.1", "port": 11111, "trd_env": "REAL", "trd_market": "HK"}}
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: solo if key == "futu.profiles" else original_get(key, default),
    )
    assert mino.main(["admin", "config", "futu-preflight", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["accounts"] == ["solo"]

    # 3. Three accounts (N-account) with distinct acc_ids succeeds
    three = {
        "acct-c": {"acc_id": 303, "host": "127.0.0.1", "port": 11113, "trd_env": "REAL", "trd_market": "US"},
        "acct-a": {"acc_id": 101, "host": "127.0.0.1", "port": 11111, "trd_env": "REAL", "trd_market": "HK"},
        "acct-b": {"acc_id": 202, "host": "127.0.0.1", "port": 11112, "trd_env": "REAL", "trd_market": "HK"},
    }
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: three if key == "futu.profiles" else original_get(key, default),
    )
    assert mino.main(["admin", "config", "futu-preflight", "--json"]) == 0
    three_data = json.loads(capsys.readouterr().out)["data"]
    assert three_data["accounts"] == ["acct-a", "acct-b", "acct-c"]
    assert len(three_data["opend"]) == 3

    # 4. Duplicate acc_id across 3 accounts fails closed with duplicate broker account
    dup_three = {
        "acct-a": {"acc_id": 101, "host": "127.0.0.1", "port": 11111, "trd_env": "REAL", "trd_market": "HK"},
        "acct-b": {"acc_id": 202, "host": "127.0.0.1", "port": 11112, "trd_env": "REAL", "trd_market": "HK"},
        "acct-c": {"acc_id": 101, "host": "127.0.0.1", "port": 11113, "trd_env": "REAL", "trd_market": "US"},
    }
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: dup_three if key == "futu.profiles" else original_get(key, default),
    )
    assert mino.main(["admin", "config", "futu-preflight", "--json"]) == 1
    dup_issues = json.loads(capsys.readouterr().out)["error"]["details"]["issues"]
    assert {"key": "futu.profiles", "error": "duplicate broker account"} in dup_issues

    # 5. Explicit legacy [lx, sy] config remains fully compatible
    legacy_explicit = {
        "lx": {"acc_id": 11, "host": "127.0.0.1", "port": 11111, "trd_env": "REAL", "trd_market": "HK"},
        "sy": {"acc_id": 22, "host": "127.0.0.1", "port": 11112, "trd_env": "REAL", "trd_market": "HK"},
    }
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: legacy_explicit if key == "futu.profiles" else original_get(key, default),
    )
    assert mino.main(["admin", "config", "futu-preflight", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["accounts"] == ["lx", "sy"]


def test_quality_preflight_is_independent_of_daily_feishu_config(monkeypatch, capsys):
    from src import config

    values = {"quality.read_token": "private-token", "quality.accounts": ["lx"]}
    monkeypatch.setattr(config, "get", lambda key, default=None: values.get(key, default))
    assert mino.main(["admin", "config", "quality-preflight", "--json"]) == 0
    ok_env = json.loads(capsys.readouterr().out)
    assert ok_env["success"] is True
    assert ok_env["data"] == {"issues": []}
    values["quality.read_token"] = None
    assert mino.main(["admin", "config", "quality-preflight", "--json"]) == 1
    output = capsys.readouterr().out
    assert "private-token" not in output
    assert json.loads(output)["error"]["details"]["issues"][0]["key"] == "quality.read_token"


def test_native_lockf_skips_overlapping_run(tmp_path):
    if not Path("/usr/bin/lockf").exists():
        pytest.skip("macOS lockf is unavailable")
    lock = str(tmp_path / "scheduled.lock")
    first = subprocess.Popen(["/usr/bin/lockf", "-k", "-t", "0", lock, "/bin/sleep", "0.5"])
    try:
        time.sleep(0.1)
        second = subprocess.run(
            ["/usr/bin/lockf", "-k", "-t", "0", lock, "/usr/bin/true"],
            capture_output=True, check=False,
        )
        assert second.returncode != 0
    finally:
        first.wait(timeout=3)
    assert first.returncode == 0
