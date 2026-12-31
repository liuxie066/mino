"""Isolated end-to-end and unit regressions for Mino #152 new architecture.

Distinguishes real executions (real tarball build, real loopback HTTP server, real
SQLite 3-DB init/readback, real detached serve.py/serve_web.py processes, real PTY
closure) from simulated boundaries (local Release API fixture, uname OS shims,
simulated systemd/proc for release_upgrade). Zero mutation to user ~/.mino/ or host.
"""
from __future__ import annotations

import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import pty
import pwd
import re
import select
import shlex
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import termios
import threading
import time
import zipfile
import fcntl

import pytest
import yaml

from scripts import install_linux
from scripts.build_release_package import build as build_release_package
from src.maintenance import local_services
from src.maintenance import release_upgrade
from src.maintenance import service_units as units
from src.web.auth import AuthStore, inspect_auth_store
from src.web.config import (
    LEGACY_MANAGED_STATE_DIR,
    detect_ambiguous_managed_web_state_dir,
    load_web_settings,
)


ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _clean_home_env(home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MINO_", "PM_", "PORTFOLIO_", "FUTU_", "FEISHU_"))
    }
    env["HOME"] = str(home)
    if extra:
        env.update(extra)
    return env


def _build_release_archive(
    tmp_path: Path,
    *,
    version: str,
    historical: bool = False,
) -> tuple[Path, Path]:
    """Build a real release tarball + SHA256SUMS from current working tree (or historical shape)."""
    repo = tmp_path / f"repo-{version}-{'hist' if historical else 'curr'}"
    repo.mkdir(parents=True, exist_ok=True)
    tracked = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
    ).decode().split("\0")
    for rel in set(tracked) - {""}:
        src_path = ROOT / rel
        if not src_path.is_file():
            continue
        if historical and rel == "scripts/prepare_release.sh":
            continue
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst)
    (repo / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    if historical:
        # Remove scripts/prepare_release.sh from .gitattributes and build_release_package.py
        ga = (repo / ".gitattributes").read_text(encoding="utf-8")
        (repo / ".gitattributes").write_text(
            ga.replace("/scripts/prepare_release.sh -export-ignore\n", ""),
            encoding="utf-8",
        )
        # Build historical tar.gz directly via git archive (without new required check)
        subprocess.run(["git", "init", "--initial-branch=main", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-m", f"Historical {version}"],
            cwd=repo, check=True, capture_output=True,
        )
        dist = tmp_path / f"dist-{version}-hist"
        dist.mkdir(parents=True, exist_ok=True)
        archive = dist / f"mino-{version}.tar.gz"
        subprocess.run(
            ["git", "archive", "--format=tar.gz", f"--prefix=mino-{version}/",
             f"--output={archive}", "HEAD"],
            cwd=repo, check=True,
        )
        checksums = dist / "SHA256SUMS"
        sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        checksums.write_text(f"{sha}  {archive.name}\n", encoding="utf-8")
        return archive, checksums

    subprocess.run(["git", "init", "--initial-branch=main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "-m", f"Release {version}"],
        cwd=repo, check=True, capture_output=True,
    )
    return build_release_package(repo, tmp_path / f"dist-{version}")


def _build_real_pure_wheel(wheel_dir: Path, *, name: str = "mino_smoke_dep", version: str = "0.1.0") -> Path:
    """Build a valid PEP 427 pure-Python wheel using stdlib zipfile for real offline pip verification."""
    wheel_dir.mkdir(parents=True, exist_ok=True)
    dist_name = name.replace("-", "_")
    whl_path = wheel_dir / f"{dist_name}-{version}-py3-none-any.whl"
    dist_info = f"{dist_name}-{version}.dist-info"
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{dist_name}/__init__.py", f"VERSION = {version!r}\n")
        zf.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name.replace('_', '-')}\nVersion: {version}\n",
        )
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{dist_info}/RECORD", "")
    return whl_path


def _build_minimal_real_venv_release_archive(
    tmp_path: Path,
    *,
    version: str,
    req_line: str = "mino-smoke-dep==0.1.0",
) -> tuple[Path, Path]:
    """Build a minimal real release tarball whose ./mino runs inside the freshly created .venv."""
    dist = tmp_path / f"real-venv-dist-{version}"
    dist.mkdir(parents=True, exist_ok=True)
    archive = dist / f"mino-{version}.tar.gz"
    prefix = f"mino-{version}"
    files: dict[str, tuple[bytes, int]] = {
        f"{prefix}/VERSION": (f"{version}\n".encode("utf-8"), 0o644),
        f"{prefix}/requirements.txt": (f"{req_line}\n".encode("utf-8"), 0o644),
        f"{prefix}/SKILL.md": (b"# Mino Skill\n", 0o644),
        f"{prefix}/scripts/serve.py": (b"# smoke entrypoint\n", 0o644),
        f"{prefix}/scripts/mino.py": (b"# smoke entrypoint\n", 0o644),
        f"{prefix}/src/service/http.py": (b"# smoke entrypoint\n", 0o644),
        f"{prefix}/mino": (
            (
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                'APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
                '"$APP_DIR/.venv/bin/python" -I - "$APP_DIR" "$@" <<\'PY\'\n'
                "import json, pathlib, sys\n"
                "import mino_smoke_dep\n"
                "app_dir = pathlib.Path(sys.argv[1])\n"
                "args = sys.argv[2:]\n"
                "ver = (app_dir / 'VERSION').read_text(encoding='utf-8').strip()\n"
                "if args == ['--version']:\n"
                "    print(f'mino {ver}')\n"
                "elif args == ['--schema']:\n"
                "    print(json.dumps({'cli': 'mino', 'command': 'mino', 'version': ver, 'resources': {'account': {}, 'admin': {}}, 'smoke_dep': mino_smoke_dep.VERSION}))\n"
                "else:\n"
                "    raise SystemExit(2)\n"
                "PY\n"
            ).encode("utf-8"),
            0o755,
        ),
    }
    with tarfile.open(archive, "w:gz") as tf:
        root_info = tarfile.TarInfo(name=prefix)
        root_info.type = tarfile.DIRTYPE
        root_info.mode = 0o755
        tf.addfile(root_info)
        for rel_name, (data, mode) in files.items():
            info = tarfile.TarInfo(name=rel_name)
            info.size = len(data)
            info.mode = mode
            tf.addfile(info, io.BytesIO(data))
    checksums = dist / "SHA256SUMS"
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    checksums.write_text(f"{sha}  {archive.name}\n", encoding="utf-8")
    return archive, checksums


def _make_fake_python_shim(bin_dir: Path, *, pip_log: Path, fail_pip: bool = False) -> Path:
    """Fast venv/pip shim delegating all real Python execution (including mino CLI) to sys.executable."""
    shim = bin_dir / "python3.12"
    shim.write_text(
        f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys

args = [a for a in sys.argv[1:] if a != '-I']
if args[:2] == ['-m', 'venv']:
    target = Path(args[2])
    binary = target / 'bin' / 'python'
    binary.parent.mkdir(parents=True, exist_ok=True)
    (target / 'pyvenv.cfg').write_text('home = test-shim\\n', encoding='utf-8')
    if not binary.exists():
        binary.symlink_to(Path(__file__).resolve())
    raise SystemExit(0)
if '-m' in args:
    idx = args.index('-m')
    if idx + 1 < len(args) and args[idx + 1] == 'pip':
        with open({str(pip_log)!r}, 'a', encoding='utf-8') as log:
            log.write(json.dumps(args[idx + 2:]) + '\\n')
        if 'install' in args and ({str(fail_pip)} or os.environ.get('TEST_FAIL_PIP') == '1'):
            raise SystemExit(1)
        raise SystemExit(0)
os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
""",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


def _start_release_api_server(
    releases: dict[str, dict],
    latest_tag: str,
) -> tuple[HTTPServer, threading.Thread, str]:
    """Local loopback HTTP server mimicking GitHub Releases API + asset downloads."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            base = f"http://127.0.0.1:{self.server.server_port}"
            if self.path == "/releases/latest":
                entry = releases.get(latest_tag)
                if not entry:
                    self.send_response(404)
                    self.end_headers()
                    return
                self._send_release_json(base, entry)
                return
            if self.path.startswith("/releases/tags/"):
                tag = self.path.removeprefix("/releases/tags/")
                entry = releases.get(tag)
                if not entry:
                    self.send_response(404)
                    self.end_headers()
                    return
                self._send_release_json(base, entry)
                return
            if self.path.startswith("/download/"):
                _, _, tag, filename = self.path.split("/", 3)
                entry = releases.get(tag)
                if not entry or filename not in entry.get("files", {}):
                    self.send_response(404)
                    self.end_headers()
                    return
                data = Path(entry["files"][filename]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_response(404)
            self.end_headers()

        def _send_release_json(self, base: str, entry: dict):
            tag = entry["tag_name"]
            assets = [
                {
                    "name": name,
                    "browser_download_url": f"{base}/download/{tag}/{name}",
                }
                for name in entry.get("asset_names", list(entry.get("files", {}).keys()))
            ]
            payload = {
                "tag_name": entry.get("reported_tag_name", tag),
                "draft": entry.get("draft", False),
                "prerelease": entry.get("prerelease", False),
                "assets": assets,
            }
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}/releases"


# =====================================================================
# 1. Protocol 01: Fresh Install, Historical Stdin, OS/Python/Existing Guards
# =====================================================================


def test_install_clean_home_default_dir_from_repo_and_historical_stdin_no_cwd_decoy(tmp_path: Path):
    """Verify:
    - Clean HOME (zero MINO_* overrides) invoked inside git checkout installs into ~/.mino/current (never repo).
    - Distinct tags (0.9.1 current vs 0.2.47 historical) never collide in the Release fixture.
    - Stdin execution (`bash -s < scripts/install.sh`) installs a historical tarball lacking prepare_release.sh
      and ignores decoy scripts in CWD.
    - No config.yaml, DBs, auth, or services are created.
    """
    curr_ver = "0.9.1"
    curr_archive, curr_sums = _build_release_archive(tmp_path, version=curr_ver, historical=False)
    hist_ver = "0.2.47"
    hist_archive, hist_sums = _build_release_archive(tmp_path, version=hist_ver, historical=True)

    server, thread, api_url = _start_release_api_server(
        {
            f"v{curr_ver}": {
                "tag_name": f"v{curr_ver}",
                "files": {curr_archive.name: curr_archive, "SHA256SUMS": curr_sums},
            },
            f"v{hist_ver}": {
                "tag_name": f"v{hist_ver}",
                "files": {hist_archive.name: hist_archive, "SHA256SUMS": hist_sums},
            },
        },
        latest_tag=f"v{curr_ver}",
    )
    try:
        tools = tmp_path / "tools"
        tools.mkdir()
        pip_log = tmp_path / "pip.log"
        py_shim = _make_fake_python_shim(tools, pip_log=pip_log)

        # (a) Clean HOME, invoked from repo root WITHOUT --dir -> installs into $HOME/.mino/current
        home_a = tmp_path / "home-a"
        home_a.mkdir()
        env_a = _clean_home_env(
            home_a,
            {
                "PATH": f"{tools}:{os.environ['PATH']}",
                "MINO_RELEASE_API_URL": api_url,
            },
        )
        res = subprocess.run(
            ["bash", str(ROOT / "scripts/install.sh"), "--python", str(py_shim), "--json"],
            cwd=ROOT,
            env=env_a,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        payload = json.loads(res.stdout)
        expected_dir = home_a / ".mino" / "current"
        assert payload["success"] is True
        assert payload["app_dir"] == str(expected_dir)
        assert payload["cli_path"] == str(expected_dir / "mino")
        assert payload["skill_path"] == str(expected_dir / "SKILL.md")
        assert payload["version"] == curr_ver
        assert (expected_dir / "mino").is_file()
        assert (expected_dir / "scripts" / "prepare_release.sh").is_file()
        assert not (home_a / ".mino" / "config.yaml").exists()
        assert not (home_a / ".mino" / "data").exists()
        assert not (home_a / ".mino" / "web").exists()

        # (b) Stdin pipe mode installing historical archive with a decoy scripts/install.sh in CWD
        decoy_cwd = tmp_path / "decoy-cwd"
        (decoy_cwd / "scripts" / "lib").mkdir(parents=True)
        (decoy_cwd / "scripts" / "install.sh").write_text("echo HIJACKED >&2; exit 99\n", encoding="utf-8")
        (decoy_cwd / "scripts" / "lib" / "program_prepare.sh").write_text("echo HIJACKED >&2; exit 99\n", encoding="utf-8")

        home_b = tmp_path / "home-b"
        home_b.mkdir()
        env_b = _clean_home_env(
            home_b,
            {
                "PATH": f"{tools}:{os.environ['PATH']}",
                "MINO_RELEASE_API_URL": api_url,
            },
        )
        script_bytes = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        res_hist = subprocess.run(
            ["bash", "-s", "--", "--ref", f"v{hist_ver}", "--python", str(py_shim), "--json"],
            input=script_bytes,
            cwd=decoy_cwd,
            env=env_b,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_hist.returncode == 0, res_hist.stdout + res_hist.stderr
        assert "HIJACKED" not in res_hist.stderr
        hist_payload = json.loads(res_hist.stdout)
        assert hist_payload["version"] == hist_ver
        assert not (home_b / ".mino" / "current" / "scripts" / "prepare_release.sh").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_real_venv_offline_wheel_pip_check_and_cwd_python_decoy_isolation(tmp_path: Path):
    """Real Python 3.12 + real venv + real offline wheel + real pip check (NO fake python/venv/pip shim),
    invoked from a CWD containing malicious venv.py and pip.py decoys for both install.sh and prepare_release.sh.
    """
    ver_a = "0.9.2"
    ver_b = "0.9.3"
    wheel_dir = tmp_path / "real-wheels"
    _build_real_pure_wheel(wheel_dir, name="mino_smoke_dep", version="0.1.0")
    arch_a, sums_a = _build_minimal_real_venv_release_archive(tmp_path, version=ver_a)
    arch_b, sums_b = _build_minimal_real_venv_release_archive(tmp_path, version=ver_b)

    server, thread, api_url = _start_release_api_server(
        {
            f"v{ver_a}": {"tag_name": f"v{ver_a}", "files": {arch_a.name: arch_a, "SHA256SUMS": sums_a}},
            f"v{ver_b}": {"tag_name": f"v{ver_b}", "files": {arch_b.name: arch_b, "SHA256SUMS": sums_b}},
        },
        latest_tag=f"v{ver_b}",
    )
    try:
        decoy_cwd = tmp_path / "python-decoy-cwd"
        decoy_cwd.mkdir()
        (decoy_cwd / "venv.py").write_text("import sys; print('CWD_DECOY_RAN', file=sys.stderr); raise SystemExit(99)\n", encoding="utf-8")
        (decoy_cwd / "pip.py").write_text("import sys; print('CWD_DECOY_RAN', file=sys.stderr); raise SystemExit(99)\n", encoding="utf-8")

        # 1. Real prepare_release.sh --wheel-dir with REAL sys.executable and CWD decoys
        prep_target = tmp_path / "real-prepared-release"
        env_prep = _clean_home_env(
            tmp_path / "home-prep",
            {"MINO_RELEASE_API_URL": api_url},
        )
        r_prep = subprocess.run(
            [
                "bash", str(ROOT / "scripts/prepare_release.sh"),
                "--ref", f"v{ver_a}",
                "--dir", str(prep_target),
                "--wheel-dir", str(wheel_dir),
                "--python", sys.executable,
                "--json",
            ],
            cwd=decoy_cwd,
            env=env_prep,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert r_prep.returncode == 0, r_prep.stdout + r_prep.stderr
        assert "CWD_DECOY_RAN" not in r_prep.stderr
        prep_payload = json.loads(r_prep.stdout)
        assert prep_payload["success"] is True and prep_payload["version"] == ver_a
        receipt = json.loads((prep_target / ".mino-prepared-release.json").read_text(encoding="utf-8"))
        assert receipt["status"] == "prepared"
        # Confirm real venv installed the real wheel
        smoke_check = subprocess.run(
            [str(prep_target / ".venv/bin/python"), "-I", "-c", "import mino_smoke_dep; print(mino_smoke_dep.VERSION)"],
            capture_output=True, text=True, check=True,
        )
        assert smoke_check.stdout.strip() == "0.1.0"

        # 2. Real scripts/install.sh with real pip using PIP_NO_INDEX + PIP_FIND_LINKS (offline wheel via real pip) + CWD decoys
        inst_target = tmp_path / "real-installed-app"
        env_inst = _clean_home_env(
            tmp_path / "home-inst",
            {
                "MINO_RELEASE_API_URL": api_url,
                "PIP_NO_INDEX": "1",
                "PIP_FIND_LINKS": str(wheel_dir),
            },
        )
        r_inst = subprocess.run(
            [
                "bash", str(ROOT / "scripts/install.sh"),
                "--ref", f"v{ver_b}",
                "--dir", str(inst_target),
                "--python", sys.executable,
                "--json",
            ],
            cwd=decoy_cwd,
            env=env_inst,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert r_inst.returncode == 0, r_inst.stdout + r_inst.stderr
        assert "CWD_DECOY_RAN" not in r_inst.stderr
        inst_payload = json.loads(r_inst.stdout)
        assert inst_payload["success"] is True and inst_payload["version"] == ver_b
        # Real ./mino --schema inside the fresh venv executes and imports the installed wheel
        schema_run = subprocess.run([str(inst_target / "mino"), "--schema"], capture_output=True, text=True, check=True)
        assert json.loads(schema_run.stdout)["smoke_dep"] == "0.1.0"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_install_rejects_draft_prerelease_version_mismatch_unsupported_os_and_partial_dirs(tmp_path: Path):
    curr_ver = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    archive, sums = _build_release_archive(tmp_path, version=curr_ver)
    # Build a tarball whose internal VERSION is 0.2.48 while requested tag is v0.2.4 (tests exact version equality!)
    mismatch_ver = "0.2.4"
    mismatch_archive = tmp_path / f"mino-{mismatch_ver}.tar.gz"
    with tarfile.open(archive, "r:gz") as src, tarfile.open(mismatch_archive, "w:gz") as dst:
        for member in src.getmembers():
            extracted = src.extractfile(member) if member.isfile() else None
            new_name = member.name.replace(f"mino-{curr_ver}/", f"mino-{mismatch_ver}/", 1)
            member.name = new_name
            if member.name == f"mino-{mismatch_ver}/VERSION":
                # Keep VERSION as 0.2.4 but patch mino to print 0.2.48 to verify exact --version check
                data = f"{mismatch_ver}\n".encode("utf-8")
                member.size = len(data)
                import io
                dst.addfile(member, io.BytesIO(data))
            elif member.name == f"mino-{mismatch_ver}/mino":
                data = b"#!/usr/bin/env bash\nif [[ \"$1\" == \"--version\" ]]; then echo \"mino 0.2.48\"; exit 0; fi\nexit 0\n"
                member.size = len(data)
                import io
                dst.addfile(member, io.BytesIO(data))
            else:
                dst.addfile(member, extracted)
    mismatch_sums = tmp_path / "SHA256SUMS-mismatch"
    mismatch_sums.write_text(
        f"{hashlib.sha256(mismatch_archive.read_bytes()).hexdigest()}  {mismatch_archive.name}\n",
        encoding="utf-8",
    )

    # Build a tarball whose root directory `mino-1.2.3` is itself a symlink -> payload
    symroot_ver = "1.2.3"
    symroot_archive = tmp_path / f"mino-{symroot_ver}.tar.gz"
    with tarfile.open(symroot_archive, "w:gz") as tf:
        payload_dir = tarfile.TarInfo(name="payload")
        payload_dir.type = tarfile.DIRTYPE
        payload_dir.mode = 0o755
        tf.addfile(payload_dir)
        ver_info = tarfile.TarInfo(name="payload/VERSION")
        ver_bytes = f"{symroot_ver}\n".encode("utf-8")
        ver_info.size = len(ver_bytes)
        tf.addfile(ver_info, io.BytesIO(ver_bytes))
        root_link = tarfile.TarInfo(name=f"mino-{symroot_ver}")
        root_link.type = tarfile.SYMTYPE
        root_link.linkname = "payload"
        tf.addfile(root_link)
    symroot_sums = tmp_path / "SHA256SUMS-symroot"
    symroot_sums.write_text(
        f"{hashlib.sha256(symroot_archive.read_bytes()).hexdigest()}  {symroot_archive.name}\n",
        encoding="utf-8",
    )

    server, thread, api_url = _start_release_api_server(
        {
            "v9.0.1": {"tag_name": "v9.0.1", "draft": True, "files": {archive.name: archive, "SHA256SUMS": sums}},
            "v9.0.2": {"tag_name": "v9.0.2", "prerelease": True, "files": {archive.name: archive, "SHA256SUMS": sums}},
            f"v{mismatch_ver}": {
                "tag_name": f"v{mismatch_ver}",
                "files": {mismatch_archive.name: mismatch_archive, "SHA256SUMS": mismatch_sums},
            },
            f"v{symroot_ver}": {
                "tag_name": f"v{symroot_ver}",
                "files": {symroot_archive.name: symroot_archive, "SHA256SUMS": symroot_sums},
            },
        },
        latest_tag="v9.0.1",
    )
    try:
        tools = tmp_path / "tools"
        tools.mkdir()
        pip_log = tmp_path / "pip.log"
        py_shim = _make_fake_python_shim(tools, pip_log=pip_log)
        base_env = _clean_home_env(
            tmp_path / "home",
            {"PATH": f"{tools}:{os.environ['PATH']}", "MINO_RELEASE_API_URL": api_url},
        )

        # 1. Draft rejected
        r_draft = subprocess.run(
            ["bash", str(ROOT / "scripts/install.sh"), "--dir", str(tmp_path / "d-draft"), "--ref", "v9.0.1", "--python", str(py_shim), "--json"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        assert r_draft.returncode != 0
        assert json.loads(r_draft.stdout)["error_code"] == "RELEASE_NOT_OFFICIAL"
        assert not (tmp_path / "d-draft").exists()

        # 2. Prerelease rejected
        r_pre = subprocess.run(
            ["bash", str(ROOT / "scripts/install.sh"), "--dir", str(tmp_path / "d-pre"), "--ref", "v9.0.2", "--python", str(py_shim), "--json"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        assert r_pre.returncode != 0
        assert json.loads(r_pre.stdout)["error_code"] == "RELEASE_NOT_OFFICIAL"
        assert not (tmp_path / "d-pre").exists()

        # 3. Branch name rejected
        r_branch = subprocess.run(
            ["bash", str(ROOT / "scripts/install.sh"), "--dir", str(tmp_path / "d-branch"), "--ref", "main", "--python", str(py_shim), "--json"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        assert r_branch.returncode != 0
        assert json.loads(r_branch.stdout)["error_code"] == "INVALID_RELEASE_TAG"

        # 4. Exact CLI version equality (0.2.4 must NOT match 0.2.48!) + preserves partial dir on failure
        mismatch_dir = tmp_path / "d-mismatch"
        r_ver = subprocess.run(
            ["bash", str(ROOT / "scripts/install.sh"), "--dir", str(mismatch_dir), "--ref", f"v{mismatch_ver}", "--python", str(py_shim), "--json"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        assert r_ver.returncode != 0
        assert json.loads(r_ver.stdout)["error_code"] == "CLI_VERSION_MISMATCH"
        assert mismatch_dir.exists()  # Partial install preserved on failure!
        # Re-running on preserved partial dir MUST strictly report PARTIAL_OR_BROKEN_INSTALLATION (receipt is source_verified)
        r_rerun = subprocess.run(
            ["bash", str(ROOT / "scripts/install.sh"), "--dir", str(mismatch_dir), "--ref", f"v{mismatch_ver}", "--python", str(py_shim), "--json"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        assert r_rerun.returncode != 0
        assert json.loads(r_rerun.stdout)["error_code"] == "PARTIAL_OR_BROKEN_INSTALLATION"

        # 4b. Archive whose root mino-1.2.3 is itself a symlink MUST be rejected before creating dest
        symroot_dir = tmp_path / "d-symroot"
        r_symroot = subprocess.run(
            ["bash", str(ROOT / "scripts/install.sh"), "--dir", str(symroot_dir), "--ref", f"v{symroot_ver}", "--python", str(py_shim), "--json"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        assert r_symroot.returncode != 0
        assert json.loads(r_symroot.stdout)["error_code"] == "PACKAGE_VERIFICATION_FAILED"
        assert not symroot_dir.exists()

        # 5. Unsupported OS (simulated Windows/FreeBSD uname) rejected before download
        fake_os_bin = tmp_path / "fake-os-bin"
        fake_os_bin.mkdir()
        (fake_os_bin / "uname").write_text("#!/bin/sh\necho MINGW64_NT-10.0\n", encoding="utf-8")
        (fake_os_bin / "uname").chmod(0o755)
        r_os = subprocess.run(
            ["bash", str(ROOT / "scripts/install.sh"), "--dir", str(tmp_path / "d-win"), "--json"],
            env={**base_env, "PATH": f"{fake_os_bin}:{base_env['PATH']}"},
            capture_output=True, text=True, check=False,
        )
        assert r_os.returncode != 0
        assert json.loads(r_os.stdout)["error_code"] == "UNSUPPORTED_PLATFORM"

        # 6. Simulated Linux with missing/old Python prints Linux guidance before download
        fake_linux_bin = tmp_path / "fake-linux-bin"
        fake_linux_bin.mkdir()
        (fake_linux_bin / "uname").write_text("#!/bin/sh\necho Linux\n", encoding="utf-8")
        (fake_linux_bin / "uname").chmod(0o755)
        old_py = fake_linux_bin / "old-python"
        old_py.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
        old_py.chmod(0o755)
        r_py = subprocess.run(
            ["bash", str(ROOT / "scripts/install.sh"), "--dir", str(tmp_path / "d-linux-py"), "--python", str(old_py), "--json"],
            env={**base_env, "PATH": f"{fake_linux_bin}:{base_env['PATH']}"},
            capture_output=True, text=True, check=False,
        )
        assert r_py.returncode != 0
        py_payload = json.loads(r_py.stdout)
        assert py_payload["error_code"] == "PYTHON_VERSION_OR_VENV_UNSUPPORTED"
        assert py_payload["os"] == "linux"
        assert "python3.12-venv" in py_payload["hint"]

        # 7. Broken/partial dirs, file, symlink all stop before download
        broken = tmp_path / "d-broken"
        broken.mkdir()
        (broken / "VERSION").write_text("not-semver\n", encoding="utf-8")
        file_target = tmp_path / "d-file"
        file_target.write_text("x", encoding="utf-8")
        sym_target = tmp_path / "d-sym"
        sym_target.symlink_to(broken)
        for target, expected_code in (
            (broken, "PARTIAL_OR_BROKEN_INSTALLATION"),
            (file_target, "EXISTING_NON_DIRECTORY"),
            (sym_target, "EXISTING_INSTALLATION_SYMLINK"),
        ):
            r = subprocess.run(
                ["bash", str(ROOT / "scripts/install.sh"), "--dir", str(target), "--python", str(py_shim), "--json"],
                env=base_env, capture_output=True, text=True, check=False,
            )
            assert r.returncode != 0
            assert json.loads(r.stdout)["error_code"] == expected_code
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# =====================================================================
# 2. Protocol 02: Clean-HOME Independent Business Init & Readback
# =====================================================================


def test_protocol_02_clean_home_init_frozen_date_readback_and_guards(tmp_path: Path):
    home = tmp_path / "personal-home"
    home.mkdir()
    env = _clean_home_env(home)

    def run_mino(*args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), *args, "--json"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        return proc.returncode, json.loads(proc.stdout)

    frozen_date = "2026-12-27"
    # 1. Config init preview (zero writes)
    rc, prev = run_mino("admin", "config", "init", "--account", "main", "--cutover-date", frozen_date, "--manual-only")
    assert rc == 0 and prev["data"]["status"] == "preview"
    assert prev["data"]["config_file"] == str(home / ".mino" / "config.yaml")
    assert prev["data"]["planned"]["cutover_date"] == frozen_date
    assert prev["data"]["planned"]["web_visible_accounts"] == ["main"]
    assert prev["data"]["planned"]["futu_profiles"] == {}
    assert not (home / ".mino" / "config.yaml").exists()

    # 2. Config init apply + confirm (creates 0600 unified config, never overwrites)
    rc, created = run_mino("admin", "config", "init", "--account", "main", "--cutover-date", frozen_date, "--manual-only", "--apply", "--confirm")
    assert rc == 0 and created["data"]["status"] == "created"
    cfg_path = home / ".mino" / "config.yaml"
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    parsed = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert parsed["account"] == "main"
    assert parsed["nav"]["accounts"] == ["main"]
    assert parsed["quality"]["accounts"] == ["main"]
    assert parsed["futu"]["profiles"] == {}
    assert parsed["cash_flow"]["effects"]["cutover_date"] == frozen_date
    assert parsed["web"]["visible_accounts"] == ["main"]
    assert parsed["web"]["default_account"] == "main"
    assert parsed["web"]["state_dir"] == "~/.mino/web"

    # Repeat config init returns unchanged without overwriting
    rc, unchanged = run_mino("admin", "config", "init", "--account", "other", "--cutover-date", "2026-12-28", "--manual-only", "--apply", "--confirm")
    assert rc == 0 and unchanged["data"]["status"] == "unchanged"
    assert yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["account"] == "main"

    # 3. Config doctor verifies paths, cutover_date, relative effects db inside data_dir, web_state_dir
    rc, doc = run_mino("admin", "config", "doctor")
    assert rc == 0 and doc["success"] is True
    assert doc["data"]["data_dir"] == str(home / ".mino" / "data")
    assert doc["data"]["effects_db_path"] == str(home / ".mino" / "data" / "cash_flow_effects.sqlite3")
    assert doc["data"]["web_state_dir"] == str(home / ".mino" / "web")
    assert doc["data"]["logs_dir"] == str(home / ".mino" / "logs")
    assert doc["data"]["cutover_date"] == frozen_date
    assert doc["data"]["partial_sqlite_state"] is False

    # 4. Storage init cross-midnight mismatch rejected (2026-12-28 != configured 2026-12-27)
    rc, bad_date = run_mino("admin", "storage", "init", "--backend", "sqlite", "--cutover-date", "2026-12-28", "--confirm")
    assert rc != 0 and bad_date["error"]["code"] == "CUTOVER_DATE_MISMATCH"
    assert not (home / ".mino" / "data" / "portfolio.sqlite3").exists()

    # 5. Storage init preview -> confirm creates all 3 DBs at ~/.mino/data
    rc, st_prev = run_mino("admin", "storage", "init", "--backend", "sqlite", "--cutover-date", frozen_date)
    assert rc == 0 and st_prev["data"]["dry_run"] is True
    rc, st_ok = run_mino("admin", "storage", "init", "--backend", "sqlite", "--cutover-date", frozen_date, "--confirm")
    assert rc == 0 and st_ok["data"]["confirmed"] is True and st_ok["data"]["portfolio_write_seq"] == 0
    for name in ("portfolio.sqlite3", "cash_flow_effects.sqlite3", "mino_operation_state.sqlite3"):
        assert (home / ".mino" / "data" / name).is_file()

    # 6. Account create 「我的投资组合」(CNY, manual) preview -> confirm -> readback -> empty holdings
    rc, acct_prev = run_mino("account", "create", "--account", "main", "--display-name", "我的投资组合", "--base-currency", "CNY", "--sync-mode", "manual")
    assert rc == 0 and acct_prev["data"]["dry_run"] is True
    rc, acct_ok = run_mino("account", "create", "--account", "main", "--display-name", "我的投资组合", "--base-currency", "CNY", "--sync-mode", "manual", "--apply", "--confirm")
    assert rc == 0 and acct_ok["data"]["applied"] is True
    rc, acct_get = run_mino("account", "get", "--account", "main")
    assert rc == 0
    assert acct_get["data"]["display_name"] == "我的投资组合"
    assert acct_get["data"]["base_currency"] == "CNY"
    assert acct_get["data"]["sync_mode"] == "manual"
    rc, hold_list = run_mino("holding", "list", "--account", "main")
    assert rc == 0 and hold_list["data"]["count"] == 0

    # 7. Interrupted retry / existing ledger protection: repeat account create refused, storage re-init refused
    rc, dup_acct = run_mino("account", "create", "--account", "main", "--display-name", "我的投资组合", "--apply", "--confirm")
    assert rc != 0 and dup_acct["error"]["code"] == "ACCOUNT_ALREADY_EXISTS"
    rc, reinit_db = run_mino("admin", "storage", "init", "--backend", "sqlite", "--cutover-date", frozen_date, "--confirm")
    assert rc != 0  # Existing non-empty ledger cannot be reset!


# =====================================================================
# 3. Protocol 03: Web Auth, 3-DB Ledger Identity (v2), Chinese Path,
#    Detached PTY Survival, Multi-Instance & Foreign Port Protection
# =====================================================================


def _init_isolated_instance(base: Path, *, account: str = "main", web_port: int, api_port: int) -> dict[str, Path | int | str]:
    cfg_path = base / "config.yaml"
    data_dir = base / "data"
    web_dir = base / "web"
    logs_dir = base / "logs"
    cfg_payload = {
        "account": account,
        "initial_value": 0,
        "start_year": 2026,
        "data": {"dir": str(data_dir)},
        "storage": {"backend": "sqlite", "sqlite": {"path": ""}},
        "notifications": {"feishu": {"enabled": False}},
        "nav": {"accounts": [account]},
        "service": {"host": "127.0.0.1", "port": api_port},
        "quality": {"accounts": [account]},
        "futu": {"listener": {"mode": "off"}, "profiles": {}},
        "cash_flow": {"effects": {"cutover_date": "2026-12-27", "db_path": "cash_flow_effects.sqlite3"}},
        "web": {
            "listen_host": "127.0.0.1",
            "port": web_port,
            "allowed_cidrs": ["127.0.0.1/32", "::1/128"],
            "state_dir": str(web_dir),
            "api_base_url": f"http://127.0.0.1:{api_port}",
            "visible_accounts": [account],
            "default_account": account,
        },
    }
    base.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(yaml.safe_dump(cfg_payload, sort_keys=False, allow_unicode=True), encoding="utf-8")
    env = _clean_home_env(
        base / "home",
        {
            "MINO_CONFIG_FILE": str(cfg_path),
            "MINO_DATA_DIR": str(data_dir),
            "MINO_LOGS_DIR": str(logs_dir),
        },
    )
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "storage", "init", "--backend", "sqlite", "--cutover-date", "2026-12-27", "--confirm", "--json"],
        cwd=ROOT, env=env, check=True, capture_output=True, text=True,
    )
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "account", "create", "--account", account, "--display-name", "我的投资组合", "--base-currency", "CNY", "--sync-mode", "manual", "--apply", "--confirm", "--json"],
        cwd=ROOT, env=env, check=True, capture_output=True, text=True,
    )
    AuthStore.initialize(web_dir / "auth" / "auth.sqlite3", "test-secret-pw-123", username="user")
    return {
        "base": base,
        "config": cfg_path,
        "data_dir": data_dir,
        "web_dir": web_dir,
        "logs_dir": logs_dir,
        "api_port": api_port,
        "web_port": web_port,
        "env": env,
    }


def _web_login_and_get_csrf(web_port: int) -> tuple[str, str]:
    conn = http.client.HTTPConnection("127.0.0.1", web_port, timeout=5)
    try:
        conn.request(
            "POST",
            "/login",
            json.dumps({"username": "user", "password": "test-secret-pw-123"}),
            {
                "Host": f"127.0.0.1:{web_port}",
                "Origin": f"http://127.0.0.1:{web_port}",
                "Content-Type": "application/json",
            },
        )
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200, (resp.status, body)
        cookie_hdr = resp.getheader("Set-Cookie", "")
        cookie = cookie_hdr.split(";", 1)[0]
        conn.request("GET", "/", headers={"Host": f"127.0.0.1:{web_port}", "Cookie": cookie})
        home_resp = conn.getresponse()
        html = home_resp.read().decode("utf-8")
        assert home_resp.status == 200
        csrf = re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)
        return cookie, csrf
    finally:
        conn.close()


def _web_post_holding(web_port: int, cookie: str, csrf: str, *, asset_id: str) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", web_port, timeout=10)
    try:
        payload = {
            "broker": "中金财富",
            "asset_id": asset_id,
            "asset_name": "测试标的",
            "asset_type": "a_stock",
            "quantity": "10",
            "currency": "CNY",
        }
        conn.request(
            "POST",
            "/api/accounts/main/manual-holdings",
            json.dumps(payload),
            {
                "Host": f"127.0.0.1:{web_port}",
                "Origin": f"http://127.0.0.1:{web_port}",
                "Cookie": cookie,
                "X-CSRF-Token": csrf,
                "Content-Type": "application/json",
            },
        )
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw)
    finally:
        conn.close()


def test_cross_ledger_write_protection_chinese_path_legacy_v1_api_and_sub_db_drift(tmp_path: Path):
    """Real serve.py + real serve_web.py integration covering:
    1) Matching 3-DB under Chinese directory path -> normal write SUCCEEDS.
    2) Web starts before API; legacy /internal/web/v1-only server appears on API port -> write rejected, zero mutations, read-only still 200.
    3) API pointing to DB B (same account 'main') -> 409 LEDGER_MISMATCH, BOTH ledgers untouched.
    4) API with ONLY MINO_OPERATION_STATE_DB_PATH diverging -> 409 LEDGER_MISMATCH.
    """
    api_port = _free_port()
    web_port = _free_port()
    inst_a = _init_isolated_instance(tmp_path / "中文目录" / "账本A", api_port=api_port, web_port=web_port)
    inst_b = _init_isolated_instance(tmp_path / "中文目录" / "账本B", api_port=api_port, web_port=_free_port())

    procs: list[subprocess.Popen] = []
    legacy_server = None
    legacy_thread = None

    def start_proc(script: str, env: dict[str, str], host: str, port: int, extra_args: list[str] = ()):
        p = subprocess.Popen(
            [sys.executable, str(ROOT / script), "--host", host, "--port", str(port), *extra_args],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        procs.append(p)
        return p

    def stop_proc(p: subprocess.Popen):
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)

    try:
        # 1. Start Web A FIRST (API offline -> read-only works)
        web_a = start_proc("scripts/serve_web.py", inst_a["env"], "127.0.0.1", web_port, ["--config", str(inst_a["config"])])
        deadline = time.time() + 10
        while time.time() < deadline and not local_services._web_login_ok("127.0.0.1", web_port):
            time.sleep(0.1)
        assert local_services._web_login_ok("127.0.0.1", web_port)

        cookie, csrf = _web_login_and_get_csrf(web_port)

        # 2. Simulated /internal/web/v1-only HTTP stub starts on api_port (ignores new headers on v1, 404 on v2)
        v1_stub_hits: list[str] = []

        class V1LegacyHttpStubHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                v1_stub_hits.append(self.path)
                if self.path.startswith("/internal/web/v1/"):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({"success": True}).encode())
                else:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(json.dumps({"detail": "Not Found"}).encode())

            def log_message(self, *args):
                pass

        legacy_server = HTTPServer(("127.0.0.1", api_port), V1LegacyHttpStubHandler)
        legacy_thread = threading.Thread(target=legacy_server.serve_forever, daemon=True)
        legacy_thread.start()

        status, body = _web_post_holding(web_port, cookie, csrf, asset_id="600519")
        assert status == 409 and body["error_code"] == "LEDGER_MISMATCH"
        assert v1_stub_hits == ["/internal/web/v2/accounts/main/holdings"]
        legacy_server.shutdown()
        legacy_server.server_close()
        legacy_thread.join()
        legacy_server = None

        # 3. External unmanaged API B (different DB, same account 'main') starts on api_port -> 409 LEDGER_MISMATCH
        api_b = start_proc("scripts/serve.py", inst_b["env"], "127.0.0.1", api_port)
        deadline = time.time() + 10
        while time.time() < deadline and not local_services._api_health_ok("127.0.0.1", api_port):
            time.sleep(0.1)
        assert local_services._api_health_ok("127.0.0.1", api_port)

        status, body = _web_post_holding(web_port, cookie, csrf, asset_id="600519")
        assert status == 409 and body["error_code"] == "LEDGER_MISMATCH"
        stop_proc(api_b)

        # Verify BOTH DB A and DB B have zero holdings written!
        for inst in (inst_a, inst_b):
            with sqlite3.connect(inst["data_dir"] / "portfolio.sqlite3") as db:
                assert db.execute("SELECT COUNT(*) FROM holdings").fetchone()[0] == 0

        # 4. API A with ONLY MINO_OPERATION_STATE_DB_PATH overridden to another file -> 409 LEDGER_MISMATCH
        env_op_drift = {**inst_a["env"], "MINO_OPERATION_STATE_DB_PATH": str(tmp_path / "other_op.sqlite3")}
        api_drift = start_proc("scripts/serve.py", env_op_drift, "127.0.0.1", api_port)
        deadline = time.time() + 10
        while time.time() < deadline and not local_services._api_health_ok("127.0.0.1", api_port):
            time.sleep(0.1)
        status, body = _web_post_holding(web_port, cookie, csrf, asset_id="600519")
        assert status == 409 and body["error_code"] == "LEDGER_MISMATCH"
        stop_proc(api_drift)

        # 4b. API A with ONLY MINO_CASH_FLOW_EFFECTS_DB_PATH overridden to another file -> 409 LEDGER_MISMATCH
        other_effects = tmp_path / "other_effects.sqlite3"
        shutil.copy2(inst_a["data_dir"] / "cash_flow_effects.sqlite3", other_effects)
        env_eff_drift = {**inst_a["env"], "MINO_CASH_FLOW_EFFECTS_DB_PATH": str(other_effects)}
        api_eff_drift = start_proc("scripts/serve.py", env_eff_drift, "127.0.0.1", api_port)
        deadline = time.time() + 10
        while time.time() < deadline and not local_services._api_health_ok("127.0.0.1", api_port):
            time.sleep(0.1)
        status, body = _web_post_holding(web_port, cookie, csrf, asset_id="600519")
        assert status == 409 and body["error_code"] == "LEDGER_MISMATCH"
        stop_proc(api_eff_drift)
        with sqlite3.connect(inst_a["data_dir"] / "portfolio.sqlite3") as db:
            assert db.execute("SELECT COUNT(*) FROM holdings").fetchone()[0] == 0

        # 5. External unmanaged API A (no local PID file) with MATCHING 3-DB fingerprint under Chinese path -> SUCCEEDS!
        api_a = start_proc("scripts/serve.py", inst_a["env"], "127.0.0.1", api_port)
        deadline = time.time() + 10
        while time.time() < deadline and not local_services._api_health_ok("127.0.0.1", api_port):
            time.sleep(0.1)
        status, body = _web_post_holding(web_port, cookie, csrf, asset_id="600519")
        assert status == 201 and body["success"] is True
        with sqlite3.connect(inst_a["data_dir"] / "portfolio.sqlite3") as db:
            assert db.execute("SELECT COUNT(*) FROM holdings WHERE asset_id = '600519'").fetchone()[0] == 1
        with sqlite3.connect(inst_b["data_dir"] / "portfolio.sqlite3") as db:
            assert db.execute("SELECT COUNT(*) FROM holdings").fetchone()[0] == 0
        stop_proc(api_a)
        stop_proc(web_a)
    finally:
        if legacy_server is not None:
            legacy_server.shutdown()
            legacy_server.server_close()
            if legacy_thread is not None:
                legacy_thread.join()
        for p in procs:
            stop_proc(p)


def test_detached_pty_survival_multi_instance_and_security_guards(tmp_path: Path):
    """Real PTY terminal-close survival + independent API/Web lifecycle + guards."""
    api_port_a, web_port_a = _free_port(), _free_port()
    inst_a = _init_isolated_instance(tmp_path / "inst-a", api_port=api_port_a, web_port=web_port_a)

    # Also test auth status + corrupted auth DB detection
    bad_state = tmp_path / "corrupt-web"
    (bad_state / "auth").mkdir(parents=True, mode=0o700)
    bad_db = bad_state / "auth" / "auth.sqlite3"
    bad_db.write_bytes(b"not-a-sqlite-file")
    bad_db.chmod(0o600)
    corrupt_info = inspect_auth_store(bad_db)
    assert corrupt_info["status"] == "corrupted"
    rc_bad_auth = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "auth", "status", "--state-dir", str(bad_state), "--json"],
        cwd=ROOT, env=inst_a["env"], capture_output=True, text=True, check=False,
    )
    assert rc_bad_auth.returncode == 1
    assert json.loads(rc_bad_auth.stdout)["error"]["code"] == "AUTH_STORE_CORRUPTED"

    # Personal API start must reject non-loopback Lynx endpoint via env
    lynx_env = {**inst_a["env"], "MINO_LYNX_API_ENABLED": "true", "MINO_LYNX_API_BIND_HOST": "100.64.0.10"}
    r_lynx = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
        cwd=ROOT, env=lynx_env, capture_output=True, text=True, check=False,
    )
    assert r_lynx.returncode == 1
    assert json.loads(r_lynx.stdout)["error"]["code"] == "NON_LOOPBACK_ENDPOINT_REJECTED"

    # Launch BOTH API and Web inside a REAL controlling PTY with a live session leader that stays
    # alive until closing master_fd delivers kernel SIGHUP (exit 129) to the controlling session!
    master_fd, slave_fd = pty.openpty()

    def _attach_controlling_pty():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        os.tcsetpgrp(0, os.getpgrp())

    pty_leader_code = (
        "import signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGHUP, lambda *a: sys.exit(129))\n"
        f"subprocess.run([sys.executable, {str(ROOT / 'scripts/mino.py')!r}, 'admin', 'service', 'api', 'start', '--json'], check=True)\n"
        f"subprocess.run([sys.executable, {str(ROOT / 'scripts/mino.py')!r}, 'admin', 'service', 'web', 'start', '--check-account', 'main', '--json'], check=True)\n"
        "print('READY_FOR_HUP', flush=True)\n"
        "time.sleep(30)\n"
    )
    shell_proc = subprocess.Popen(
        [sys.executable, "-c", pty_leader_code],
        cwd=ROOT,
        env=inst_a["env"],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        preexec_fn=_attach_controlling_pty,
        close_fds=True,
    )
    os.close(slave_fd)
    inst_c_env = None
    try:
        buf = b""
        deadline = time.time() + 25
        while time.time() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if chunk:
                    buf += chunk
                    if b"READY_FOR_HUP" in buf:
                        break
            if shell_proc.poll() is not None:
                break
        assert b"READY_FOR_HUP" in buf, buf.decode("utf-8", errors="replace")
        # Session leader MUST still be alive when we close the controlling PTY master!
        assert shell_proc.poll() is None
        os.close(master_fd)
        master_fd = -1
        # Closing the controlling PTY master sends real kernel SIGHUP (exit 129) to the live session leader!
        shell_rc = shell_proc.wait(timeout=10)
        assert shell_rc == 129, f"expected real kernel SIGHUP exit 129, got {shell_rc}"

        # From this completely separate process (outside the closed PTY), verify both services survived!
        time.sleep(0.3)
        api_st = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "status", "--json"],
            cwd=ROOT, env=inst_a["env"], capture_output=True, text=True, check=False,
        )
        assert api_st.returncode == 0, api_st.stdout + api_st.stderr
        api_data = json.loads(api_st.stdout)["data"]
        assert api_data["status"] == "running" and api_data["healthy"] is True
        assert Path(api_data["log_file"]).parent == inst_a["logs_dir"]
        assert Path(api_data["pid_file"]).parent == inst_a["logs_dir"]

        web_st = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "status", "--check-account", "missing_acct", "--json"],
            cwd=ROOT, env=inst_a["env"], capture_output=True, text=True, check=False,
        )
        assert web_st.returncode == 0, web_st.stdout + web_st.stderr
        web_env_json = json.loads(web_st.stdout)
        web_data = web_env_json["data"]
        assert web_data["status"] == "running" and web_data["healthy"] is True and web_data["write_capable"] is True
        assert any("missing_acct" in w for w in web_env_json["warnings"])

        # Login over loopback HTTP from separate process and confirm portfolio visible
        cookie, _csrf = _web_login_and_get_csrf(web_port_a)
        conn = http.client.HTTPConnection("127.0.0.1", web_port_a, timeout=5)
        try:
            conn.request("GET", "/api/accounts", headers={"Host": f"127.0.0.1:{web_port_a}", "Cookie": cookie})
            resp = conn.getresponse()
            accts = json.loads(resp.read())
            assert resp.status == 200
            assert any(a["account_id"] == "main" and a["display_name"] == "我的投资组合" for a in accts["accounts"])
        finally:
            conn.close()

        # Second instance B targeting the SAME port as A must fail PORT_IN_USE without stopping A!
        inst_b = _init_isolated_instance(tmp_path / "inst-b", api_port=api_port_a, web_port=web_port_a)
        r_port = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
            cwd=ROOT, env=inst_b["env"], capture_output=True, text=True, check=False,
        )
        assert r_port.returncode == 1
        assert json.loads(r_port.stdout)["error"]["code"] == "PORT_IN_USE"
        assert local_services._api_health_ok("127.0.0.1", api_port_a)  # Instance A untouched!

        # Simultaneous dual instances (A on P1/W1, C on P2/W2): independent start, stop A, C stays healthy, stop C!
        api_port_c, web_port_c = _free_port(), _free_port()
        inst_c = _init_isolated_instance(tmp_path / "inst-c", api_port=api_port_c, web_port=web_port_c)
        inst_c_env = inst_c["env"]
        r_c_api = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
            cwd=ROOT, env=inst_c_env, capture_output=True, text=True, check=False,
        )
        assert r_c_api.returncode == 0, r_c_api.stdout + r_c_api.stderr
        r_c_web = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "start", "--json"],
            cwd=ROOT, env=inst_c_env, capture_output=True, text=True, check=False,
        )
        assert r_c_web.returncode == 0, r_c_web.stdout + r_c_web.stderr

        # Stop Instance A cleanly and assert stopped=True while Instance C remains running & healthy
        stop_a_web = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "stop", "--json"],
            cwd=ROOT, env=inst_a["env"], capture_output=True, text=True, check=False,
        )
        assert stop_a_web.returncode == 0 and json.loads(stop_a_web.stdout)["data"]["stopped"] is True
        stop_a_api = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "stop", "--json"],
            cwd=ROOT, env=inst_a["env"], capture_output=True, text=True, check=False,
        )
        assert stop_a_api.returncode == 0 and json.loads(stop_a_api.stdout)["data"]["stopped"] is True
        assert not local_services._api_health_ok("127.0.0.1", api_port_a)
        assert local_services._api_health_ok("127.0.0.1", api_port_c)
        assert local_services._web_login_ok("127.0.0.1", web_port_c)

        # Now stop Instance C cleanly and assert stopped=True
        stop_c_web = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "stop", "--json"],
            cwd=ROOT, env=inst_c_env, capture_output=True, text=True, check=False,
        )
        assert stop_c_web.returncode == 0 and json.loads(stop_c_web.stdout)["data"]["stopped"] is True
        stop_c_api = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "stop", "--json"],
            cwd=ROOT, env=inst_c_env, capture_output=True, text=True, check=False,
        )
        assert stop_c_api.returncode == 0 and json.loads(stop_c_api.stdout)["data"]["stopped"] is True
    finally:
        if master_fd >= 0:
            os.close(master_fd)
        if shell_proc.poll() is None:
            shell_proc.kill()
            shell_proc.wait(timeout=5)
        for env_cleanup in [inst_a["env"], *([inst_c_env] if inst_c_env else [])]:
            subprocess.run(
                [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "stop", "--json"],
                cwd=ROOT, env=env_cleanup, capture_output=True, text=True, check=False,
            )
            subprocess.run(
                [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "stop", "--json"],
                cwd=ROOT, env=env_cleanup, capture_output=True, text=True, check=False,
            )


# =====================================================================
# 4. Managed Linux Legacy Preservation & Real prepare_release -> Upgrade
# =====================================================================


def test_managed_linux_legacy_unit_and_launcher_preserve_web_state_dir(tmp_path: Path, monkeypatch):
    home = tmp_path / "user-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    # 1. Pre-#152 managed unit (ONLY MINO_DEFAULT_DATA_DIR, no YAML web.state_dir, no MINO_DEFAULT_WEB_STATE_DIR)
    managed_cfg = tmp_path / "etc-mino" / "config.yaml"
    managed_cfg.parent.mkdir(parents=True)
    managed_cfg.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")

    old_unit_settings = load_web_settings(
        managed_cfg,
        environ={"MINO_DEFAULT_DATA_DIR": "/var/lib/mino/data"},
        repo_root=ROOT,
    )
    assert old_unit_settings.state_dir == LEGACY_MANAGED_STATE_DIR

    # 2. Personal install (no MINO_DEFAULT_DATA_DIR) defaults to ~/.mino/web
    personal_settings = load_web_settings(managed_cfg, environ={}, repo_root=ROOT)
    assert personal_settings.state_dir == home / ".mino" / "web"

    # 3. Ambiguous old launcher with explicit MINO_DATA_DIR + existing legacy auth DB fails closed until --state-dir given
    fake_legacy = tmp_path / "legacy-var-web"
    AuthStore.initialize(fake_legacy / "auth" / "auth.sqlite3", "legacy-pw-123")
    ambiguous = detect_ambiguous_managed_web_state_dir(
        managed_cfg,
        environ={"MINO_DATA_DIR": str(tmp_path / "managed-data")},
        repo_root=ROOT,
        legacy_managed_state_dir=fake_legacy,
    )
    assert ambiguous is not None
    assert ambiguous["legacy_managed_state_dir"] == str(fake_legacy)
    # Once explicit MINO_WEB_STATE_DIR is bound, ambiguity disappears!
    assert detect_ambiguous_managed_web_state_dir(
        managed_cfg,
        environ={"MINO_DATA_DIR": str(tmp_path / "managed-data"), "MINO_WEB_STATE_DIR": str(fake_legacy)},
        repo_root=ROOT,
        legacy_managed_state_dir=fake_legacy,
    ) is None

    # 4. New install_linux.py custom --web-state-dir propagates to unit, launcher, and _load_install_web_settings,
    #    AND is preserved across a subsequent plain re-render without --web-state-dir!
    custom_web = tmp_path / "custom-managed-web"
    systemd_dir = tmp_path / "systemd"
    launcher_path = tmp_path / "bin" / "mino"
    systemd_dir.mkdir(parents=True)
    launcher_path.parent.mkdir(parents=True)
    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(managed_cfg.parent),
        "--data-dir", str(tmp_path / "managed-data"),
        "--web-state-dir", str(custom_web),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(systemd_dir),
        "--launcher", str(launcher_path),
        "--run-user", pwd.getpwuid(os.getuid()).pw_name,
    ])
    paths = install_linux.build_paths(args)
    loaded, _ = install_linux._load_install_web_settings(paths)
    assert loaded.state_dir == custom_web
    web_unit_text = install_linux.render_web_service_unit(paths, run_user="mino", settings=loaded)
    launcher_text = install_linux.render_launcher(paths, effective_web_state_dir=loaded.state_dir)
    assert f"MINO_DEFAULT_WEB_STATE_DIR={custom_web}" in web_unit_text
    assert f'MINO_DEFAULT_WEB_STATE_DIR="{custom_web}"' in launcher_text

    # Persist rendered unit + launcher, then build_paths WITHOUT --web-state-dir -> must preserve custom_web!
    (systemd_dir / units.WEB_SERVICE_NAME).write_text(web_unit_text, encoding="utf-8")
    launcher_path.write_text(launcher_text, encoding="utf-8")
    plain_args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(managed_cfg.parent),
        "--data-dir", str(tmp_path / "managed-data"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(systemd_dir),
        "--launcher", str(launcher_path),
        "--run-user", pwd.getpwuid(os.getuid()).pw_name,
    ])
    plain_paths = install_linux.build_paths(plain_args)
    assert plain_paths.web_state_dir == custom_web

    # 5. EnvironmentFile-only PM_WEB_STATE_DIR binds BOTH preflight and rendered launcher/web unit to /onlyenv!
    onlyenv_dir = tmp_path / "onlyenv-web"
    env_only_cfg_dir = tmp_path / "etc-onlyenv"
    env_only_cfg_dir.mkdir()
    (env_only_cfg_dir / "config.yaml").write_text("storage:\n  backend: sqlite\n", encoding="utf-8")
    (env_only_cfg_dir / "mino.env").write_text(f"PM_WEB_STATE_DIR={onlyenv_dir}\n", encoding="utf-8")
    env_only_args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(env_only_cfg_dir),
        "--data-dir", str(tmp_path / "managed-data"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd-onlyenv"),
        "--launcher", str(tmp_path / "bin-onlyenv/mino"),
        "--run-user", pwd.getpwuid(os.getuid()).pw_name,
    ])
    env_only_paths = install_linux.build_paths(env_only_args)
    env_only_settings, _ = install_linux._load_install_web_settings(env_only_paths)
    assert env_only_settings.state_dir == onlyenv_dir
    assert f'MINO_DEFAULT_WEB_STATE_DIR="{onlyenv_dir}"' in install_linux.render_launcher(
        env_only_paths,
        effective_web_state_dir=env_only_settings.state_dir,
        force_env_web_state=install_linux._env_file_overrides_web_state_dir(env_only_paths),
    )
    assert f"MINO_DEFAULT_WEB_STATE_DIR={onlyenv_dir}" in install_linux.render_web_service_unit(
        env_only_paths, run_user="mino", settings=env_only_settings
    )

    # 6. YAML web.state_dir=fromyaml + EnvironmentFile PM_WEB_STATE_DIR=fromenv:
    #    actually execute the rendered launcher env logic and confirm load_web_settings resolves to fromenv!
    from_yaml = tmp_path / "fromyaml"
    from_env = tmp_path / "fromenv"
    conflict_cfg_dir = tmp_path / "etc-conflict"
    conflict_cfg_dir.mkdir()
    (conflict_cfg_dir / "config.yaml").write_text(
        f"storage:\n  backend: sqlite\nweb:\n  state_dir: {from_yaml}\n",
        encoding="utf-8",
    )
    (conflict_cfg_dir / "mino.env").write_text(f"PM_WEB_STATE_DIR={from_env}\n", encoding="utf-8")
    conflict_args = install_linux.build_parser().parse_args([
        "--app-dir", str(ROOT),
        "--config-dir", str(conflict_cfg_dir),
        "--data-dir", str(tmp_path / "managed-data"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd-conflict"),
        "--launcher", str(tmp_path / "bin-conflict/mino"),
        "--python", sys.executable,
        "--run-user", pwd.getpwuid(os.getuid()).pw_name,
    ])
    conflict_paths = install_linux.build_paths(conflict_args)
    conflict_settings, _ = install_linux._load_install_web_settings(conflict_paths)
    assert conflict_settings.state_dir == from_env
    rendered_launcher = install_linux.render_launcher(
        conflict_paths,
        effective_web_state_dir=conflict_settings.state_dir,
        force_env_web_state=install_linux._env_file_overrides_web_state_dir(conflict_paths),
    )
    # Run the real rendered launcher env prologue in bash and check what load_web_settings sees!
    probe_script = tmp_path / "probe_launcher.sh"
    probe_body = rendered_launcher.replace(
        f'exec "{sys.executable}" "{ROOT / "scripts" / "mino.py"}" "$@"',
        f'exec "{sys.executable}" -c "from src.web.config import load_web_settings; print(load_web_settings().state_dir)"',
    )
    probe_script.write_text(probe_body, encoding="utf-8")
    probe_script.chmod(0o755)
    r_probe = subprocess.run(
        ["bash", str(probe_script)],
        env=_clean_home_env(home),
        capture_output=True, text=True, check=True,
    )
    assert Path(r_probe.stdout.strip()) == from_env


def test_real_prepare_release_artifact_feeds_release_upgrade_activation(tmp_path: Path, monkeypatch):
    """Build two real versioned tarballs, prepare the newer one via real scripts/prepare_release.sh --wheel-dir,
    and feed that EXACT prepared directory into release_upgrade.activate_release (with simulated systemd/proc).
    """
    v_old = "0.2.48"
    v_new = "0.2.49"
    old_archive, old_sums = _build_release_archive(tmp_path, version=v_old)
    new_archive, new_sums = _build_release_archive(tmp_path, version=v_new)

    server, thread, api_url = _start_release_api_server(
        {
            f"v{v_old}": {"tag_name": f"v{v_old}", "files": {old_archive.name: old_archive, "SHA256SUMS": old_sums}},
            f"v{v_new}": {"tag_name": f"v{v_new}", "files": {new_archive.name: new_archive, "SHA256SUMS": new_sums}},
        },
        latest_tag=f"v{v_new}",
    )
    try:
        tools = tmp_path / "tools"
        tools.mkdir()
        pip_log = tmp_path / "pip.log"
        py_shim = _make_fake_python_shim(tools, pip_log=pip_log)
        wheels = tmp_path / "wheels"
        wheels.mkdir()

        releases_root = tmp_path / "opt-mino" / "releases"
        releases_root.mkdir(parents=True)
        prev_dir = releases_root / v_old
        next_dir = releases_root / v_new

        prep_env = _clean_home_env(
            tmp_path / "home",
            {"PATH": f"{tools}:{os.environ['PATH']}", "MINO_RELEASE_API_URL": api_url},
        )
        for ver, target in ((v_old, prev_dir), (v_new, next_dir)):
            r = subprocess.run(
                [
                    "bash", str(ROOT / "scripts/prepare_release.sh"),
                    "--ref", f"v{ver}", "--dir", str(target),
                    "--wheel-dir", str(wheels), "--python", str(py_shim), "--json",
                ],
                cwd=ROOT, env=prep_env, capture_output=True, text=True, check=False,
            )
            assert r.returncode == 0, r.stdout + r.stderr
            assert json.loads(r.stdout)["version"] == ver

        # Feed the REAL prepared directories into release_upgrade.activate_release (simulated Linux systemd/proc)
        current_link = tmp_path / "opt-mino" / "current"
        current_link.symlink_to(prev_dir)
        cfg_dir = tmp_path / "etc-mino"
        cfg_dir.mkdir()
        (cfg_dir / "config.yaml").write_text("storage:\n  backend: sqlite\n", encoding="utf-8")
        runtime_dir = tmp_path / "var-lib-mino"
        (runtime_dir / "data").mkdir(parents=True)
        (runtime_dir / "reports").mkdir(parents=True)
        locks = tmp_path / "locks"
        locks.mkdir()
        lock_paths = tuple(locks / f"{i}.lock" for i in range(3))
        for lp in lock_paths:
            lp.touch()

        proc_root = tmp_path / "proc"
        env_bytes = (
            f"MINO_CONFIG_FILE={cfg_dir / 'config.yaml'}\0"
            f"MINO_DATA_DIR={runtime_dir / 'data'}\0"
            f"MINO_REPORTS_DIR={runtime_dir / 'reports'}\0"
        ).encode()

        def set_proc(pid: str, root_dir: Path, script: str):
            p = proc_root / pid
            p.mkdir(parents=True, exist_ok=True)
            (p / "fd").mkdir(exist_ok=True)
            (p / "maps").write_text("", encoding="utf-8")
            (p / "environ").write_bytes(env_bytes)
            cwd_link = p / "cwd"
            cwd_link.unlink(missing_ok=True)
            cwd_link.symlink_to(root_dir)
            (p / "exe").unlink(missing_ok=True)
            (p / "exe").symlink_to(root_dir / ".venv/bin/python")
            (p / "cmdline").write_bytes(
                f"{current_link / '.venv/bin/python'}\0{current_link / script}\0".encode()
            )

        set_proc("100", prev_dir, "scripts/serve.py")
        set_proc("101", prev_dir, "scripts/mino.py")

        monkeypatch.setattr(release_upgrade.sys, "platform", "linux")
        monkeypatch.setattr(release_upgrade, "_PROC_ROOT", proc_root)
        monkeypatch.setattr(units, "JOB_LOCKS", lock_paths)
        monkeypatch.setattr(units, "OPTIONAL_JOB_LOCKS", ())

        inv_count = [0]

        def fake_run(cmd):
            if cmd[:2] == ["systemctl", "show"]:
                unit = cmd[2]
                if "--property=InvocationID" in cmd:
                    return f"inv-{inv_count[0]}\n"
                if unit in units.LEGACY_ALL_UNITS:
                    return "LoadState=not-found\nActiveState=inactive\n"
                if unit == units.FEISHU_PREFLIGHT_SERVICE_NAME:
                    return (
                        f"LoadState=loaded\nActiveState=inactive\nSubState=dead\nType=oneshot\n"
                        f"UnitFileState=static\nWorkingDirectory={current_link}\n"
                        f"ExecStart={current_link / '.venv/bin/python'} {current_link / 'scripts/mino.py'} admin config doctor --json\n"
                    )
                if unit == units.HOLDINGS_EVENT_SERVICE_NAME:
                    return (
                        f"LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n"
                        f"UnitFileState=disabled\nWorkingDirectory={current_link}\nExecStart=run\n"
                    )
                if unit in (*units.OPTIONAL_TIMERS, *units.OPTIONAL_JOBS, *units.OPTIONAL_SERVICES):
                    return "LoadState=not-found\nActiveState=inactive\nUnitFileState=\n"
                if unit == units.API_SERVICE_NAME:
                    return (
                        f"LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=100\n"
                        f"UnitFileState=enabled\nWorkingDirectory={current_link}\nExecStart=run\n"
                    )
                if unit in units.TIMERS:
                    return "LoadState=loaded\nActiveState=active\nSubState=waiting\nMainPID=0\nUnitFileState=enabled\n"
                return f"LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\nUnitFileState=static\nWorkingDirectory={current_link}\nExecStart=run\n"
            if cmd[:2] == ["systemctl", "start"]:
                if units.FEISHU_PREFLIGHT_SERVICE_NAME in cmd:
                    inv_count[0] += 1
                else:
                    target = current_link.resolve()
                    set_proc("100", target, "scripts/serve.py")
                return ""
            if cmd[:2] == ["journalctl", "-u"]:
                inv = f"inv-{inv_count[0]}"
                return "\n".join([
                    *[
                        json.dumps({"_PID": "201", "_SYSTEMD_INVOCATION_ID": inv, "MESSAGE": line})
                        for line in json.dumps({"version": "1.0", "success": True, "status": "ok"}, indent=2).splitlines()
                    ],
                    json.dumps({"UNIT": units.FEISHU_PREFLIGHT_SERVICE_NAME, "JOB_RESULT": "done", "INVOCATION_ID": inv}),
                ])
            return ""

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n):
                return json.dumps({"success": True, "status": "ok"}).encode()

        monkeypatch.setattr(release_upgrade, "_run", fake_run)
        monkeypatch.setattr(release_upgrade, "urlopen", lambda *a, **k: FakeResp())

        preview = release_upgrade.activate_release(
            current_link=current_link,
            release_dir=next_dir,
            config_dir=cfg_dir,
            runtime_dir=runtime_dir,
        )
        assert preview["success"] is True and preview["status"] == "dry_run"
        applied = release_upgrade.activate_release(
            current_link=current_link,
            release_dir=next_dir,
            config_dir=cfg_dir,
            runtime_dir=runtime_dir,
            apply=True,
            confirm=True,
            expected_plan_sha256=preview["plan_sha256"],
        )
        assert applied["success"] is True and applied["status"] == "upgraded"
        assert current_link.resolve() == next_dir.resolve()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# =====================================================================
# 5. Four-Level CLI --schema Resolution (All 8 Service Actions + Groups)
# =====================================================================


@pytest.mark.parametrize(
    "argv,expected_cmd",
    [
        (["admin", "service", "api", "start", "--schema"], "mino admin service api start"),
        (["admin", "service", "api", "stop", "--schema"], "mino admin service api stop"),
        (["admin", "service", "api", "restart", "--schema"], "mino admin service api restart"),
        (["admin", "service", "api", "status", "--schema"], "mino admin service api status"),
        (["admin", "service", "web", "start", "--schema"], "mino admin service web start"),
        (["admin", "service", "web", "stop", "--schema"], "mino admin service web stop"),
        (["admin", "service", "web", "restart", "--schema"], "mino admin service web restart"),
        (["admin", "service", "web", "status", "--schema"], "mino admin service web status"),
        (["admin", "service", "api", "--schema"], "mino admin service api"),
        (["admin", "service", "web", "--schema"], "mino admin service web"),
        (["admin", "service", "--schema"], "mino admin service"),
        (["admin", "service", "upgrade", "--schema"], "mino admin service upgrade"),
        (["admin", "auth", "status", "--schema"], "mino admin auth status"),
        (["admin", "auth", "init", "--schema"], "mino admin auth init"),
    ],
)
def test_four_level_and_group_cli_schemas_resolve_without_side_effects(argv: list[str], expected_cmd: str):
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), *argv],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["command"] == expected_cmd


# =====================================================================
# 6. Hardening Regressions (Relative Config, PID Identity, Endpoint
#    Conflict, Uninitialized SQLite Guard, Auth Schema/Perms, Config Init
#    Quoting/Beijing Date, IPv6 Loopback, Legacy PID Handover)
# =====================================================================


def test_relative_config_anchored_before_spawn_and_personal_allow_remote_rejected(tmp_path: Path):
    """Relative --config / MINO_CONFIG_FILE is anchored against caller CWD before child runs in REPO_ROOT,
    and personal wrappers reject --allow-remote unconditionally.
    """
    work_cwd = tmp_path / "caller-cwd"
    work_cwd.mkdir()
    api_port = _free_port()
    inst = _init_isolated_instance(work_cwd / "rel-inst", api_port=api_port, web_port=_free_port())
    rel_cfg = os.path.relpath(inst["config"], work_cwd)

    # Personal scripts/service.py MUST reject --allow-remote on both start and restart
    for subcmd in ("start", "restart"):
        r_rem = subprocess.run(
            [sys.executable, str(ROOT / "scripts/service.py"), "--host", "0.0.0.0", subcmd, "--allow-remote"],
            cwd=work_cwd,
            env=inst["env"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_rem.returncode != 0

    with pytest.raises(local_services.LocalServiceError) as exc_info:
        local_services.api_start(host="0.0.0.0", port=api_port, allow_remote=True)
    assert exc_info.value.code == "REMOTE_BIND_FORBIDDEN_IN_PERSONAL_MODE"

    # Relative MINO_CONFIG_FILE from work_cwd starts cleanly even though child cwd is REPO_ROOT
    rel_env = _clean_home_env(
        work_cwd / "home",
        {
            "MINO_CONFIG_FILE": rel_cfg,
            "MINO_LOGS_DIR": str(inst["logs_dir"]),
        },
    )
    try:
        r_start = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
            cwd=work_cwd,
            env=rel_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_start.returncode == 0, r_start.stdout + r_start.stderr
        data = json.loads(r_start.stdout)["data"]
        assert Path(data["config_file"]).is_absolute()
        assert Path(data["config_file"]).resolve() == Path(inst["config"]).resolve()
        assert data["ledger_identity"]["database_id"]
    finally:
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "stop", "--json"],
            cwd=work_cwd,
            env=rel_env,
            capture_output=True,
            text=True,
            check=False,
        )


def test_strict_pid_metadata_validation_and_legacy_pid_handover(tmp_path: Path, monkeypatch):
    """Verify strict PID identity checking (no missing fields, no substring port match, no bare PID kill)
    and real legacy <data_dir>/mino-service.pid handover via scripts/service.py stop.
    """
    serve_script = ROOT / "scripts" / "serve.py"
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")

    monkeypatch.setattr(local_services, "_pid_running", lambda pid: pid == 4242)
    monkeypatch.setattr(local_services, "_process_lstart", lambda pid: "Mon Dec 27 10:00:00 2026")
    monkeypatch.setattr(
        local_services,
        "_process_command",
        lambda pid: f"{sys.executable} {serve_script} --host 127.0.0.1 --port 8765",
    )

    # 1. Incomplete metadata {pid: 4242} MUST return False (never SIGTERM arbitrary instance)
    assert local_services.metadata_matches_process(
        {"pid": 4242},
        expected_script=serve_script,
        expected_service="api",
        expected_instance_id="inst-a",
        expected_config_file=cfg_path,
    ) is False

    # 2. Substring port prefix (--port 876 vs running --port 8765) MUST return False
    full_meta = {
        "pid": 4242,
        "service": "api",
        "instance_id": "inst-a",
        "process_lstart": "Mon Dec 27 10:00:00 2026",
        "host": "127.0.0.1",
        "port": 876,
        "config_file": str(cfg_path.resolve()),
    }
    assert local_services.metadata_matches_process(
        full_meta,
        expected_script=serve_script,
        expected_service="api",
        expected_instance_id="inst-a",
        expected_config_file=cfg_path,
    ) is False

    # 3. Exact complete metadata passes; wrong instance_id or wrong lstart fails
    full_meta["port"] = 8765
    assert local_services.metadata_matches_process(
        full_meta,
        expected_script=serve_script,
        expected_service="api",
        expected_instance_id="inst-a",
        expected_config_file=cfg_path,
    ) is True
    assert local_services.metadata_matches_process(
        full_meta,
        expected_script=serve_script,
        expected_service="api",
        expected_instance_id="inst-other",
        expected_config_file=cfg_path,
    ) is False

    # 4. Bare PID in legacy_handover mode cannot prove ownership -> False
    assert local_services.metadata_matches_process(
        {"pid": 4242},
        expected_script=serve_script,
        expected_service="api",
        legacy_handover=True,
    ) is False

    # 5. Real legacy <data_dir>/mino-service.pid handover end-to-end
    monkeypatch.undo()
    api_port = _free_port()
    inst = _init_isolated_instance(tmp_path / "legacy-handover", api_port=api_port, web_port=_free_port())
    legacy_proc = subprocess.Popen(
        [sys.executable, str(serve_script), "--host", "127.0.0.1", "--port", str(api_port)],
        cwd=ROOT,
        env=inst["env"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 10
        while time.time() < deadline and not local_services._api_health_ok("127.0.0.1", api_port):
            time.sleep(0.1)
        assert local_services._api_health_ok("127.0.0.1", api_port)

        legacy_pid_file = Path(inst["data_dir"]) / "mino-service.pid"
        legacy_pid_file.write_text(
            json.dumps({
                "pid": legacy_proc.pid,
                "host": "127.0.0.1",
                "port": api_port,
                "url": f"http://127.0.0.1:{api_port}",
                "cwd": str(ROOT),
                "command": [sys.executable, str(serve_script), "--host", "127.0.0.1", "--port", str(api_port)],
            }),
            encoding="utf-8",
        )

        # api start blocks with LEGACY_SERVICE_RUNNING
        r_blocked = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        assert r_blocked.returncode == 1
        assert json.loads(r_blocked.stdout)["error"]["code"] == "LEGACY_SERVICE_RUNNING"

        # scripts/service.py stop completes handover cleanly
        r_handover = subprocess.run(
            [sys.executable, str(ROOT / "scripts/service.py"), "stop"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        assert r_handover.returncode == 0, r_handover.stdout + r_handover.stderr
        assert not legacy_pid_file.exists()
        assert legacy_proc.wait(timeout=5) is not None

        # Now mino admin service api start succeeds cleanly
        r_new = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        assert r_new.returncode == 0, r_new.stdout + r_new.stderr
    finally:
        if legacy_proc.poll() is None:
            legacy_proc.terminate()
            legacy_proc.wait(timeout=5)
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "stop", "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )


def test_endpoint_conflict_refuses_wrong_port_reuse_and_checks_all_endpoints(tmp_path: Path):
    """When instance A runs on port P and service B runs on port Q, calling start/status --port Q
    refuses to attribute Q to A; also verifies pre-check covers additional loopback Lynx ports.
    """
    port_p, port_q = _free_port(), _free_port()
    web_p, web_q = _free_port(), _free_port()
    inst = _init_isolated_instance(tmp_path / "ep-conflict", api_port=port_p, web_port=web_p)

    # Start a separate HTTP server on port_q (/health -> ok) and web_q (/login -> 200)
    class DecoyHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"success": True, "status": "ok"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    decoy_api = HTTPServer(("127.0.0.1", port_q), DecoyHandler)
    decoy_web = HTTPServer(("127.0.0.1", web_q), DecoyHandler)
    t1 = threading.Thread(target=decoy_api.serve_forever, daemon=True)
    t2 = threading.Thread(target=decoy_web.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        # Start real instance on P / web_p
        r_api = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        assert r_api.returncode == 0, r_api.stdout + r_api.stderr
        r_web = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "start", "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        assert r_web.returncode == 0, r_web.stdout + r_web.stderr

        # Start on Q MUST raise INSTANCE_ENDPOINT_CONFLICT (not reuse Q!)
        r_api_q = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--port", str(port_q), "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        assert r_api_q.returncode == 1
        assert json.loads(r_api_q.stdout)["error"]["code"] == "INSTANCE_ENDPOINT_CONFLICT"

        r_web_q = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "start", "--port", str(web_q), "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        assert r_web_q.returncode == 1
        assert json.loads(r_web_q.stdout)["error"]["code"] == "INSTANCE_ENDPOINT_CONFLICT"

        # Status on Q MUST report running_on_different_endpoint (running=False)
        r_api_st = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "status", "--port", str(port_q), "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        api_st = json.loads(r_api_st.stdout)["data"]
        assert api_st["status"] == "running_on_different_endpoint" and api_st["running"] is False

        r_web_st = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "status", "--port", str(web_q), "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        web_st = json.loads(r_web_st.stdout)["data"]
        assert web_st["status"] == "running_on_different_endpoint" and web_st["running"] is False

        # Stop instance, then test multi-endpoint Lynx loopback port pre-check against occupied port_q
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "stop", "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=True,
        )
        lynx_loopback_env = {
            **inst["env"],
            "MINO_LYNX_API_ENABLED": "true",
            "MINO_LYNX_API_BIND_HOST": "127.0.0.1",
            "MINO_LYNX_API_BIND_PORT": str(port_q),
        }
        r_multi = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
            cwd=ROOT, env=lynx_loopback_env, capture_output=True, text=True, check=False,
        )
        assert r_multi.returncode == 1
        assert json.loads(r_multi.stdout)["error"]["code"] == "PORT_IN_USE"
    finally:
        decoy_api.shutdown()
        decoy_api.server_close()
        decoy_web.shutdown()
        decoy_web.server_close()
        t1.join()
        t2.join()
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "stop", "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "stop", "--json"],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )


def test_personal_sqlite_api_and_web_refuse_uninitialized_or_partial_three_dbs(tmp_path: Path):
    """Personal SQLite api start before storage init MUST fail closed without creating
    mino_operation_state.sqlite3, so subsequent storage init --confirm succeeds cleanly.
    Web also refuses write_capable=True / web start when any sub-DB is missing.
    """
    home = tmp_path / "fresh-home"
    home.mkdir()
    env = _clean_home_env(home)

    # 1. Create personal config ONLY (no storage init yet)
    r_cfg = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "admin", "config", "init", "--account", "main", "--cutover-date", "2026-12-27",
            "--manual-only", "--apply", "--confirm", "--json",
        ],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert r_cfg.returncode == 0, r_cfg.stdout + r_cfg.stderr

    # 2. Attempting personal API start BEFORE storage init MUST fail with LEDGER_NOT_INITIALIZED
    #    and leave ~/.mino/data completely clean (zero stray mino_operation_state.sqlite3)!
    r_api = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--port", str(_free_port()), "--json"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert r_api.returncode == 1
    assert json.loads(r_api.stdout)["error"]["code"] == "LEDGER_NOT_INITIALIZED"
    assert not (home / ".mino" / "data" / "mino_operation_state.sqlite3").exists()

    # 3. Real storage init --confirm now succeeds cleanly without MIXED_STORAGE_STATE!
    r_init = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "admin", "storage", "init", "--backend", "sqlite", "--cutover-date", "2026-12-27",
            "--confirm", "--json",
        ],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert r_init.returncode == 0, r_init.stdout + r_init.stderr

    # 4. Removing effects DB makes Web refuse to start & report write_capable=False
    AuthStore.initialize(home / ".mino" / "web" / "auth" / "auth.sqlite3", "pw-12345")
    (home / ".mino" / "data" / "cash_flow_effects.sqlite3").unlink()
    r_web = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "start", "--port", str(_free_port()), "--json"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert r_web.returncode == 1
    assert json.loads(r_web.stdout)["error"]["code"] == "LEDGER_UNAVAILABLE"


def test_auth_inspect_blocks_missing_sessions_table_and_unsafe_permissions(tmp_path: Path):
    """inspect_auth_store detects dropped sessions table and unsafe 0644 permissions without mutating DB."""
    # 1. Dropped sessions table -> corrupted
    state_a = tmp_path / "auth-missing-sessions"
    db_a = state_a / "auth" / "auth.sqlite3"
    AuthStore.initialize(db_a, "pw-secret-1")
    with sqlite3.connect(db_a) as conn:
        conn.execute("DROP TABLE sessions")
    info_a = inspect_auth_store(db_a)
    assert info_a["status"] == "corrupted" and info_a["initialized"] is False

    # 2. Unsafe 0644 permission -> unsafe_permissions & web_start + auth status + auth init ALL refuse without modifying permissions
    inst = _init_isolated_instance(tmp_path / "auth-bad-perm", api_port=_free_port(), web_port=_free_port())
    db_b = Path(inst["web_dir"]) / "auth" / "auth.sqlite3"
    db_b.chmod(0o644)
    info_b = inspect_auth_store(db_b)
    assert info_b["status"] == "unsafe_permissions" and info_b["permissions_ok"] is False

    r_web = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "start", "--json"],
        cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
    )
    assert r_web.returncode == 1
    assert json.loads(r_web.stdout)["error"]["code"] == "AUTH_PERMISSIONS_UNSAFE"

    # scripts/mino.py lightweight auth status & auth init MUST fail closed with AUTH_PERMISSIONS_UNSAFE before prompting
    r_auth_st = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "auth", "status", "--state-dir", str(inst["web_dir"]), "--json"],
        cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
    )
    assert r_auth_st.returncode == 1
    assert json.loads(r_auth_st.stdout)["error"]["code"] == "AUTH_PERMISSIONS_UNSAFE"

    r_auth_init = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "auth", "init", "--state-dir", str(inst["web_dir"]), "--json"],
        input="", cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
    )
    assert r_auth_init.returncode == 1
    assert json.loads(r_auth_init.stdout)["error"]["code"] == "AUTH_PERMISSIONS_UNSAFE"

    # src/cli/commands/admin.py handlers MUST also raise AUTH_PERMISSIONS_UNSAFE
    import argparse
    from src.cli.commands import admin as admin_cmd
    from src.cli.runtime import CliError
    ns = argparse.Namespace(state_dir=str(inst["web_dir"]), config=str(inst["config"]), data_dir=None, db_path=None, username="user")
    with pytest.raises(CliError) as e_st:
        admin_cmd._cmd_admin_auth_status(ns, None)
    assert e_st.value.code == "AUTH_PERMISSIONS_UNSAFE"
    with pytest.raises(CliError) as e_init:
        admin_cmd._cmd_admin_auth_init(ns, None)
    assert e_init.value.code == "AUTH_PERMISSIONS_UNSAFE"

    assert stat.S_IMODE(db_b.stat().st_mode) == 0o644  # Untouched!


def test_config_init_freezes_beijing_date_quotes_custom_paths_and_replays_from_other_cwd(tmp_path: Path):
    """Verify --config alt.yml --data-dir '<path with spaces>' admin config init --account main:
    - Freezes a non-null Beijing ISO date in preview
    - Quotes custom config & data-dir paths in next_step
    - Replaying next_step in a completely different CWD binds the exact same paths
    - Detects external MINO_SQLITE_DB_PATH / MINO_OPERATION_STATE_DB_PATH overrides instead of reporting empty
    - reboot_start_command preserves custom data_dir and sub-DB env overrides.
    """
    cwd1 = tmp_path / "dir one"
    cwd2 = tmp_path / "dir two"
    cwd1.mkdir()
    cwd2.mkdir()
    env = _clean_home_env(tmp_path / "home")
    expected_cfg = cwd1 / "alt.yml"
    expected_data = cwd1 / "data custom"

    r_prev = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "--config", "alt.yml",
            "--data-dir", str(expected_data),
            "admin", "config", "init", "--account", "main", "--json",
        ],
        cwd=cwd1, env=env, capture_output=True, text=True, check=False,
    )
    assert r_prev.returncode == 0, r_prev.stdout + r_prev.stderr
    prev = json.loads(r_prev.stdout)["data"]
    assert prev["status"] == "preview"
    frozen = prev["planned"]["cutover_date"]
    assert isinstance(frozen, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", frozen)
    assert prev["config_file"] == str(expected_cfg)
    assert prev["planned"]["data_dir"] == str(expected_data)

    # External existing DB via MINO_SQLITE_DB_PATH MUST be detected (never reported as existing_dbs=[])
    ext_db = tmp_path / "external_existing.sqlite3"
    ext_db.write_bytes(b"existing-ledger-bytes")
    ext_env = {**env, "MINO_SQLITE_DB_PATH": str(ext_db)}
    r_ext_prev = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "--config", "ext.yml",
            "admin", "config", "init", "--account", "main", "--json",
        ],
        cwd=cwd1, env=ext_env, capture_output=True, text=True, check=False,
    )
    ext_payload = json.loads(r_ext_prev.stdout)
    assert r_ext_prev.returncode != 0
    assert ext_payload["error"]["code"] == "DB_OVERRIDE_CONFLICT"
    r_ext_apply = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "--config", "ext.yml",
            "admin", "config", "init", "--account", "main", "--apply", "--confirm", "--json",
        ],
        cwd=cwd1, env=ext_env, capture_output=True, text=True, check=False,
    )
    assert r_ext_apply.returncode != 0
    assert not (cwd1 / "ext.yml").exists()

    # Also inspect cmd_config_init directly to verify planned/existing_dbs reflects external DB accurately
    from src.cli import admin_ops
    import argparse
    old_sqlite_env = os.environ.get("MINO_SQLITE_DB_PATH")
    old_cfg_env = os.environ.get("MINO_CONFIG_FILE")
    os.environ["MINO_SQLITE_DB_PATH"] = str(ext_db)
    os.environ["MINO_CONFIG_FILE"] = str(cwd1 / "ext2.yml")
    try:
        direct_prev = admin_ops.cmd_config_init(
            argparse.Namespace(
                apply=False, confirm=False, json=True,
                account="main", cutover_date="2026-12-27", manual_only=True,
                init_data_dir=None, data_dir=None, web_state_dir=None, web_port=None,
                config=str(cwd1 / "ext2.yml"),
            )
        )
        assert direct_prev["planned"]["sqlite_db_path"] == str(ext_db)
        assert str(ext_db) in direct_prev["existing_state"]["existing_dbs"]
        assert direct_prev["existing_state"]["existing_ledger_detected"] is True
        assert direct_prev["existing_state"]["override_conflict"] is True
    finally:
        if old_sqlite_env is None:
            os.environ.pop("MINO_SQLITE_DB_PATH", None)
        else:
            os.environ["MINO_SQLITE_DB_PATH"] = old_sqlite_env
        if old_cfg_env is None:
            os.environ.pop("MINO_CONFIG_FILE", None)
        else:
            os.environ["MINO_CONFIG_FILE"] = old_cfg_env

    # Replay next_step from cwd2 (different working directory!)
    replay_tokens = shlex.split(prev["next_step"])
    assert replay_tokens[0] == "mino"
    r_replay = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), *replay_tokens[1:], "--json"],
        cwd=cwd2, env=env, capture_output=True, text=True, check=False,
    )
    assert r_replay.returncode == 0, r_replay.stdout + r_replay.stderr
    assert expected_cfg.is_file()
    parsed = yaml.safe_load(expected_cfg.read_text(encoding="utf-8"))
    assert parsed["data"]["dir"] == str(expected_data)
    assert parsed["cash_flow"]["effects"]["cutover_date"] == frozen

    # Verify reboot_start_command preserves custom data_dir + sub-DB env overrides
    custom_eff = tmp_path / "custom effects.sqlite3"
    custom_op = tmp_path / "custom op.sqlite3"
    st_env = {
        **env,
        "MINO_CONFIG_FILE": str(expected_cfg),
        "MINO_CASH_FLOW_EFFECTS_DB_PATH": str(custom_eff),
        "MINO_OPERATION_STATE_DB_PATH": str(custom_op),
    }
    r_st = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "admin", "service", "api", "status",
            "--port", str(_free_port()),
            "--json",
        ],
        cwd=cwd2, env=st_env, capture_output=True, text=True, check=False,
    )
    reboot_cmd = json.loads(r_st.stdout)["data"]["reboot_start_command"]
    assert str(expected_cfg) in reboot_cmd
    assert str(expected_data) in reboot_cmd
    assert "MINO_CASH_FLOW_EFFECTS_DB_PATH=" in reboot_cmd
    assert "MINO_OPERATION_STATE_DB_PATH=" in reboot_cmd


def test_ipv6_loopback_authority_formatting_and_web_startup(tmp_path: Path):
    """Verify IPv6 authority brackets ([::1]:port) in local_services and real ::1 Web startup."""
    assert local_services.format_authority("::1", 8767) == "[::1]:8767"
    assert local_services.format_authority("[::1]", 8767) == "[::1]:8767"
    assert local_services.format_authority("127.0.0.1", 8767) == "127.0.0.1:8767"

    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s6:
            s6.bind(("::1", 0))
            ipv6_port = int(s6.getsockname()[1])
    except OSError:
        pytest.skip("IPv6 loopback ::1 unavailable on host")

    inst = _init_isolated_instance(tmp_path / "ipv6-web", api_port=_free_port(), web_port=ipv6_port)
    try:
        r_start = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts/mino.py"),
                "admin", "service", "web", "start",
                "--host", "::1", "--port", str(ipv6_port), "--json",
            ],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )
        assert r_start.returncode == 0, r_start.stdout + r_start.stderr
        data = json.loads(r_start.stdout)["data"]
        assert data["login_url"] == f"http://[::1]:{ipv6_port}/login"
        assert data["healthy"] is True and data["running"] is True
    finally:
        subprocess.run(
            [
                sys.executable, str(ROOT / "scripts/mino.py"),
                "admin", "service", "web", "stop",
                "--host", "::1", "--port", str(ipv6_port), "--json",
            ],
            cwd=ROOT, env=inst["env"], capture_output=True, text=True, check=False,
        )


def test_three_db_same_path_swapped_role_and_empty_file_rejected_without_writes(tmp_path: Path):
    """Finding 1: pointing MINO_OPERATION_STATE_DB_PATH to portfolio.sqlite3, swapping effects/operation DBs,
    or providing a 0-byte sub-DB MUST fail closed before serve.py / serve_web.py starts, with ZERO writes
    to portfolio.sqlite3 (table count unchanged).
    """
    inst = _init_isolated_instance(tmp_path / "tri-role", api_port=_free_port(), web_port=_free_port())
    p_db = Path(inst["data_dir"]) / "portfolio.sqlite3"
    e_db = Path(inst["data_dir"]) / "cash_flow_effects.sqlite3"
    o_db = Path(inst["data_dir"]) / "mino_operation_state.sqlite3"

    def _table_count(path: Path) -> int:
        with sqlite3.connect(path) as c:
            return int(c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0])

    orig_tables = _table_count(p_db)
    orig_bytes = p_db.read_bytes()

    # 1. MINO_OPERATION_STATE_DB_PATH == portfolio.sqlite3 -> rejected for BOTH api and web, 0 tables added!
    same_env = {**inst["env"], "MINO_OPERATION_STATE_DB_PATH": str(p_db)}
    r_api_same = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
        cwd=ROOT, env=same_env, capture_output=True, text=True, check=False,
    )
    assert r_api_same.returncode == 1
    assert json.loads(r_api_same.stdout)["error"]["code"] == "LEDGER_NOT_INITIALIZED"
    r_web_same = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "start", "--json"],
        cwd=ROOT, env=same_env, capture_output=True, text=True, check=False,
    )
    assert r_web_same.returncode == 1
    assert json.loads(r_web_same.stdout)["error"]["code"] == "LEDGER_UNAVAILABLE"
    assert _table_count(p_db) == orig_tables
    assert p_db.read_bytes() == orig_bytes

    # 2. Swapped roles (effects_db <- operation_db, operation_db <- effects_db) -> rejected!
    swapped_env = {
        **inst["env"],
        "MINO_CASH_FLOW_EFFECTS_DB_PATH": str(o_db),
        "MINO_OPERATION_STATE_DB_PATH": str(e_db),
    }
    r_swap = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
        cwd=ROOT, env=swapped_env, capture_output=True, text=True, check=False,
    )
    assert r_swap.returncode == 1
    assert json.loads(r_swap.stdout)["error"]["code"] == "LEDGER_NOT_INITIALIZED"

    # 3. 0-byte empty effects DB -> rejected!
    empty_file = tmp_path / "empty_effects.sqlite3"
    empty_file.write_bytes(b"")
    empty_env = {**inst["env"], "MINO_CASH_FLOW_EFFECTS_DB_PATH": str(empty_file)}
    r_empty = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
        cwd=ROOT, env=empty_env, capture_output=True, text=True, check=False,
    )
    assert r_empty.returncode == 1
    assert json.loads(r_empty.stdout)["error"]["code"] == "LEDGER_NOT_INITIALIZED"
    assert empty_file.stat().st_size == 0


def test_spaces_in_config_and_app_paths_preserve_pid_lifecycle(tmp_path: Path, monkeypatch):
    """Finding 2: Spaces in --config path and install directory preserve exact PID match for start/status/stop."""
    spaced_base = tmp_path / "my dir with spaces"
    api_port, web_port = _free_port(), _free_port()
    inst = _init_isolated_instance(spaced_base, api_port=api_port, web_port=web_port)
    # Rename config.yaml to "my config.yaml" (space in filename too!)
    spaced_cfg = spaced_base / "my config.yaml"
    Path(inst["config"]).rename(spaced_cfg)
    env = {**inst["env"], "MINO_CONFIG_FILE": str(spaced_cfg)}

    try:
        for svc in ("api", "web"):
            r_start = subprocess.run(
                [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", svc, "start", "--json"],
                cwd=ROOT, env=env, capture_output=True, text=True, check=False,
            )
            assert r_start.returncode == 0, r_start.stdout + r_start.stderr
            assert json.loads(r_start.stdout)["data"]["running"] is True

            r_st = subprocess.run(
                [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", svc, "status", "--json"],
                cwd=ROOT, env=env, capture_output=True, text=True, check=False,
            )
            assert r_st.returncode == 0 and json.loads(r_st.stdout)["data"]["running"] is True

        for svc in ("web", "api"):
            r_stop = subprocess.run(
                [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", svc, "stop", "--json"],
                cwd=ROOT, env=env, capture_output=True, text=True, check=False,
            )
            assert r_stop.returncode == 0, r_stop.stdout + r_stop.stderr
            assert json.loads(r_stop.stdout)["data"]["stopped"] is True
    finally:
        for svc in ("web", "api"):
            subprocess.run(
                [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", svc, "stop", "--json"],
                cwd=ROOT, env=env, capture_output=True, text=True, check=False,
            )

    # Also verify metadata_matches_process when BOTH app script dir and --config path contain spaces
    spaced_script = tmp_path / "my app dir" / "scripts" / "serve_web.py"
    spaced_script.parent.mkdir(parents=True)
    spaced_script.write_text("# stub\n", encoding="utf-8")
    cmd_list = [sys.executable, str(spaced_script), "--config", str(spaced_cfg), "--host", "127.0.0.1", "--port", "8767"]
    monkeypatch.setattr(local_services, "_pid_running", lambda pid: pid == 7777)
    monkeypatch.setattr(local_services, "_process_lstart", lambda pid: "Mon Dec 27 12:00:00 2026")
    monkeypatch.setattr(local_services, "_process_command", lambda pid: " ".join(cmd_list))
    assert local_services.metadata_matches_process(
        {
            "pid": 7777,
            "service": "web",
            "instance_id": "inst-space",
            "process_lstart": "Mon Dec 27 12:00:00 2026",
            "host": "127.0.0.1",
            "port": 8767,
            "config_file": str(spaced_cfg.resolve()),
            "command": cmd_list,
        },
        expected_script=spaced_script,
        expected_service="web",
        expected_instance_id="inst-space",
        expected_config_file=spaced_cfg,
    ) is True


def test_relative_non_config_env_vars_resolve_consistently_across_cwds(tmp_path: Path, monkeypatch):
    """Finding 4: Relative non-config env vars (MINO_OPERATION_STATE_DB_PATH, MINO_WEB_STATE_DIR, --state-dir)
    resolve against REPO_ROOT consistently across OperationStateStore, load_web_settings, api, and web even
    when invoked from a completely different CWD.
    """
    from src.app.operation_state import OperationStateStore

    other_cwd = tmp_path / "some-other-cwd"
    other_cwd.mkdir()
    cfg = tmp_path / "c.yaml"
    cfg.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")

    monkeypatch.chdir(other_cwd)
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg))
    monkeypatch.setenv("MINO_OPERATION_STATE_DB_PATH", "rel_side_op.sqlite3")
    monkeypatch.setenv("MINO_WEB_STATE_DIR", "rel_side_web")
    monkeypatch.delenv("PM_OPERATION_STATE_DB_PATH", raising=False)
    monkeypatch.delenv("PM_WEB_STATE_DIR", raising=False)

    op_canonical = OperationStateStore.resolve_db_path_read_only()
    api_ctx = local_services._resolve_api_context()
    web_ctx = local_services._resolve_web_context()
    web_ctx_flag = local_services._resolve_web_context(state_dir="rel_side_web")
    web_settings = load_web_settings(cfg, environ=os.environ, repo_root=ROOT)

    assert op_canonical == ROOT / "rel_side_op.sqlite3"
    assert api_ctx["operation_state_db_path"] == op_canonical
    assert web_ctx["operation_state_db_path"] == op_canonical
    assert web_settings.state_dir == ROOT / "rel_side_web"
    assert web_ctx["state_dir"] == web_settings.state_dir
    assert web_ctx_flag["state_dir"] == web_settings.state_dir


def test_reboot_start_command_replay_in_clean_env_binds_env_overridden_ledger_not_yaml(tmp_path: Path):
    """Finding 5: When YAML points to B.sqlite3 / B-effects.sqlite3 / port 9991, and env overrides
    point to convention names A (portfolio.sqlite3 / cash_flow_effects.sqlite3) + custom ports,
    actually replaying reboot_start_command in a clean environment (zero MINO_* vars) binds A, not B!
    """
    api_port_a, web_port_a = _free_port(), _free_port()
    inst = _init_isolated_instance(tmp_path / "reboot-replay", api_port=api_port_a, web_port=web_port_a)
    data_dir = Path(inst["data_dir"])
    cfg_path = Path(inst["config"])

    # Rewrite YAML to point to non-existent B paths & different ports 9991 / 9992!
    yaml_obj = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    yaml_obj["storage"]["sqlite"]["path"] = str(data_dir / "B.sqlite3")
    yaml_obj["cash_flow"]["effects"]["db_path"] = str(data_dir / "B-effects.sqlite3")
    yaml_obj["service"]["port"] = 9991
    yaml_obj["web"]["port"] = 9992
    yaml_obj["web"]["api_base_url"] = "http://127.0.0.1:9991"
    cfg_path.write_text(yaml.safe_dump(yaml_obj, sort_keys=False), encoding="utf-8")

    # Env overrides point back to convention filenames A + api_port_a / web_port_a
    override_env = {
        **inst["env"],
        "MINO_SQLITE_DB_PATH": str(data_dir / "portfolio.sqlite3"),
        "MINO_CASH_FLOW_EFFECTS_DB_PATH": str(data_dir / "cash_flow_effects.sqlite3"),
        "MINO_OPERATION_STATE_DB_PATH": str(data_dir / "mino_operation_state.sqlite3"),
        "MINO_WEB_API_BASE_URL": f"http://127.0.0.1:{api_port_a}",
    }

    r_api_st = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "status", "--port", str(api_port_a), "--json"],
        cwd=ROOT, env=override_env, capture_output=True, text=True, check=False,
    )
    api_reboot = json.loads(r_api_st.stdout)["data"]["reboot_start_command"]

    r_web_st = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "status", "--port", str(web_port_a), "--json"],
        cwd=ROOT, env=override_env, capture_output=True, text=True, check=False,
    )
    web_reboot = json.loads(r_web_st.stdout)["data"]["reboot_start_command"]

    # Replay BOTH reboot commands inside a CLEAN environment (zero MINO_* vars!)
    clean_env = _clean_home_env(tmp_path / "fresh-terminal-home")
    # Ensure `mino` invokes sys.executable by adding its bin dir to PATH and setting PYTHON
    clean_env["PATH"] = f"{Path(sys.executable).parent}:{clean_env.get('PATH', '')}"
    clean_env["MINO_PYTHON"] = sys.executable

    def _run_reboot_cmd(cmd_str: str) -> subprocess.CompletedProcess:
        # Substitute leading `.../mino` with `sys.executable .../scripts/mino.py` so pyenv Python is used cleanly
        adapted = cmd_str.replace(
            shlex.quote(str(ROOT / "mino")),
            f"{shlex.quote(sys.executable)} {shlex.quote(str(ROOT / 'scripts/mino.py'))}",
            1,
        )
        return subprocess.run(
            ["bash", "-c", adapted + " --json"],
            cwd=tmp_path,
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    try:
        r_replayed_api = _run_reboot_cmd(api_reboot)
        assert r_replayed_api.returncode == 0, r_replayed_api.stdout + r_replayed_api.stderr
        api_res = json.loads(r_replayed_api.stdout)["data"]
        assert api_res["port"] == api_port_a
        assert Path(api_res["sqlite_db_path"]).resolve() == (data_dir / "portfolio.sqlite3").resolve()
        assert Path(api_res["effects_db_path"]).resolve() == (data_dir / "cash_flow_effects.sqlite3").resolve()
        assert api_res["healthy"] is True

        r_replayed_web = _run_reboot_cmd(web_reboot)
        assert r_replayed_web.returncode == 0, r_replayed_web.stdout + r_replayed_web.stderr
        web_res = json.loads(r_replayed_web.stdout)["data"]
        assert web_res["port"] == web_port_a
        assert web_res["api_base_url"] == f"http://127.0.0.1:{api_port_a}"
        assert web_res["write_capable"] is True
        assert web_res["healthy"] is True
    finally:
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "stop", "--port", str(web_port_a), "--json"],
            cwd=ROOT, env=override_env, capture_output=True, text=True, check=False,
        )
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "stop", "--port", str(api_port_a), "--json"],
            cwd=ROOT, env=override_env, capture_output=True, text=True, check=False,
        )


def test_feishu_mode_operation_db_guard_and_reboot_command_preserves_feishu_backend(tmp_path: Path, monkeypatch):
    """Round-3 Fixes 1 & 2:
    - In feishu mode, api_start rejects MINO_OPERATION_STATE_DB_PATH aliasing existing portfolio.sqlite3,
      effects_db, or an empty file, with ZERO writes to portfolio.sqlite3 (table count unchanged).
    - Feishu mode without local 3 DBs passes the operation_db guard when operation_db does not exist yet.
    - Feishu reboot_start_command preserves storage_backend='feishu' (does NOT pass --db-path or flip to sqlite)
      when replayed through real CLI parser + apply_runtime_env_overrides in a clean env.
    """
    from src.cli.main import build_parser_and_registry
    from src.cli.runtime import apply_runtime_env_overrides, restore_runtime_env_overrides

    inst = _init_isolated_instance(tmp_path / "feishu-guard", api_port=_free_port(), web_port=_free_port())
    p_db = Path(inst["data_dir"]) / "portfolio.sqlite3"
    e_db = Path(inst["data_dir"]) / "cash_flow_effects.sqlite3"

    def _table_count(path: Path) -> int:
        with sqlite3.connect(path) as c:
            return int(c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0])

    orig_tables = _table_count(p_db)
    orig_bytes = p_db.read_bytes()

    # 1. Feishu mode with MINO_OPERATION_STATE_DB_PATH=portfolio.sqlite3 -> rejected, 0 tables added!
    feishu_alias_env = {
        **inst["env"],
        "MINO_STORAGE_BACKEND": "feishu",
        "MINO_OPERATION_STATE_DB_PATH": str(p_db),
    }
    r_alias = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
        cwd=ROOT, env=feishu_alias_env, capture_output=True, text=True, check=False,
    )
    assert r_alias.returncode == 1
    assert json.loads(r_alias.stdout)["error"]["code"] == "OPERATION_DB_ROLE_CONFLICT"
    assert _table_count(p_db) == orig_tables
    assert p_db.read_bytes() == orig_bytes

    # Also reject aliasing effects_db or a 0-byte empty file in feishu mode
    for bad_target in (e_db, tmp_path / "empty_op.sqlite3"):
        if not bad_target.exists():
            bad_target.write_bytes(b"")
        r_bad = subprocess.run(
            [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "start", "--json"],
            cwd=ROOT,
            env={**inst["env"], "MINO_STORAGE_BACKEND": "feishu", "MINO_OPERATION_STATE_DB_PATH": str(bad_target)},
            capture_output=True, text=True, check=False,
        )
        assert r_bad.returncode == 1
        assert json.loads(r_bad.stdout)["error"]["code"] == "OPERATION_DB_ROLE_CONFLICT"

    # Fresh non-aliasing operation_db path in feishu mode passes guard without requiring local 3 DBs
    fresh_guard = local_services._inspect_feishu_operation_db_readonly(
        operation_state_db_path=tmp_path / "fresh-feishu-data" / "mino_operation_state.sqlite3",
        sqlite_db_path=tmp_path / "fresh-feishu-data" / "portfolio.sqlite3",
        effects_db_path=tmp_path / "fresh-feishu-data" / "cash_flow_effects.sqlite3",
        data_dir=tmp_path / "fresh-feishu-data",
    )
    assert fresh_guard["ready"] is True

    # Round-8 Edge: Dangling symlink mino_operation_state.sqlite3 alongside legacy pm_operation_state.sqlite3
    # MUST be rejected before child spawn, leaving the dangling target dir uncreated and legacy DB untouched!
    dangling_feishu_dir = tmp_path / "feishu-dangling-op"
    dangling_data = dangling_feishu_dir / "data"
    dangling_data.mkdir(parents=True)
    legacy_op_db = dangling_data / "pm_operation_state.sqlite3"
    legacy_op_db.write_bytes(b"legacy-op-bytes")
    missing_target_dir = tmp_path / "never-create-this-dir"
    (dangling_data / "mino_operation_state.sqlite3").symlink_to(missing_target_dir / "op.sqlite3")
    dangling_cfg = dangling_feishu_dir / "config.yaml"
    dangling_cfg.write_text(
        yaml.safe_dump(
            {
                "account": "main",
                "storage": {"backend": "feishu"},
                "data": {"dir": str(dangling_data)},
                "service": {"host": "127.0.0.1", "port": _free_port()},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    r_dangling_op = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "--config", str(dangling_cfg), "admin", "service", "api", "start", "--json"],
        cwd=ROOT,
        env=_clean_home_env(tmp_path / "f-home-dangling"),
        capture_output=True, text=True, check=False,
    )
    assert r_dangling_op.returncode == 1
    assert json.loads(r_dangling_op.stdout)["error"]["code"] == "OPERATION_DB_ROLE_CONFLICT"
    assert not missing_target_dir.exists()
    assert legacy_op_db.read_bytes() == b"legacy-op-bytes"

    # Also rejecting missing mino_operation_state.sqlite3 when unmigrated legacy pm_operation_state.sqlite3 exists
    (dangling_data / "mino_operation_state.sqlite3").unlink()
    r_legacy_op = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "--config", str(dangling_cfg), "admin", "service", "api", "start", "--json"],
        cwd=ROOT,
        env=_clean_home_env(tmp_path / "f-home-legacy"),
        capture_output=True, text=True, check=False,
    )
    assert r_legacy_op.returncode == 1
    assert json.loads(r_legacy_op.stdout)["error"]["code"] == "OPERATION_DB_ROLE_CONFLICT"
    assert legacy_op_db.read_bytes() == b"legacy-op-bytes"

    # 2. Feishu YAML reboot_start_command replayed through real parser + apply_runtime_env_overrides stays 'feishu'
    feishu_port = _free_port()
    feishu_cfg = tmp_path / "feishu.yaml"
    feishu_data = tmp_path / "feishu-data"
    feishu_logs = tmp_path / "feishu-logs"
    feishu_cfg.write_text(
        yaml.safe_dump(
            {
                "account": "main",
                "storage": {"backend": "feishu"},
                "data": {"dir": str(feishu_data)},
                "service": {"host": "127.0.0.1", "port": feishu_port},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    r_f_st = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "--config", str(feishu_cfg), "admin", "service", "api", "status", "--json"],
        cwd=ROOT,
        env=_clean_home_env(tmp_path / "f-home", {"MINO_LOGS_DIR": str(feishu_logs)}),
        capture_output=True, text=True, check=False,
    )
    reboot_cmd = json.loads(r_f_st.stdout)["data"]["reboot_start_command"]
    assert "--db-path" not in reboot_cmd
    assert "MINO_STORAGE_BACKEND=feishu" in reboot_cmd

    # Parse env prefixes and CLI tokens and run real parser + apply_runtime_env_overrides in clean env
    tokens = shlex.split(reboot_cmd)
    env_assignments: dict[str, str] = {}
    cmd_start = 0
    for idx, tok in enumerate(tokens):
        if "=" in tok and not tok.startswith(("/", "-", ".")):
            k, v = tok.split("=", 1)
            env_assignments[k] = v
        else:
            cmd_start = idx
            break
    cli_argv = tokens[cmd_start + 1:]

    for k in list(os.environ):
        if k.startswith(("MINO_", "PM_", "PORTFOLIO_")):
            monkeypatch.delenv(k, raising=False)
    for k, v in env_assignments.items():
        monkeypatch.setenv(k, v)

    parser, _ = build_parser_and_registry()
    parsed_ns = parser.parse_args(cli_argv)
    prev_env = apply_runtime_env_overrides(parsed_ns)
    try:
        ctx = local_services._resolve_api_context(host=parsed_ns.host, port=parsed_ns.port)
        assert ctx["storage_backend"] == "feishu"
        assert Path(ctx["config_file"]).resolve() == feishu_cfg.resolve()
        assert Path(ctx["data_dir"]).resolve() == feishu_data.resolve()
    finally:
        restore_runtime_env_overrides(prev_env)


def test_config_init_rejects_conflicting_env_data_dir_and_web_state_dir_with_existing_ledger(tmp_path: Path):
    """Round-3 Fix 3: When existing 3-DB ledger lives in A with MINO_DATA_DIR=A and MINO_WEB_STATE_DIR=web-old,
    running `config init --init-data-dir B --web-state-dir web-new` MUST detect A's existing DBs and reject
    both preview and apply with DB_OVERRIDE_CONFLICT (never reporting existing_dbs=[] or writing B.yaml).
    """
    inst_a = _init_isolated_instance(tmp_path / "inst-A", api_port=_free_port(), web_port=_free_port())
    dir_a = Path(inst_a["data_dir"])
    web_old = Path(inst_a["web_dir"])
    dir_b = tmp_path / "inst-B-data"
    web_new = tmp_path / "inst-B-web"
    cfg_b = tmp_path / "config-B.yaml"

    conflict_env = _clean_home_env(
        tmp_path / "home-conflict",
        {
            "MINO_DATA_DIR": str(dir_a),
            "MINO_WEB_STATE_DIR": str(web_old),
        },
    )

    # Preview via real CLI MUST fail closed with DB_OVERRIDE_CONFLICT
    r_prev = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "--config", str(cfg_b),
            "admin", "config", "init",
            "--account", "main",
            "--init-data-dir", str(dir_b),
            "--web-state-dir", str(web_new),
            "--json",
        ],
        cwd=ROOT, env=conflict_env, capture_output=True, text=True, check=False,
    )
    assert r_prev.returncode != 0
    assert json.loads(r_prev.stdout)["error"]["code"] == "DB_OVERRIDE_CONFLICT"

    # Apply + confirm via real CLI MUST also fail closed and NOT write config-B.yaml
    r_apply = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "--config", str(cfg_b),
            "admin", "config", "init",
            "--account", "main",
            "--init-data-dir", str(dir_b),
            "--web-state-dir", str(web_new),
            "--apply", "--confirm", "--json",
        ],
        cwd=ROOT, env=conflict_env, capture_output=True, text=True, check=False,
    )
    assert r_apply.returncode != 0
    assert json.loads(r_apply.stdout)["error"]["code"] == "DB_OVERRIDE_CONFLICT"
    assert not cfg_b.exists()

    # Direct inspection confirms existing_dbs reports A's real 3 DBs (NEVER [])!
    import argparse
    from src.cli import admin_ops
    saved = {k: os.environ.get(k) for k in ("MINO_DATA_DIR", "MINO_WEB_STATE_DIR", "MINO_CONFIG_FILE")}
    os.environ["MINO_DATA_DIR"] = str(dir_a)
    os.environ["MINO_WEB_STATE_DIR"] = str(web_old)
    os.environ["MINO_CONFIG_FILE"] = str(cfg_b)
    try:
        res = admin_ops.cmd_config_init(
            argparse.Namespace(
                apply=False, confirm=False, json=True,
                account="main", cutover_date="2026-12-27", manual_only=True,
                init_data_dir=str(dir_b), data_dir=None, web_state_dir=str(web_new), web_port=None,
                config=str(cfg_b),
            )
        )
        assert res["success"] is False and res["code"] == "DB_OVERRIDE_CONFLICT"
        assert res["existing_state"]["override_conflict"] is True
        assert res["existing_state"]["existing_ledger_detected"] is True
        assert len(res["existing_state"]["existing_dbs"]) == 3
        assert str(dir_a / "portfolio.sqlite3") in res["existing_state"]["existing_dbs"]
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # Global --data-dir B MUST NOT mask inherited MINO_DATA_DIR=A or PM_DATA_DIR=A (both preview & direct apply fail!)
    for env_key in ("MINO_DATA_DIR", "PM_DATA_DIR"):
        env_dir_override = _clean_home_env(tmp_path / f"home-{env_key}", {env_key: str(dir_a)})
        cfg_g = tmp_path / f"cfg-global-{env_key}.yaml"
        for extra_flags in ([], ["--apply", "--confirm"]):
            r_g = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts/mino.py"),
                    "--config", str(cfg_g),
                    "--data-dir", str(dir_b),
                    "admin", "config", "init",
                    "--account", "main",
                    *extra_flags,
                    "--json",
                ],
                cwd=ROOT, env=env_dir_override, capture_output=True, text=True, check=False,
            )
            assert r_g.returncode != 0, (env_key, extra_flags, r_g.stdout)
            assert json.loads(r_g.stdout)["error"]["code"] == "DB_OVERRIDE_CONFLICT"
        assert not cfg_g.exists()

    # Inherited MINO_SQLITE_DB_PATH / PM_SQLITE_DB_PATH = A/portfolio.sqlite3 MUST NOT be masked by global --db-path B/...
    for env_key in ("MINO_SQLITE_DB_PATH", "PM_SQLITE_DB_PATH"):
        env_db_override = _clean_home_env(
            tmp_path / f"home-{env_key}",
            {env_key: str(dir_a / "portfolio.sqlite3")},
        )
        cfg_db = tmp_path / f"cfg-db-{env_key}.yaml"
        for extra_flags in ([], ["--apply", "--confirm"]):
            r_db = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts/mino.py"),
                    "--config", str(cfg_db),
                    "--db-path", str(dir_b / "portfolio.sqlite3"),
                    "admin", "config", "init",
                    "--account", "main",
                    "--init-data-dir", str(dir_b),
                    *extra_flags,
                    "--json",
                ],
                cwd=ROOT, env=env_db_override, capture_output=True, text=True, check=False,
            )
            assert r_db.returncode != 0, (env_key, extra_flags, r_db.stdout)
            assert json.loads(r_db.stdout)["error"]["code"] == "DB_OVERRIDE_CONFLICT"
        assert not cfg_db.exists()

    # Positive matching-path case: inherited MINO_DATA_DIR == --data-dir B_fresh succeeds for both preview & apply!
    dir_b_fresh = tmp_path / "inst-B-fresh"
    cfg_ok = tmp_path / "cfg-matching.yaml"
    matching_env = _clean_home_env(tmp_path / "home-match", {"MINO_DATA_DIR": str(dir_b_fresh)})
    r_ok_prev = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "--config", str(cfg_ok),
            "--data-dir", str(dir_b_fresh),
            "admin", "config", "init", "--account", "main", "--json",
        ],
        cwd=ROOT, env=matching_env, capture_output=True, text=True, check=False,
    )
    assert r_ok_prev.returncode == 0, r_ok_prev.stdout + r_ok_prev.stderr
    r_ok_apply = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "--config", str(cfg_ok),
            "--data-dir", str(dir_b_fresh),
            "admin", "config", "init", "--account", "main", "--apply", "--confirm", "--json",
        ],
        cwd=ROOT, env=matching_env, capture_output=True, text=True, check=False,
    )
    assert r_ok_apply.returncode == 0, r_ok_apply.stdout + r_ok_apply.stderr
    assert cfg_ok.is_file()

    # Round-5 Edge 1: Inherited MINO_DATA_DIR=A + MINO_SQLITE_DB_PATH=A/portfolio.sqlite3 with explicit --db-path B/...
    # MUST NOT ignore --db-path even though env_sqlite matches anchored_data/portfolio.sqlite3!
    env_both_a = _clean_home_env(
        tmp_path / "home-both-a",
        {"MINO_DATA_DIR": str(dir_a), "MINO_SQLITE_DB_PATH": str(dir_a / "portfolio.sqlite3")},
    )
    cfg_e1 = tmp_path / "cfg-edge1.yaml"
    for extra_flags in ([], ["--apply", "--confirm"]):
        r_e1 = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts/mino.py"),
                "--config", str(cfg_e1),
                "--db-path", str(dir_b / "portfolio.sqlite3"),
                "admin", "config", "init", "--account", "main", *extra_flags, "--json",
            ],
            cwd=ROOT, env=env_both_a, capture_output=True, text=True, check=False,
        )
        assert r_e1.returncode != 0, (extra_flags, r_e1.stdout)
        assert json.loads(r_e1.stdout)["error"]["code"] == "DB_OVERRIDE_CONFLICT"
    assert not cfg_e1.exists()

    # Conflicting --init-data-dir B and global --data-dir C MUST fail closed!
    cfg_e1b = tmp_path / "cfg-edge1b.yaml"
    r_e1b = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "--config", str(cfg_e1b),
            "--data-dir", str(tmp_path / "dir-C"),
            "admin", "config", "init", "--account", "main", "--init-data-dir", str(dir_b), "--json",
        ],
        cwd=ROOT, env=_clean_home_env(tmp_path / "home-e1b"), capture_output=True, text=True, check=False,
    )
    assert r_e1b.returncode != 0
    assert json.loads(r_e1b.stdout)["error"]["code"] == "INVALID_CONFIG_INIT_ARGS"

    # Round-5 Edge 2: Global --data-dir B or --db-path WITHOUT --account MUST NOT skip conflict check or drop B!
    env_a_only = _clean_home_env(tmp_path / "home-a-only", {"MINO_DATA_DIR": str(dir_a)})
    cfg_e2 = tmp_path / "cfg-edge2.yaml"
    for extra_flags in ([], ["--apply", "--confirm"]):
        r_e2 = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts/mino.py"),
                "--config", str(cfg_e2),
                "--data-dir", str(dir_b),
                "admin", "config", "init", *extra_flags, "--json",
            ],
            cwd=ROOT, env=env_a_only, capture_output=True, text=True, check=False,
        )
        assert r_e2.returncode != 0, (extra_flags, r_e2.stdout)
        assert json.loads(r_e2.stdout)["error"]["code"] == "DB_OVERRIDE_CONFLICT"
    assert not cfg_e2.exists()

    # Round-5 Edge 3: Conflicting dual aliases (MINO_SQLITE_DB_PATH vs PM_SQLITE_DB_PATH) MUST fail with CONFLICTING_ENV_CONFIGURATION!
    env_dual = _clean_home_env(
        tmp_path / "home-dual-alias",
        {
            "MINO_SQLITE_DB_PATH": str(dir_b / "portfolio.sqlite3"),
            "PM_SQLITE_DB_PATH": str(dir_a / "portfolio.sqlite3"),
        },
    )
    cfg_e3 = tmp_path / "cfg-edge3.yaml"
    for extra_flags in ([], ["--apply", "--confirm"]):
        r_e3 = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts/mino.py"),
                "--config", str(cfg_e3),
                "--db-path", str(dir_b / "portfolio.sqlite3"),
                "admin", "config", "init", "--account", "main", "--init-data-dir", str(dir_b),
                *extra_flags, "--json",
            ],
            cwd=ROOT, env=env_dual, capture_output=True, text=True, check=False,
        )
        assert r_e3.returncode != 0, (extra_flags, r_e3.stdout)
        assert json.loads(r_e3.stdout)["error"]["code"] == "CONFLICTING_ENV_CONFIGURATION"
    assert not cfg_e3.exists()

    # Round-6 Edge 1: Symlink + `..` traversal (T/current -> A/release; MINO_DATA_DIR=T/current/../data vs --data-dir T/data)
    # MUST NOT lexically collapse `..` before symlink resolution!
    sym_root = tmp_path / "sym-root"
    sym_root.mkdir()
    (inst_a["base"] / "release").mkdir(exist_ok=True)
    (sym_root / "current").symlink_to(inst_a["base"] / "release")
    empty_t_data = sym_root / "data"
    empty_t_data.mkdir()
    env_sym_dotdot = _clean_home_env(
        tmp_path / "home-sym-dd",
        {"MINO_DATA_DIR": f"{sym_root / 'current'}/../data"},
    )
    cfg_sym = tmp_path / "cfg-sym-dd.yaml"
    for extra_flags in ([], ["--apply", "--confirm"]):
        r_sym = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts/mino.py"),
                "--config", str(cfg_sym),
                "--data-dir", str(empty_t_data),
                "admin", "config", "init", "--account", "main", *extra_flags, "--json",
            ],
            cwd=ROOT, env=env_sym_dotdot, capture_output=True, text=True, check=False,
        )
        assert r_sym.returncode != 0, (extra_flags, r_sym.stdout)
        assert json.loads(r_sym.stdout)["error"]["code"] == "DB_OVERRIDE_CONFLICT"
    assert not cfg_sym.exists()

    # Round-6 Edge 2: Trailing space in inherited directory name vs no trailing space in CLI --data-dir
    trail_base = tmp_path / "trail-inst"
    trail_data_spaced = trail_base / "data "
    trail_inst = _init_isolated_instance(trail_base, api_port=_free_port(), web_port=_free_port())
    shutil.copytree(trail_inst["data_dir"], trail_data_spaced)
    env_trail = _clean_home_env(tmp_path / "home-trail", {"MINO_DATA_DIR": str(trail_data_spaced)})
    cfg_trail = tmp_path / "cfg-trail.yaml"
    for extra_flags in ([], ["--apply", "--confirm"]):
        r_tr = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts/mino.py"),
                "--config", str(cfg_trail),
                "--data-dir", str(trail_base / "data"),
                "admin", "config", "init", "--account", "main", *extra_flags, "--json",
            ],
            cwd=ROOT, env=env_trail, capture_output=True, text=True, check=False,
        )
        assert r_tr.returncode != 0, (extra_flags, r_tr.stdout)
        assert json.loads(r_tr.stdout)["error"]["code"] == "DB_OVERRIDE_CONFLICT"
    assert not cfg_trail.exists()

    # Round-6 Edge 3: Dual alias differing ONLY by a trailing space MUST fail with CONFLICTING_ENV_CONFIGURATION!
    env_dual_space = _clean_home_env(
        tmp_path / "home-dual-space",
        {
            "MINO_SQLITE_DB_PATH": str(dir_b / "portfolio.sqlite3"),
            "PM_SQLITE_DB_PATH": str(dir_b / "portfolio.sqlite3") + " ",
        },
    )
    cfg_ds = tmp_path / "cfg-dual-space.yaml"
    for extra_flags in ([], ["--apply", "--confirm"]):
        r_ds = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts/mino.py"),
                "--config", str(cfg_ds),
                "--db-path", str(dir_b / "portfolio.sqlite3"),
                "--data-dir", str(dir_b),
                "admin", "config", "init", "--account", "main", *extra_flags, "--json",
            ],
            cwd=ROOT, env=env_dual_space, capture_output=True, text=True, check=False,
        )
        assert r_ds.returncode != 0, (extra_flags, r_ds.stdout)
        assert json.loads(r_ds.stdout)["error"]["code"] == "CONFLICTING_ENV_CONFIGURATION"
    assert not cfg_ds.exists()

    # Round-7 Edge 1: Two real 3-DB ledgers A and B, B/current -> A/release, MINO_DATA_DIR=B/current/../data:
    # config doctor, _resolve_api_context, _resolve_web_context, and reboot_start_command MUST all bind A/data (NEVER B/data)!
    inst_b_full = _init_isolated_instance(tmp_path / "inst-B-full", api_port=_free_port(), web_port=_free_port())
    (inst_a["base"] / "release").mkdir(exist_ok=True)
    b_current = Path(inst_b_full["base"]) / "current"
    b_current.symlink_to(inst_a["base"] / "release")
    sym_data_env = {
        **inst_a["env"],
        "MINO_DATA_DIR": f"{b_current}/../data",
    }
    r_doc_sym = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "config", "doctor", "--json"],
        cwd=ROOT, env=sym_data_env, capture_output=True, text=True, check=False,
    )
    assert r_doc_sym.returncode == 0, r_doc_sym.stdout + r_doc_sym.stderr
    assert Path(json.loads(r_doc_sym.stdout)["data"]["data_dir"]).resolve() == dir_a.resolve()

    r_api_sym = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "status", "--port", str(_free_port()), "--json"],
        cwd=ROOT, env=sym_data_env, capture_output=True, text=True, check=False,
    )
    api_sym_data = json.loads(r_api_sym.stdout)["data"]
    assert Path(api_sym_data["data_dir"]).resolve() == dir_a.resolve()
    assert Path(api_sym_data["sqlite_db_path"]).resolve() == (dir_a / "portfolio.sqlite3").resolve()
    assert Path(api_sym_data["effects_db_path"]).resolve() == (dir_a / "cash_flow_effects.sqlite3").resolve()
    assert Path(api_sym_data["operation_state_db_path"]).resolve() == (dir_a / "mino_operation_state.sqlite3").resolve()
    assert str(dir_a.resolve()) in api_sym_data["reboot_start_command"]

    r_web_sym = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "web", "status", "--port", str(_free_port()), "--json"],
        cwd=ROOT, env=sym_data_env, capture_output=True, text=True, check=False,
    )
    web_sym_data = json.loads(r_web_sym.stdout)["data"]
    assert Path(web_sym_data["data_dir"]).resolve() == dir_a.resolve()
    assert Path(web_sym_data["sqlite_db_path"]).resolve() == (dir_a / "portfolio.sqlite3").resolve()
    assert Path(web_sym_data["effects_db_path"]).resolve() == (dir_a / "cash_flow_effects.sqlite3").resolve()
    assert Path(web_sym_data["operation_state_db_path"]).resolve() == (dir_a / "mino_operation_state.sqlite3").resolve()

    # Round-7 Edge 2: Config filename with trailing space MUST NOT be stripped by local_services
    cfg_no_space = tmp_path / "space-cfg.yaml"
    cfg_with_space = tmp_path / "space-cfg.yaml "
    cfg_no_space.write_text(yaml.safe_dump({"account": "no_space", "storage": {"backend": "sqlite"}, "data": {"dir": str(inst_b_full["data_dir"])}}), encoding="utf-8")
    cfg_with_space.write_text(yaml.safe_dump({"account": "with_space", "storage": {"backend": "sqlite"}, "data": {"dir": str(dir_a)}}), encoding="utf-8")
    env_trail_cfg = _clean_home_env(tmp_path / "home-trail-cfg", {"MINO_CONFIG_FILE": str(cfg_with_space)})
    r_api_tr_cfg = subprocess.run(
        [sys.executable, str(ROOT / "scripts/mino.py"), "admin", "service", "api", "status", "--port", str(_free_port()), "--json"],
        cwd=ROOT, env=env_trail_cfg, capture_output=True, text=True, check=False,
    )
    api_tr_data = json.loads(r_api_tr_cfg.stdout)["data"]
    assert api_tr_data["config_file"] == str(cfg_with_space)
    assert Path(api_tr_data["data_dir"]).resolve() == dir_a.resolve()

    # Round-7 Edge 3: Dangling symlink config.yaml MUST remain unchanged on preview & apply (zero-arg & parameterized)
    dangling_dir = tmp_path / "dangling-cfg-test"
    dangling_dir.mkdir()
    dangling_link = dangling_dir / "config.yaml"
    dangling_target = tmp_path / "nonexistent-sub" / "real.yaml"
    dangling_link.symlink_to(dangling_target)
    clean_dangling_env = _clean_home_env(tmp_path / "home-dangling")
    for extra in (
        [],
        ["--apply", "--confirm"],
        ["--account", "main"],
        ["--account", "main", "--apply", "--confirm"],
    ):
        r_d = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts/mino.py"),
                "--config", str(dangling_link),
                "admin", "config", "init", *extra, "--json",
            ],
            cwd=ROOT, env=clean_dangling_env, capture_output=True, text=True, check=False,
        )
        assert r_d.returncode == 0, (extra, r_d.stdout + r_d.stderr)
        assert json.loads(r_d.stdout)["data"]["status"] == "unchanged"
    assert dangling_link.is_symlink()
    assert not dangling_target.exists()
    assert not dangling_target.parent.exists()

    # Round-7 Edge 4: Explicit `--config B/current/../custom.yaml` writes A/custom.yaml (NOT B/custom.yaml)!
    clean_sym_cfg_env = _clean_home_env(tmp_path / "home-sym-cfg")
    r_sym_cfg = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/mino.py"),
            "--config", f"{b_current}/../custom.yaml",
            "admin", "config", "init", "--account", "main", "--apply", "--confirm", "--json",
        ],
        cwd=ROOT, env=clean_sym_cfg_env, capture_output=True, text=True, check=False,
    )
    assert r_sym_cfg.returncode == 0, r_sym_cfg.stdout + r_sym_cfg.stderr
    assert (Path(inst_a["base"]) / "custom.yaml").is_file()
    assert not (Path(inst_b_full["base"]) / "custom.yaml").exists()
