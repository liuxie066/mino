"""Build the runtime archive from a committed tree using .gitattributes."""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def build(root: Path, output_dir: Path, *, ref: str = "HEAD") -> tuple[Path, Path]:
    version = subprocess.check_output(
        ["git", "show", f"{ref}:VERSION"], cwd=root, text=True,
    ).strip()
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version):
        raise ValueError("invalid release version")
    output_dir.mkdir(parents=True, exist_ok=True)
    archive = output_dir.resolve() / f"mino-{version}.tar.gz"
    prefix = f"mino-{version}/"
    subprocess.run(
        ["git", "archive", "--format=tar.gz", f"--prefix={prefix}",
         f"--output={archive}", ref], cwd=root, check=True,
    )
    with tarfile.open(archive) as source:
        paths = {member.name.removeprefix(prefix) for member in source if member.isfile()}
    required = {
        "mino", "VERSION", "LICENSE", "requirements.txt", "config.example.yaml", "SKILL.md",
        "scripts/install.sh", "scripts/prepare_release.sh", "scripts/mino.py", "scripts/serve.py",
        "scripts/serve_web.py",
        "scripts/install_linux.py", "scripts/install_macos.py",
        "scripts/mino_scheduled_job.sh", "scripts/macos_preflight.sh",
        "scripts/publish_daily_report.py", "scripts/generate_daily_report_html.py",
        "src/cli/main.py", "src/maintenance/legacy_migration.py",
        "src/service/http.py", "src/service/lynx_http.py", "src/service/auth.py",
        "src/web/__init__.py", "src/web/app.py", "src/web/auth.py",
        "src/web/config.py", "src/web/network.py",
        "src/web/repository.py", "src/web/schemas.py", "src/domain/quality_artifact.py",
        "src/web/templates/base.html", "src/web/templates/login.html",
        "src/web/templates/index.html",
        "src/web/static/theme.css", "src/web/static/site.css",
        "src/web/static/mino-icons-b.css",
        "src/web/templates/icons.html",
        "src/web/static/site.js", "src/web/static/favicon.svg",
        "src/web/static/media/shore.mp4",
        "src/web/static/media/shore-poster.jpg",
        "src/web/static/media/LICENSE_SOURCE.md",
        "src/storage/sqlite/storage.py", "src/storage/sqlite/backup.py",
        "docs/schema.md",
        "contracts/quality-monitoring/quality_status.v1.schema.json",
    }
    forbidden = {
        "pm", "scripts/pm.py", "scripts/portfolio_scheduled_job.sh",
        "AGENTS.md", "LESSONS.md", "scripts/publish_release.py",
        "scripts/build_release_package.py", "scripts/export_om_openapi.py",
        "scripts/export_lynx_openapi.py",
        "scripts/migrate_feishu_to_sqlite.py",
        "src/maintenance/sqlite_migration.py",
        "src/maintenance/parity_nav_nulls.py",
        "scripts/om_api_contract_release.py", "scripts/generate_feishu_schema_docs.py",
    }
    development_prefixes = ("tests/", "docs/gateflow/", "docs/reviews/", "decisions/", ".")
    if not required <= paths or forbidden & paths or any(
        path.startswith(development_prefixes) for path in paths
    ):
        raise ValueError("runtime archive contains development files or lacks required resources")
    checksums = output_dir.resolve() / "SHA256SUMS"
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    checksums.write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    return archive, checksums


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    for path in build(ROOT, args.output_dir):
        print(path)


if __name__ == "__main__":
    main()
