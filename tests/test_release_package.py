"""Exercise the shipped archive and bootstrap without network or system writes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import jsonschema
import pytest

from scripts import publish_release as publisher
from scripts.build_release_package import build

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def package(tmp_path_factory):
    directory = tmp_path_factory.mktemp("runtime-package")
    repository = directory / "repository"
    repository.mkdir()
    # Include current edits as well as committed files, without local ignored data.
    tracked = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT,
    ).decode().split("\0")
    for relative in set(tracked) - {""}:
        source = ROOT / relative
        if source.is_file():
            destination = repository / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    (repository / "future-development-file.md").write_text("Not part of the runtime.\n")
    subprocess.run(["git", "init", "--initial-branch=main", str(repository)], check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repository, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Package Test", "-c", "user.email=package@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "-m", "Package fixture"],
        cwd=repository, check=True, capture_output=True,
    )
    archive, checksums = build(repository, directory / "dist")
    return repository, archive, checksums


def _assert_archive_markdown_links_reachable(runtime: Path, entry: Path) -> set[Path]:
    """Recursively verify local markdown links starting from entry resolve inside runtime."""
    runtime_root = runtime.resolve()
    link_queue = [entry.resolve()]
    visited_docs: set[Path] = set()
    while link_queue:
        doc_path = link_queue.pop(0)
        if doc_path in visited_docs:
            continue
        visited_docs.add(doc_path)
        for target in re.findall(r"\]\(([^)]+)\)", doc_path.read_text(encoding="utf-8")):
            if target.startswith(("#", "http://", "https://", "mailto:")):
                continue
            resolved = (doc_path.parent / target.split("#", 1)[0]).resolve()
            resolved.relative_to(runtime_root)
            assert resolved.is_file(), f"{target} linked from {doc_path.relative_to(runtime_root)}"
            if resolved.suffix.lower() == ".md" and resolved not in visited_docs:
                link_queue.append(resolved)
    return visited_docs


def test_runtime_archive_excludes_development_and_unknown_root_files(package, tmp_path):
    _, archive, checksums = package
    version = (ROOT / "VERSION").read_text().strip()
    assert checksums.read_text() == f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n"
    with tarfile.open(archive) as source:
        source.extractall(tmp_path, filter="data")
        paths = {m.name.split("/", 1)[1] for m in source.getmembers() if m.isfile()}
    assert not any(path.startswith(("tests/", "docs/gateflow/", "docs/reviews/", "decisions/", ".")) for path in paths)
    assert not paths & {
        "AGENTS.md",
        "LESSONS.md",
        "pm",
        "scripts/pm.py",
        "src/write_guard.py",
        "scripts/ssh_selfcheck.sh",
        "scripts/start_public_server.sh",
        "scripts/migrate_feishu_to_sqlite.py",
        "src/maintenance/sqlite_migration.py",
        "src/maintenance/parity_nav_nulls.py",
        "scripts/portfolio_scheduled_job.sh",
        "future-development-file.md",
        "scripts/publish_release.py",
        "scripts/export_om_openapi.py",
        "scripts/export_lynx_openapi.py",
        "contracts/om-api/v1.openapi.json",
        "contracts/lynx-api/v1.openapi.json",
    }
    assert {
        "mino",
        "SKILL.md",
        "docs/skill-operations.md",
        "scripts/mino.py",
        "scripts/mino_scheduled_job.sh",
        "src/cli/main.py",
        "src/maintenance/legacy_migration.py",
        "scripts/install.sh",
        "scripts/prepare_release.sh",
        "scripts/serve_web.py",
        "src/storage/sqlite/storage.py",
        "src/storage/sqlite/backup.py",
        "src/service/lynx_http.py",
        "src/service/auth.py",
        "src/web/app.py",
        "src/web/auth.py",
        "src/web/config.py",
        "src/web/network.py",
        "src/web/templates/base.html",
        "src/web/templates/login.html",
        "src/web/templates/index.html",
        "src/web/static/theme.css",
        "src/web/static/site.css",
        "src/web/static/mino-icons-b.css",
        "src/web/static/mino-v12-motion.css",
        "src/web/templates/icons.html",
        "src/web/static/site.js",
        "src/web/static/favicon.svg",
        "src/web/static/media/shore.mp4",
        "src/web/static/media/shore-poster.jpg",
        "src/web/static/media/LICENSE_SOURCE.md",
        "LICENSE",
    } <= paths
    runtime = tmp_path / f"mino-{version}"
    assert (runtime / "SKILL.md").read_bytes() == (ROOT / "SKILL.md").read_bytes()
    assert (runtime / "docs/skill-operations.md").read_bytes() == (ROOT / "docs/skill-operations.md").read_bytes()
    assert "(SKILL.md)" in (runtime / "README.md").read_text()
    visited_docs = _assert_archive_markdown_links_reachable(runtime, runtime / "SKILL.md")
    assert (runtime / "docs/deploy-macos.md").resolve() in visited_docs
    schema = runtime / "contracts/quality-monitoring/quality_status.v1.schema.json"
    jsonschema.Draft202012Validator.check_schema(json.loads(schema.read_text()))
    assert (runtime / "docs/schema.md").is_file()
    assert os.access(runtime / "mino", os.X_OK)
    assert os.access(runtime / "scripts/mino_scheduled_job.sh", os.X_OK)
    assert not (runtime / "pm").exists()
    assert not (runtime / "scripts/pm.py").exists()
    environment = {**os.environ, "MINO_CONFIG_FILE": str(runtime / "config.yaml"),
                   "MINO_DATA_DIR": str(tmp_path / "state")}
    for arguments in (["--help"], ["admin", "config", "init", "--apply", "--confirm", "--json"]):
        result = subprocess.run(
            [sys.executable, str(runtime / "scripts/mino.py"), *arguments],
            cwd=runtime, env=environment, capture_output=True, text=True, check=False, timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    assert (runtime / "config.yaml").read_bytes() == (runtime / "config.example.yaml").read_bytes()


@pytest.fixture
def bootstrap(package, tmp_path):
    _, archive, checksums = package
    tools = tmp_path / "bin"
    tools.mkdir()
    curl = tools / "curl"
    curl.write_text(f"""#!{sys.executable}
import json
import os
from pathlib import Path
import shutil
import sys
args = sys.argv[1:]
with open(os.environ['DOWNLOAD_LOG'], 'a') as log:
    log.write(repr(args) + '\\n')
url = next(arg for arg in args if arg.startswith('http://') or arg.startswith('https://'))
out = Path(args[args.index('-o') + 1])
ver = os.environ['PACKAGE_VERSION']
tag = 'v' + ver
archive_name = f'mino-{{ver}}.tar.gz'
if url.endswith('/releases/latest') or '/releases/tags/' in url:
    requested_tag = url.rsplit('/', 1)[-1] if '/releases/tags/' in url else tag
    payload = {{
        'tag_name': os.environ.get('RELEASE_TAG_OVERRIDE', requested_tag),
        'draft': os.environ.get('RELEASE_DRAFT', '0') == '1',
        'prerelease': os.environ.get('RELEASE_PRERELEASE', '0') == '1',
        'assets': [
            {{'name': archive_name, 'browser_download_url': f'https://example.invalid/download/{{tag}}/{{archive_name}}'}},
            {{'name': 'SHA256SUMS', 'browser_download_url': f'https://example.invalid/download/{{tag}}/SHA256SUMS'}},
        ],
    }}
    out.write_text(json.dumps(payload), encoding='utf-8')
elif url.endswith('.tar.gz'):
    shutil.copyfile(os.environ['PACKAGE_ARCHIVE'], out)
else:
    shutil.copyfile(os.environ['PACKAGE_CHECKSUMS'], out)
""")
    curl.chmod(0o755)
    python = tools / "bootstrap-python"
    python.write_text(f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys
args = [a for a in sys.argv[1:] if a != '-I']
if args[:2] == ['-m', 'venv']:
    binary = Path(args[2]) / 'bin/python'
    binary.parent.mkdir(parents=True, exist_ok=True)
    (binary.parent.parent / 'pyvenv.cfg').write_text('home = fixture')
    if not binary.exists():
        binary.symlink_to(Path(__file__).resolve())
elif '-m' in args and args[args.index('-m') + 1] == 'pip':
    idx = args.index('pip')
    with open(os.environ['PIP_LOG'], 'a') as log:
        log.write(json.dumps(args[idx + 1:]) + '\\n')
    if 'install' in args and os.environ.get('FAIL_PIP'):
        raise SystemExit(1)
elif len(args) > 0 and args[0].endswith('/scripts/install_linux.py'):
    Path(os.environ['ASSET_LOG']).write_text(json.dumps(args))
else:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
""")
    python.chmod(0o755)
    environment = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"],
                   "PACKAGE_VERSION": (ROOT / "VERSION").read_text().strip(),
                   "PACKAGE_ARCHIVE": str(archive), "PACKAGE_CHECKSUMS": str(checksums),
                   "DOWNLOAD_LOG": str(tmp_path / "downloads"), "ASSET_LOG": str(tmp_path / "assets"),
                   "PIP_LOG": str(tmp_path / "pip")}
    for name in list(environment):
        if name.startswith(("PORTFOLIO_", "MINO_", "PM_")):
            environment.pop(name)
    app = tmp_path / "installed"

    def invoke(*extra, script: str = "scripts/install.sh"):
        return subprocess.run(
            ["bash", str(ROOT / script), "--dir", str(app),
             "--python", str(python), *extra], cwd=tmp_path,
            env=environment, capture_output=True, text=True, check=False,
        )
    return invoke, app, environment


def test_default_installer_downloads_verified_runtime_and_stops_on_existing(bootstrap):
    invoke, app, environment = bootstrap
    result = invoke("--json")
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["success"] is True
    assert payload["mode"] == "program_install"
    assert payload["version"] == environment["PACKAGE_VERSION"]
    assert payload["cli_path"] == str(app / "mino")
    assert payload["skill_path"] == str(app / "SKILL.md")
    assert not (app / ".git").exists()
    assert not (app / "tests").exists()
    assert not (app / "docs/gateflow").exists()
    assert (app / "scripts/serve.py").is_file()
    assert (app / "scripts/prepare_release.sh").is_file()
    assert not Path(environment["ASSET_LOG"]).exists()
    # Second run on existing installation must stop before downloading or mutating.
    before_dl = Path(environment["DOWNLOAD_LOG"]).read_text()
    repeat = invoke("--ref", "v" + environment["PACKAGE_VERSION"], "--json")
    assert repeat.returncode != 0
    repeat_payload = json.loads(repeat.stdout)
    assert repeat_payload["error_code"] == "EXISTING_INSTALLATION_FOUND"
    assert environment["PACKAGE_VERSION"] in repeat_payload["message"]
    assert Path(environment["DOWNLOAD_LOG"]).read_text() == before_dl


@pytest.mark.parametrize("missing", [False, True])
def test_offline_preparation_never_applies_services(bootstrap, tmp_path, missing):
    invoke, app, environment = bootstrap
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    if missing:
        environment["FAIL_PIP"] = "1"
    result = invoke(
        "--ref", "v" + environment["PACKAGE_VERSION"],
        "--wheel-dir", str(wheels),
        script="scripts/prepare_release.sh",
    )
    assert (result.returncode != 0) is missing, result.stdout + result.stderr
    assert not Path(environment["ASSET_LOG"]).exists()
    calls = [json.loads(line) for line in Path(environment["PIP_LOG"]).read_text().splitlines()]
    assert "--no-index" in calls[0] and "--only-binary=:all:" in calls[0]
    assert str(wheels) in calls[0]
    assert len(calls) == (1 if missing else 2)
    if not missing:
        assert calls[1][-1] == "check"
        receipt = json.loads((app / ".mino-prepared-release.json").read_text())
        assert receipt["status"] == "prepared"
        assert receipt["version"] == environment["PACKAGE_VERSION"]
        assert receipt["package_sha256"] == hashlib.sha256(Path(environment["PACKAGE_ARCHIVE"]).read_bytes()).hexdigest()
        assert receipt["files"]["scripts/mino.py"] == hashlib.sha256((app / "scripts/mino.py").read_bytes()).hexdigest()
        assert receipt["venv_config_sha256"] == hashlib.sha256((app / ".venv/pyvenv.cfg").read_bytes()).hexdigest()
    else:
        assert json.loads((app / ".mino-prepared-release.json").read_text())["status"] == "source_verified"
    repeat = invoke(
        "--ref", "v" + environment["PACKAGE_VERSION"],
        "--wheel-dir", str(wheels),
        script="scripts/prepare_release.sh",
    )
    assert repeat.returncode != 0
    assert not Path(environment["ASSET_LOG"]).exists()


def test_checksum_failure_never_installs_or_runs_assets(bootstrap, tmp_path):
    invoke, app, environment = bootstrap
    damaged = tmp_path / "bad-checksums"
    damaged.write_text("0" * 64 + "  " + Path(environment["PACKAGE_ARCHIVE"]).name + "\n")
    environment["PACKAGE_CHECKSUMS"] = str(damaged)
    result = invoke()
    assert result.returncode != 0
    assert "checksum mismatch" in result.stderr
    assert not app.exists()
    assert not Path(environment["ASSET_LOG"]).exists()


def test_runtime_mode_refuses_source_checkout_without_mutation(bootstrap):
    invoke, app, environment = bootstrap
    app.mkdir()
    (app / ".git").mkdir()
    result = invoke()
    assert result.returncode != 0
    assert "EXISTING_GIT_CHECKOUT" in result.stderr
    assert not Path(environment["DOWNLOAD_LOG"]).exists()


def test_retired_source_option_is_explicitly_rejected(package, bootstrap):
    repository, _, _ = package
    invoke, app, environment = bootstrap
    result = invoke("--source", "--repo", str(repository), "--ref", "main")
    assert result.returncode == 2
    assert "Retired option '--source'" in result.stderr
    assert not app.exists()
    assert not Path(environment["DOWNLOAD_LOG"]).exists()


@pytest.mark.parametrize("remote_assets", [None, [], [{"name": "unexpected", "size": 1}]])
def test_public_release_with_incomplete_assets_is_not_accepted(package, remote_assets):
    _, archive, checksums = package
    sha = "a" * 40
    tag = "v" + (ROOT / "VERSION").read_text().strip()

    class Reads:
        def get(self, path, *, missing=False):
            if path.startswith("/git/ref/"):
                return {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": sha}}
            return {"tag_name": tag, "draft": False, "assets": remote_assets}

    with pytest.raises(publisher.ReleaseError, match="release assets"):
        publisher.publish(reads=Reads(), mutate=lambda command: pytest.fail("unexpected mutation"),
                          repo="example/runtime", tag=tag, expected_sha=sha, head_sha=sha,
                          version=tag[1:], assets=(archive, checksums))


def test_publisher_attaches_and_reads_back_exact_built_assets(package):
    _, archive, checksums = package
    assets = (archive, checksums)
    metadata = publisher._asset_metadata(assets)
    sha = "a" * 40
    tag = "v" + (ROOT / "VERSION").read_text().strip()
    calls = []

    class Reads:
        def get(self, path, *, missing=False):
            if path.startswith("/git/ref/"):
                return {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": sha}}
            if path.startswith("/releases?"):
                return []
            if not calls:
                return None
            return {"tag_name": tag, "draft": False, "assets": metadata}

    result = publisher.publish(reads=Reads(), mutate=calls.append, repo="example/runtime", tag=tag,
                               expected_sha=sha, head_sha=sha, version=tag[1:], assets=assets)
    assert result == "verified-public"
    assert calls[0][-2:] == [str(archive), str(checksums)]


def test_quality_contract_workflow_enforces_both_om_and_lynx_openapi_checks():
    workflow = (ROOT / ".github/workflows/quality-contract.yml").read_text(encoding="utf-8")
    assert "python -m scripts.export_om_openapi --check" in workflow
    assert "python -m scripts.export_lynx_openapi --check" in workflow
    assert "tests/test_lynx_auth_boundary.py" in workflow
    assert "tests/test_release_package.py" in workflow


def test_config_example_has_non_secret_sqlite_and_lynx_sections():
    import yaml

    raw = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert parsed["storage"] == {"backend": "sqlite", "sqlite": {"path": ""}}
    assert parsed["notifications"] == {"feishu": {"enabled": False}}
    assert parsed["service"]["backup_quiesce"] == {"enabled": False}
    assert parsed["service"]["lynx_api"] == {
        "enabled": False,
        "bind_host": "",
        "bind_port": 8766,
        "allowed_cidrs": ["127.0.0.1/32", "::1/128", "100.64.0.0/10"],
    }
    assert "app_secret:" not in raw
    for forbidden_key in ("token", "secondary_token", "read_token", "read_secondary_token"):
        assert forbidden_key not in parsed["service"]["lynx_api"]


def test_archive_markdown_link_checker_catches_missing_second_hop(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "SKILL.md").write_text("[ops](docs/hop1.md)\n", encoding="utf-8")
    (tmp_path / "docs/hop1.md").write_text("[missing](hop2.md)\n", encoding="utf-8")
    with pytest.raises(AssertionError, match=r"hop2\.md"):
        _assert_archive_markdown_links_reachable(tmp_path, tmp_path / "SKILL.md")
