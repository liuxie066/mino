#!/usr/bin/env bash
set -euo pipefail

# Mino cross-platform (macOS + Linux) program-only installer & shared release-preparation library.
# - Directly executed: installs a verified official Mino Release into ~/.mino/current (or --dir)
#   and stops after dependency + CLI (--version, --schema) verification.
# - Sourced by scripts/prepare_release.sh: provides the single shared program preparation functions.
# - Never writes config.yaml, initializes ledgers/auth, registers system services, or starts daemons.

MINO_INSTALL_SOURCED=0
if [[ -n "${BASH_SOURCE[0]:-}" && "${BASH_SOURCE[0]}" != "$0" ]]; then
  MINO_INSTALL_SOURCED=1
fi

MINO_PREP_COMPLETED_STEPS=()
MINO_PREP_CURRENT_STEP=""
MINO_PREP_JSON=false
MINO_PREP_APP_DIR=""
MINO_PREP_REF=""
MINO_PREP_PYTHON=""
MINO_PREP_OS=""
MINO_PREP_RELEASE_TMP=""
MINO_PREP_ARCHIVE_URL=""
MINO_PREP_CHECKSUM_URL=""
MINO_PREP_ARCHIVE_NAME=""
MINO_PREP_RESOLVED_TAG=""
MINO_PREP_RESOLVED_VERSION=""
MINO_PREP_PACKAGE_SHA256=""

mino_log() {
  if [[ "$MINO_PREP_JSON" != true ]]; then
    printf '==> %s\n' "$*"
  fi
}

mino_err() {
  printf 'ERROR: %s\n' "$*" >&2
}

mino_step_start() {
  MINO_PREP_CURRENT_STEP="$1"
}

mino_step_done() {
  MINO_PREP_COMPLETED_STEPS+=("$1")
  MINO_PREP_CURRENT_STEP=""
}

mino_cleanup_tmp() {
  if [[ -n "${MINO_PREP_RELEASE_TMP:-}" && -d "$MINO_PREP_RELEASE_TMP" ]]; then
    rm -rf "$MINO_PREP_RELEASE_TMP"
  fi
}

mino_emit_failure() {
  local code="$1"
  local message="$2"
  local hint="${3:-}"
  local exit_code="${4:-1}"
  local completed_csv=""
  if [[ ${#MINO_PREP_COMPLETED_STEPS[@]} -gt 0 ]]; then
    local IFS=","
    completed_csv="${MINO_PREP_COMPLETED_STEPS[*]}"
  fi
  if [[ "$MINO_PREP_JSON" == true ]]; then
    local py_cmd="${MINO_PREP_PYTHON:-}"
    if [[ -z "$py_cmd" ]]; then
      if command -v python3 >/dev/null 2>&1; then
        py_cmd="python3"
      fi
    fi
    if [[ -n "$py_cmd" ]]; then
      "$py_cmd" -I - "$code" "$message" "$hint" "$MINO_PREP_CURRENT_STEP" "$completed_csv" "$MINO_PREP_APP_DIR" "$MINO_PREP_REF" "$MINO_PREP_OS" <<'PY'
import json
import sys

code, message, hint, failed_step, completed_csv, app_dir, ref, os_name = sys.argv[1:]
completed = [item for item in completed_csv.split(",") if item]
payload = {
    "success": False,
    "error_code": code,
    "message": message,
    "hint": hint or None,
    "failed_step": failed_step or None,
    "completed_steps": completed,
    "app_dir": app_dir or None,
    "ref": ref or None,
    "os": os_name or None,
    "partial_files_preserved": True,
}
print(json.dumps(payload, ensure_ascii=False, indent=2))
PY
    else
      printf '{"success":false,"error_code":"%s","message":"%s"}\n' "$code" "${message//\"/\'}"
    fi
  else
    mino_err "[$code] $message"
    if [[ -n "$MINO_PREP_CURRENT_STEP" ]]; then
      printf '  failed_step: %s\n' "$MINO_PREP_CURRENT_STEP" >&2
    fi
    if [[ -n "$completed_csv" ]]; then
      printf '  completed_steps: %s\n' "$completed_csv" >&2
    fi
    if [[ -n "$MINO_PREP_APP_DIR" ]]; then
      printf '  app_dir: %s\n' "$MINO_PREP_APP_DIR" >&2
    fi
    if [[ -n "$hint" ]]; then
      printf '  next: %s\n' "$hint" >&2
    fi
  fi
  exit "$exit_code"
}

mino_check_os() {
  mino_step_start "check_os"
  local raw_os
  raw_os="$(uname -s 2>/dev/null || printf 'unknown')"
  case "$raw_os" in
    Darwin)
      MINO_PREP_OS="macos"
      ;;
    Linux)
      MINO_PREP_OS="linux"
      ;;
    *)
      mino_emit_failure \
        "UNSUPPORTED_PLATFORM" \
        "Unsupported operating system: ${raw_os}. Mino V1 program installation only supports macOS (Darwin) and Linux." \
        "Run on macOS or Linux. Windows native installation is not supported in V1." \
        1
      ;;
  esac
  mino_step_done "check_os"
}

mino_python_guidance() {
  local os_kind="$1"
  if [[ "$os_kind" == "macos" ]]; then
    printf 'Install Python 3.12+ (for example: brew install python@3.12), verify with `python3.12 --version && python3.12 -m venv --help`, then re-run `scripts/install.sh`.'
  else
    printf 'Install Python 3.12+ and venv support (for example on Debian/Ubuntu: sudo apt-get install python3.12 python3.12-venv), verify with `python3.12 --version && python3.12 -m venv --help`, then re-run `scripts/install.sh`.'
  fi
}

mino_probe_python() {
  local candidate="$1"
  local resolved=""
  if [[ "$candidate" == */* ]]; then
    [[ -x "$candidate" ]] || return 1
    resolved="$candidate"
  else
    resolved="$(command -v "$candidate" 2>/dev/null || true)"
    [[ -n "$resolved" ]] || return 1
  fi
  "$resolved" -I - <<'PY' >/dev/null 2>&1
import sys
if sys.version_info < (3, 12):
    raise SystemExit(3)
import venv  # noqa: F401
import ensurepip
if not ensurepip.version():
    raise SystemExit(4)
PY
}

mino_resolve_python() {
  local explicit_py="${1:-}"
  mino_step_start "check_python"
  local guidance
  guidance="$(mino_python_guidance "$MINO_PREP_OS")"

  if [[ -n "$explicit_py" ]]; then
    local resolved=""
    if [[ "$explicit_py" == */* ]]; then
      if [[ ! -x "$explicit_py" ]]; then
        mino_emit_failure "PYTHON_UNAVAILABLE" "Specified Python executable is not available or not executable: $explicit_py" "$guidance" 1
      fi
      resolved="$explicit_py"
    else
      resolved="$(command -v "$explicit_py" 2>/dev/null || true)"
      if [[ -z "$resolved" ]]; then
        mino_emit_failure "PYTHON_UNAVAILABLE" "Specified Python command was not found on PATH: $explicit_py" "$guidance" 1
      fi
    fi
    if ! mino_probe_python "$resolved"; then
      mino_emit_failure "PYTHON_VERSION_OR_VENV_UNSUPPORTED" "Python executable '$resolved' does not meet Python >= 3.12 with working venv/ensurepip support." "$guidance" 1
    fi
    MINO_PREP_PYTHON="$resolved"
    mino_step_done "check_python"
    return
  fi

  local candidate=""
  for candidate in python3.12 python3; do
    if mino_probe_python "$candidate"; then
      MINO_PREP_PYTHON="$(command -v "$candidate")"
      mino_step_done "check_python"
      return
    fi
  done

  mino_emit_failure "PYTHON_UNAVAILABLE" "Python >= 3.12 with working venv/ensurepip support was not found." "$guidance" 1
}

mino_inspect_target_dir() {
  local target="$1"
  mino_step_start "check_existing_installation"

  if [[ -z "$target" ]]; then
    mino_emit_failure "INVALID_TARGET_DIR" "Target installation directory must not be empty." "Pass --dir <path> or use default ~/.mino/current." 2
  fi

  if [[ -L "$target" ]]; then
    local link_dest
    link_dest="$(readlink "$target" 2>/dev/null || printf 'unknown')"
    mino_emit_failure \
      "EXISTING_INSTALLATION_SYMLINK" \
      "Target path '$target' already exists as a symlink (-> $link_dest). Stopping without modifying, repairing, or deleting it." \
      "Inspect the existing installation or choose a new unused --dir." \
      1
  fi

  if [[ -e "$target" ]]; then
    if [[ ! -d "$target" ]]; then
      mino_emit_failure \
        "EXISTING_NON_DIRECTORY" \
        "Target path '$target' already exists and is not a directory. Stopping without overwriting or deleting it." \
        "Inspect the existing path or choose a new unused --dir." \
        1
    fi

    if [[ -e "$target/.git" ]]; then
      mino_emit_failure \
        "EXISTING_GIT_CHECKOUT" \
        "Target directory '$target' is an existing Git source checkout. Fresh release installation refuses to overwrite or convert it." \
        "Use a separate unused release directory via --dir." \
        1
    fi

    if [[ -f "$target/VERSION" ]]; then
      local found_ver=""
      local ver_readable=true
      if [[ ! -r "$target/VERSION" ]]; then
        ver_readable=false
      else
        found_ver="$(head -n 1 "$target/VERSION" 2>/dev/null | tr -d '\r\n' || true)"
      fi
      local receipt_state="absent"
      if [[ -e "$target/.mino-prepared-release.json" ]]; then
        if "$MINO_PREP_PYTHON" -I - "$target/.mino-prepared-release.json" >/dev/null 2>&1 <<'PY'
import json
import sys
from pathlib import Path

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if not isinstance(payload, dict) or payload.get("status") != "prepared":
    raise SystemExit(1)
PY
        then
          receipt_state="prepared"
        else
          receipt_state="incomplete"
        fi
      fi
      if [[ "$ver_readable" == true && "$found_ver" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ && -x "$target/mino" && -x "$target/.venv/bin/python" && "$receipt_state" != "incomplete" ]]; then
        mino_emit_failure \
          "EXISTING_INSTALLATION_FOUND" \
          "Existing Mino installation detected at '$target' (version $found_ver). Stopping fresh install without upgrading, overwriting, or deleting." \
          "Reuse '$target/mino', or use scripts/prepare_release.sh for upgrades into a new directory." \
          1
      fi
      mino_emit_failure \
        "PARTIAL_OR_BROKEN_INSTALLATION" \
        "Target directory '$target' appears to be a partial or broken installation (VERSION='${found_ver:-unreadable}', receipt_state=${receipt_state}, mino_present=$([[ -x "$target/mino" ]] && echo yes || echo no), venv_present=$([[ -x "$target/.venv/bin/python" ]] && echo yes || echo no)). Stopping without auto-repairing, overwriting, or deleting." \
        "Inspect the existing files manually or specify an unused --dir." \
        1
    fi

    mino_emit_failure \
      "PARTIAL_OR_EXISTING_DIRECTORY" \
      "Target directory '$target' already exists without a valid VERSION file. Stopping without overwriting or deleting." \
      "Inspect the directory manually or choose an unused --dir." \
      1
  fi

  local parent_dir
  parent_dir="$(dirname "$target")"
  local probe_dir="$parent_dir"
  while [[ ! -e "$probe_dir" && "$probe_dir" != "/" && "$probe_dir" != "." ]]; do
    probe_dir="$(dirname "$probe_dir")"
  done
  if [[ ! -d "$probe_dir" || ! -w "$probe_dir" ]]; then
    mino_emit_failure \
      "TARGET_PARENT_NOT_WRITABLE" \
      "Cannot create target directory '$target': parent '$probe_dir' is missing or not writable by current user ($(id -un))." \
      "Check directory permissions or specify a writable --dir." \
      1
  fi

  mino_step_done "check_existing_installation"
}

mino_resolve_and_verify_release() {
  local repo_url="$1"
  local requested_ref="$2"
  mino_step_start "resolve_release"

  if ! command -v curl >/dev/null 2>&1; then
    mino_emit_failure "MISSING_CURL" "Required command 'curl' is missing." "Install curl and re-run." 1
  fi

  if [[ "$requested_ref" != "latest" ]]; then
    if [[ ! "$requested_ref" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
      mino_emit_failure \
        "INVALID_RELEASE_TAG" \
        "Release installation only accepts official stable release tags vX.Y.Z (got '$requested_ref'). Branches, commits, and prerelease tags are rejected." \
        "Omit --ref for the latest official Release, or specify an official tag such as --ref v0.2.48." \
        1
    fi
  fi

  local api_base="${MINO_RELEASE_API_URL:-}"
  if [[ -z "$api_base" ]]; then
    local slug
    slug="$("$MINO_PREP_PYTHON" -I - "$repo_url" <<'PY'
import re
import sys
url = sys.argv[1].strip().rstrip("/")
if url.endswith(".git"):
    url = url[:-4]
m = re.match(r"^https?://github\.com/([^/]+/[^/]+)$", url)
if not m:
    raise SystemExit(1)
print(m.group(1))
PY
)" || mino_emit_failure \
      "INVALID_REPO_URL" \
      "Cannot derive GitHub repository slug from '$repo_url'." \
      "Use a standard GitHub HTTPS repository URL or set MINO_RELEASE_API_URL." \
      1
    api_base="https://api.github.com/repos/${slug}/releases"
  fi
  api_base="${api_base%/}"

  local api_url
  if [[ "$requested_ref" == "latest" ]]; then
    api_url="${api_base}/latest"
  else
    api_url="${api_base}/tags/${requested_ref}"
  fi

  MINO_PREP_RELEASE_TMP="$(mktemp -d)"
  trap mino_cleanup_tmp EXIT

  local release_json="$MINO_PREP_RELEASE_TMP/release.json"
  local curl_err="$MINO_PREP_RELEASE_TMP/curl_api.err"
  if ! curl -fsSL -H "Accept: application/vnd.github+json" -H "User-Agent: mino-installer" "$api_url" -o "$release_json" 2>"$curl_err"; then
    local detail
    detail="$(tr '\n' ' ' < "$curl_err" | cut -c1-300)"
    mino_emit_failure \
      "RELEASE_METADATA_UNAVAILABLE" \
      "Unable to verify official Release metadata for ref '$requested_ref' from '$api_url' (${detail:-request failed}). Will not fall back to another version or branch source." \
      "Check network connectivity and confirm the requested official Release exists." \
      1
  fi

  local parsed_file="$MINO_PREP_RELEASE_TMP/release_parsed.txt"
  local parse_err="$MINO_PREP_RELEASE_TMP/parse.err"
  if ! "$MINO_PREP_PYTHON" -I - "$release_json" "$requested_ref" "$parsed_file" 2>"$parse_err" <<'PY'
import json
import re
import sys
from pathlib import Path

json_path, requested_ref, out_path = sys.argv[1:]
try:
    payload = json.loads(Path(json_path).read_text(encoding="utf-8"))
except Exception as exc:
    raise SystemExit(f"Release metadata is not valid JSON: {exc}")

if not isinstance(payload, dict):
    raise SystemExit("Release metadata must be a JSON object")

if payload.get("draft") is not False:
    raise SystemExit("Release is a draft or draft status is unverified; drafts are rejected")
if payload.get("prerelease") is not False:
    raise SystemExit("Release is a prerelease or prerelease status is unverified; prereleases are rejected")

tag = payload.get("tag_name")
if not isinstance(tag, str) or not re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag):
    raise SystemExit(f"Release tag_name is not an official stable vX.Y.Z tag: {tag!r}")
if requested_ref != "latest" and tag != requested_ref:
    raise SystemExit(f"Release tag mismatch: requested {requested_ref}, got {tag}")

version = tag[1:]
archive_name = f"mino-{version}.tar.gz"
assets = payload.get("assets")
if not isinstance(assets, list):
    raise SystemExit("Release metadata missing assets list")

by_name = {}
for item in assets:
    if isinstance(item, dict):
        name = item.get("name")
        url = item.get("browser_download_url")
        if isinstance(name, str) and isinstance(url, str) and url:
            by_name[name] = url

if archive_name not in by_name:
    raise SystemExit(f"Release {tag} is missing required runtime archive asset {archive_name}")
if "SHA256SUMS" not in by_name:
    raise SystemExit(f"Release {tag} is missing required SHA256SUMS asset")

Path(out_path).write_text(
    "\n".join([tag, version, archive_name, by_name[archive_name], by_name["SHA256SUMS"]]) + "\n",
    encoding="utf-8",
)
PY
  then
    local reason
    reason="$(tr '\n' ' ' < "$parse_err" | cut -c1-400)"
    mino_emit_failure \
      "RELEASE_NOT_OFFICIAL" \
      "Release verification failed for '$requested_ref': ${reason:-invalid release metadata}." \
      "Select an official published Release (non-draft, non-prerelease) with runtime tarball and SHA256SUMS." \
      1
  fi

  {
    IFS= read -r MINO_PREP_RESOLVED_TAG
    IFS= read -r MINO_PREP_RESOLVED_VERSION
    IFS= read -r MINO_PREP_ARCHIVE_NAME
    IFS= read -r MINO_PREP_ARCHIVE_URL
    IFS= read -r MINO_PREP_CHECKSUM_URL
  } < "$parsed_file"

  mino_step_done "resolve_release"
}

mino_download_and_extract_release() {
  local target_dir="$1"
  mino_step_start "download_and_verify_package"
  mino_log "Downloading official release ${MINO_PREP_RESOLVED_TAG}"

  local archive_path="$MINO_PREP_RELEASE_TMP/$MINO_PREP_ARCHIVE_NAME"
  local checksums_path="$MINO_PREP_RELEASE_TMP/SHA256SUMS"
  local curl_err="$MINO_PREP_RELEASE_TMP/curl_dl.err"

  if ! curl -fsSL "$MINO_PREP_ARCHIVE_URL" -o "$archive_path" 2>"$curl_err"; then
    local detail
    detail="$(tr '\n' ' ' < "$curl_err" | cut -c1-300)"
    mino_emit_failure "PACKAGE_DOWNLOAD_FAILED" "Failed to download ${MINO_PREP_ARCHIVE_NAME}: ${detail:-curl error}" "Check network access and re-run." 1
  fi

  if ! curl -fsSL "$MINO_PREP_CHECKSUM_URL" -o "$checksums_path" 2>"$curl_err"; then
    local detail
    detail="$(tr '\n' ' ' < "$curl_err" | cut -c1-300)"
    mino_emit_failure "CHECKSUM_DOWNLOAD_FAILED" "Failed to download SHA256SUMS: ${detail:-curl error}" "Check network access and re-run." 1
  fi

  local extract_err="$MINO_PREP_RELEASE_TMP/extract.err"
  local sha_out="$MINO_PREP_RELEASE_TMP/package.sha256"
  if ! "$MINO_PREP_PYTHON" -I - "$MINO_PREP_RELEASE_TMP" "$MINO_PREP_ARCHIVE_NAME" "$target_dir" "$MINO_PREP_RESOLVED_VERSION" "$sha_out" 2>"$extract_err" <<'PY'
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile

staging, name, destination, version, sha_out = sys.argv[1:]
staging = Path(staging)
dest = Path(destination)
archive = staging / name

checksums_text = (staging / "SHA256SUMS").read_text(encoding="utf-8")
expected = None
for line in checksums_text.splitlines():
    parts = line.split()
    if len(parts) == 2 and parts[1] == name:
        expected = parts[0].lower()
        break

if not expected or not re.fullmatch(r"[0-9a-f]{64}", expected):
    raise SystemExit(f"SHA256SUMS does not contain a valid SHA-256 entry for {name}")

actual = hashlib.sha256(archive.read_bytes()).hexdigest()
if expected != actual:
    raise SystemExit(f"Runtime release checksum mismatch for {name}")

unpacked = staging / "unpacked"
unpacked.mkdir(parents=True, exist_ok=True)
with tarfile.open(archive, "r:gz") as source:
    members = source.getmembers()
    for member in members:
        if member.issym() or member.islnk():
            raise SystemExit(f"Runtime archive link members are not supported: {member.name}")
        if member.isdev() or member.isfifo():
            raise SystemExit(f"Runtime archive special file members are not supported: {member.name}")
        member_path = Path(member.name)
        if member_path.is_absolute() or ".." in member_path.parts:
            raise SystemExit(f"Runtime archive contains unsafe path: {member.name}")
    source.extractall(unpacked, filter="data")

root = unpacked / f"mino-{version}"
if root.is_symlink():
    raise SystemExit(f"Runtime archive root must not be a symlink: mino-{version}")
if not root.is_dir():
    raise SystemExit(f"Runtime archive does not contain expected root directory mino-{version}")
version_file = root / "VERSION"
if not version_file.is_file() or version_file.read_text(encoding="utf-8").strip() != version:
    raise SystemExit("Runtime release VERSION file mismatch")

files = {}
for path in sorted(root.rglob("*")):
    if path.is_symlink():
        raise SystemExit(f"Runtime package source links are not supported: {path.relative_to(root)}")
    if path.is_file():
        files[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()

if os.path.lexists(dest):
    raise SystemExit(f"Target directory appeared before extraction: {dest}")

dest.parent.mkdir(parents=True, exist_ok=True)
shutil.copytree(root, dest, symlinks=False, dirs_exist_ok=False)

receipt = {
    "schema": "mino_prepared_release.v1",
    "status": "source_verified",
    "version": version,
    "package_sha256": expected,
    "files": files,
}
(dest / ".mino-prepared-release.json").write_text(
    json.dumps(receipt, sort_keys=True, indent=2),
    encoding="utf-8",
)
Path(sha_out).write_text(expected + "\n", encoding="utf-8")
PY
  then
    local reason
    reason="$(tr '\n' ' ' < "$extract_err" | cut -c1-400)"
    mino_emit_failure \
      "PACKAGE_VERIFICATION_FAILED" \
      "Package verification or extraction failed: ${reason:-unknown error}" \
      "Verify the release archive and SHA256SUMS; any partially written target files were preserved for inspection." \
      1
  fi

  MINO_PREP_PACKAGE_SHA256="$(tr -d '\r\n' < "$sha_out")"
  mino_step_done "download_and_verify_package"
}

mino_prepare_venv_and_deps() {
  local target_dir="$1"
  local pip_index_url="${2:-}"
  local wheel_dir="${3:-}"
  local extra_requirements="${4:-}"
  mino_step_start "prepare_venv_and_dependencies"
  mino_log "Creating virtual environment and installing dependencies"

  local venv_err="$MINO_PREP_RELEASE_TMP/venv.err"
  if ! "$MINO_PREP_PYTHON" -I -m venv "$target_dir/.venv" 2>"$venv_err"; then
    local detail
    detail="$(tr '\n' ' ' < "$venv_err" | cut -c1-400)"
    mino_emit_failure \
      "VENV_CREATION_FAILED" \
      "Failed to create virtual environment at '$target_dir/.venv': ${detail:-venv error}" \
      "Inspect '$target_dir' and ensure Python venv/ensurepip components are installed." \
      1
  fi

  local req_args=(-r "$target_dir/requirements.txt")
  if [[ -n "$extra_requirements" ]]; then
    req_args+=(-r "$extra_requirements")
  fi

  local pip_err="$MINO_PREP_RELEASE_TMP/pip.err"
  if [[ -n "$wheel_dir" ]]; then
    if ! PIP_CONFIG_FILE=/dev/null "$target_dir/.venv/bin/python" -I -m pip \
      --isolated --disable-pip-version-check install --no-index --only-binary=:all: \
      --find-links "$wheel_dir" "${req_args[@]}" >/dev/null 2>"$pip_err"; then
      local detail
      detail="$(tr '\n' ' ' < "$pip_err" | cut -c1-400)"
      mino_emit_failure \
        "OFFLINE_DEPENDENCY_INSTALL_FAILED" \
        "Offline wheel installation failed using '$wheel_dir': ${detail:-pip error}" \
        "Ensure all binary wheels for requirements.txt (and any --extra-requirements) exist in '$wheel_dir'; partial directory '$target_dir' was preserved." \
        1
    fi
  else
    local pip_cmd=("$target_dir/.venv/bin/python" -I -m pip --disable-pip-version-check install "${req_args[@]}")
    if [[ -n "$pip_index_url" ]]; then
      pip_cmd+=(-i "$pip_index_url")
    fi
    if ! "${pip_cmd[@]}" >/dev/null 2>"$pip_err"; then
      local detail
      detail="$(tr '\n' ' ' < "$pip_err" | cut -c1-400)"
      mino_emit_failure \
        "DEPENDENCY_INSTALL_FAILED" \
        "Dependency installation failed: ${detail:-pip error}" \
        "Check network/pip index or missing system build tools; partial directory '$target_dir' was preserved." \
        1
    fi
  fi

  if ! PIP_CONFIG_FILE=/dev/null "$target_dir/.venv/bin/python" -I -m pip --isolated --disable-pip-version-check check >/dev/null 2>"$pip_err"; then
    local detail
    detail="$(tr '\n' ' ' < "$pip_err" | cut -c1-400)"
    mino_emit_failure \
      "PIP_CHECK_FAILED" \
      "Dependency consistency check (pip check) failed: ${detail:-pip check error}" \
      "Inspect dependency versions in '$target_dir/.venv'; partial directory was preserved." \
      1
  fi

  mino_step_done "prepare_venv_and_dependencies"
}

mino_verify_cli_and_finalize() {
  local target_dir="$1"
  local expected_version="$2"
  mino_step_start "verify_cli_and_finalize"
  mino_log "Verifying Mino CLI (--version and --schema)"

  local version_out="$MINO_PREP_RELEASE_TMP/cli_version.out"
  local version_err="$MINO_PREP_RELEASE_TMP/cli_version.err"
  if ! (cd "$target_dir" && MINO_REQUIRE_VENV=1 ./mino --version >"$version_out" 2>"$version_err"); then
    local detail
    detail="$(tr '\n' ' ' < "$version_err" | cut -c1-400)"
    mino_emit_failure \
      "CLI_VERSION_CHECK_FAILED" \
      "Running './mino --version' failed in '$target_dir': ${detail:-non-zero exit}" \
      "Inspect '$target_dir' and '$target_dir/.venv'." \
      1
  fi

  local verify_err="$MINO_PREP_RELEASE_TMP/cli_verify.err"
  if ! "$target_dir/.venv/bin/python" -I - "$version_out" "$expected_version" 2>"$verify_err" <<'PY'
from pathlib import Path
import sys

out_path, expected = sys.argv[1:]
lines = [line.strip() for line in Path(out_path).read_text(encoding="utf-8").splitlines() if line.strip()]
if not lines:
    raise SystemExit("empty --version output")
first = lines[0]
tokens = first.split()
if len(tokens) == 1:
    actual = tokens[0]
elif len(tokens) >= 2 and tokens[0].lower() == "mino":
    actual = tokens[1]
else:
    raise SystemExit(f"unexpected --version format: {first!r}")
if actual != expected:
    raise SystemExit(f"CLI version mismatch: expected exact {expected!r}, got {actual!r}")
PY
  then
    local detail
    detail="$(tr '\n' ' ' < "$verify_err" | cut -c1-400)"
    mino_emit_failure \
      "CLI_VERSION_MISMATCH" \
      "CLI version verification failed: ${detail:-mismatch}" \
      "Inspect '$target_dir/VERSION' and '$target_dir/mino'." \
      1
  fi

  local schema_out="$MINO_PREP_RELEASE_TMP/cli_schema.out"
  local schema_err="$MINO_PREP_RELEASE_TMP/cli_schema.err"
  if ! (cd "$target_dir" && MINO_REQUIRE_VENV=1 ./mino --schema >"$schema_out" 2>"$schema_err"); then
    local detail
    detail="$(tr '\n' ' ' < "$schema_err" | cut -c1-400)"
    mino_emit_failure \
      "CLI_SCHEMA_CHECK_FAILED" \
      "Running './mino --schema' failed in '$target_dir': ${detail:-non-zero exit}" \
      "Inspect '$target_dir' and '$target_dir/.venv'." \
      1
  fi

  if ! "$target_dir/.venv/bin/python" -I - "$schema_out" 2>"$verify_err" <<'PY'
import json
from pathlib import Path
import sys

raw = Path(sys.argv[1]).read_text(encoding="utf-8")
payload = json.loads(raw)
if not isinstance(payload, dict):
    raise SystemExit("--schema output must be a JSON object")
if payload.get("cli") != "mino" or not isinstance(payload.get("resources"), dict) or not payload["resources"]:
    raise SystemExit("--schema output missing expected Mino CLI resources")
PY
  then
    local detail
    detail="$(tr '\n' ' ' < "$verify_err" | cut -c1-400)"
    mino_emit_failure \
      "CLI_SCHEMA_INVALID" \
      "CLI schema validation failed: ${detail:-invalid JSON}" \
      "Inspect '$target_dir/mino --schema'." \
      1
  fi

  if ! "$target_dir/.venv/bin/python" -I - "$target_dir" 2>"$verify_err" <<'PY'
import hashlib
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

root = Path(sys.argv[1]).resolve(strict=True)
receipt_path = root / ".mino-prepared-release.json"
payload = json.loads(receipt_path.read_text(encoding="utf-8"))
if payload.get("schema") != "mino_prepared_release.v1" or payload.get("status") != "source_verified":
    raise SystemExit("verified package preparation receipt is required")
files = payload.get("files")
if not isinstance(files, dict) or not files:
    raise SystemExit("release file manifest is invalid")
required = {"VERSION", "mino", "scripts/serve.py", "scripts/mino.py", "requirements.txt", "src/service/http.py"}
if not required <= files.keys():
    raise SystemExit("release lacks required Mino entry points")
for name, expected_sha in files.items():
    p = Path(name)
    if p.is_absolute() or ".." in p.parts or str(p) != name or name.startswith(".venv/"):
        raise SystemExit(f"unsafe release manifest path: {name}")
    target = root / p
    if target.is_symlink() or not target.is_file() or target.resolve() != target.absolute():
        raise SystemExit(f"unsafe release file: {name}")
    if hashlib.sha256(target.read_bytes()).hexdigest() != expected_sha:
        raise SystemExit(f"release source modified before finalization: {name}")
pyvenv_cfg = root / ".venv" / "pyvenv.cfg"
if not (root / ".venv" / "bin" / "python").is_file() or not pyvenv_cfg.is_file() or pyvenv_cfg.is_symlink():
    raise SystemExit("prepared virtual environment is incomplete")
payload["status"] = "prepared"
payload["venv_config_sha256"] = hashlib.sha256(pyvenv_cfg.read_bytes()).hexdigest()
tmp = receipt_path.with_name(receipt_path.name + "." + uuid4().hex)
with tmp.open("xb") as handle:
    handle.write(json.dumps(payload, sort_keys=True, indent=2).encode("utf-8"))
    handle.flush()
    os.fsync(handle.fileno())
os.replace(tmp, receipt_path)
PY
  then
    local detail
    detail="$(tr '\n' ' ' < "$verify_err" | cut -c1-400)"
    mino_emit_failure \
      "PREPARATION_RECEIPT_FAILED" \
      "Failed to finalize preparation receipt: ${detail:-receipt error}" \
      "Inspect '$target_dir/.mino-prepared-release.json'." \
      1
  fi

  mino_step_done "verify_cli_and_finalize"
}

mino_emit_success() {
  local mode="$1"
  local target_dir="$2"
  local run_user
  run_user="$(id -un)"
  local cli_path="$target_dir/mino"
  local skill_path="$target_dir/SKILL.md"
  local receipt_path="$target_dir/.mino-prepared-release.json"

  if [[ "$MINO_PREP_JSON" == true ]]; then
    "$target_dir/.venv/bin/python" -I - \
      "$mode" "$target_dir" "$cli_path" "$MINO_PREP_RESOLVED_VERSION" "$MINO_PREP_RESOLVED_TAG" \
      "$run_user" "$MINO_PREP_OS" "$MINO_PREP_PACKAGE_SHA256" "$skill_path" "$receipt_path" <<'PY'
import json
import sys

mode, app_dir, cli_path, version, tag, run_user, os_name, pkg_sha, skill_path, receipt_path = sys.argv[1:]
payload = {
    "success": True,
    "mode": mode,
    "os": os_name,
    "run_user": run_user,
    "app_dir": app_dir,
    "cli_path": cli_path,
    "version": version,
    "tag": tag,
    "skill_path": skill_path,
    "receipt_path": receipt_path,
    "verification": {
        "release_official": True,
        "package_sha256": pkg_sha,
        "pip_check": "ok",
        "cli_version": version,
        "cli_schema": "ok",
    },
}
print(json.dumps(payload, ensure_ascii=False, indent=2))
PY
  else
    cat <<EOF

Mino program installation verified ($mode):
  os:         $MINO_PREP_OS
  run_user:   $run_user
  version:    $MINO_PREP_RESOLVED_VERSION ($MINO_PREP_RESOLVED_TAG)
  app_dir:    $target_dir
  cli_path:   $cli_path
  skill_path: $skill_path
  receipt:    $receipt_path
  checks:     official release, SHA256SUMS, pip check, ./mino --version, ./mino --schema (all ok)

Next steps (each independent):
  - Initialize personal config & ledger: see $skill_path (config init -> config doctor -> storage init -> account create)
  - Managed Linux systemd deployment:    $target_dir/.venv/bin/python $target_dir/scripts/install_linux.py --json
  - Managed macOS launchd deployment:    $target_dir/.venv/bin/python $target_dir/scripts/install_macos.py --plan
  - Release upgrade preparation:         bash $target_dir/scripts/prepare_release.sh --help
EOF
  fi
}

mino_install_usage() {
  cat <<'USAGE'
Mino program installer (macOS & Linux)

Installs an official verified Mino Release into a fresh program directory,
creates an isolated .venv, installs requirements.txt, and verifies `pip check`,
`./mino --version`, and `./mino --schema`. Stops immediately after CLI verification.

Does NOT write config.yaml, initialize databases/auth, start services, or register
systemd/launchd units.

Usage:
  scripts/install.sh [options]

Options:
  --dir PATH              Program installation directory (default: ~/.mino/current).
  --ref TAG               Official stable Release tag vX.Y.Z (default: latest).
  --repo URL              GitHub repository URL (default: https://github.com/liuxie066/mino.git).
  --python PATH           Python >= 3.12 executable with venv support.
  --pip-index-url URL     Optional pip index URL.
  --json                  Output structured JSON handoff/error payload.
  -h, --help              Show this help.

Dedicated entrypoints for other tasks:
  - Linux systemd deployment:  scripts/install_linux.py
  - macOS launchd deployment:  scripts/install_macos.py
  - Upgrade release prep:      scripts/prepare_release.sh
  - Controlled Linux upgrade:  mino admin service upgrade
USAGE
}

mino_install_main() {
  unset PYTHONPATH
  unset PYTHONHOME

  local repo_url="${MINO_REPO_URL:-https://github.com/liuxie066/mino.git}"
  local ref="${MINO_REF:-latest}"
  local app_dir="${MINO_APP_DIR:-}"
  local python_bin="${PYTHON_BIN:-}"
  local pip_index_url="${PIP_INDEX_URL:-}"

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dir)
        [[ $# -ge 2 ]] || { mino_err "--dir requires a path"; exit 2; }
        app_dir="$2"; shift 2 ;;
      --ref)
        [[ $# -ge 2 ]] || { mino_err "--ref requires a release tag"; exit 2; }
        ref="$2"; shift 2 ;;
      --repo)
        [[ $# -ge 2 ]] || { mino_err "--repo requires a URL"; exit 2; }
        repo_url="$2"; shift 2 ;;
      --python)
        [[ $# -ge 2 ]] || { mino_err "--python requires a path"; exit 2; }
        python_bin="$2"; shift 2 ;;
      --pip-index-url)
        [[ $# -ge 2 ]] || { mino_err "--pip-index-url requires a URL"; exit 2; }
        pip_index_url="$2"; shift 2 ;;
      --json)
        MINO_PREP_JSON=true; shift ;;
      -h|--help)
        mino_install_usage; exit 0 ;;
      --apply|--enable-timer|--enable-web-service|--enable-api-service|--enable-quality-timer|--enable-holdings-event-listener|--overwrite-config|--config-dir|--data-dir|--reports-dir|--systemd-dir|--launcher|--run-user)
        mino_err "Retired deployment option '$1': scripts/install.sh only installs the Mino program now."
        printf 'For managed Linux systemd deployment use:  <app_dir>/.venv/bin/python <app_dir>/scripts/install_linux.py\n' >&2
        printf 'For managed macOS launchd deployment use:  <app_dir>/.venv/bin/python <app_dir>/scripts/install_macos.py\n' >&2
        exit 2 ;;
      --prepare-offline|--extra-requirements)
        mino_err "Retired upgrade-preparation option '$1': offline/upgrade release preparation moved to scripts/prepare_release.sh."
        printf 'Use: bash scripts/prepare_release.sh --ref vX.Y.Z --dir /abs/release/dir --wheel-dir /abs/wheels\n' >&2
        exit 2 ;;
      --source)
        mino_err "Retired option '--source': scripts/install.sh only installs official verified Releases."
        printf 'For development checkouts, clone the Git repository manually and create .venv.\n' >&2
        exit 2 ;;
      *)
        mino_err "Unknown option: $1"
        mino_install_usage >&2
        exit 2 ;;
    esac
  done

  if [[ -z "$app_dir" ]]; then
    app_dir="$HOME/.mino/current"
  fi
  if [[ "$app_dir" == "~"* ]]; then
    app_dir="${app_dir/#\~/$HOME}"
  fi

  MINO_PREP_APP_DIR="$app_dir"
  MINO_PREP_REF="$ref"

  mino_check_os
  mino_resolve_python "$python_bin"
  mino_inspect_target_dir "$app_dir"
  mino_resolve_and_verify_release "$repo_url" "$ref"
  mino_download_and_extract_release "$app_dir"
  mino_prepare_venv_and_deps "$app_dir" "$pip_index_url" "" ""
  mino_verify_cli_and_finalize "$app_dir" "$MINO_PREP_RESOLVED_VERSION"
  mino_emit_success "program_install" "$app_dir"
}

if [[ "$MINO_INSTALL_SOURCED" -eq 0 ]]; then
  mino_install_main "$@"
fi
