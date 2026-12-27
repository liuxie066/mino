#!/usr/bin/env bash
set -euo pipefail

# Mino independent release upgrade preparation entrypoint.
# Reuses the single shared program preparation functions from sibling scripts/install.sh.
# Prepares an explicit official Release tag into a new unused absolute directory
# (online or offline via --wheel-dir), verifies pip check + CLI (--version, --schema),
# and finalizes .mino-prepared-release.json (status=prepared).
# Never modifies config.yaml, ledgers, current symlinks, or system services.

unset PYTHONPATH
unset PYTHONHOME

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/install.sh
source "$SCRIPT_DIR/install.sh"

usage() {
  cat <<'USAGE'
Mino release upgrade preparation

Prepares an official verified Mino Release into a new unused absolute directory
for subsequent activation (for example via `mino admin service upgrade`).
Never writes config.yaml, databases, current symlinks, or systemd/launchd units.

Usage:
  scripts/prepare_release.sh --ref vX.Y.Z --dir /abs/unused/dir [options]

Options:
  --ref TAG                  Required official stable Release tag (vX.Y.Z).
  --dir PATH                 Required unused absolute target directory.
  --wheel-dir PATH           Offline wheel directory (uses --no-index --only-binary=:all:).
  --extra-requirements PATH  Optional additional requirements file (e.g. broker SDK pin).
  --repo URL                 GitHub repository URL (default: https://github.com/liuxie066/mino.git).
  --python PATH              Python >= 3.12 executable with venv support.
  --pip-index-url URL        Optional pip index URL (online mode only; conflicts with --wheel-dir).
  --json                     Output structured JSON payload.
  -h, --help                 Show this help.
USAGE
}

main() {
  local repo_url="${MINO_REPO_URL:-https://github.com/liuxie066/mino.git}"
  local ref=""
  local app_dir=""
  local wheel_dir=""
  local extra_requirements="${MINO_EXTRA_REQUIREMENTS:-}"
  local python_bin="${PYTHON_BIN:-}"
  local pip_index_url="${PIP_INDEX_URL:-}"

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --ref)
        [[ $# -ge 2 ]] || { mino_err "--ref requires a release tag"; exit 2; }
        ref="$2"; shift 2 ;;
      --dir)
        [[ $# -ge 2 ]] || { mino_err "--dir requires an absolute directory path"; exit 2; }
        app_dir="$2"; shift 2 ;;
      --wheel-dir)
        [[ $# -ge 2 ]] || { mino_err "--wheel-dir requires a wheel directory path"; exit 2; }
        wheel_dir="$2"; shift 2 ;;
      --extra-requirements)
        [[ $# -ge 2 ]] || { mino_err "--extra-requirements requires a file path"; exit 2; }
        extra_requirements="$2"; shift 2 ;;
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
        usage; exit 0 ;;
      *)
        mino_err "Unknown option: $1"
        usage >&2
        exit 2 ;;
    esac
  done

  if [[ ! "$ref" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
    mino_err "Release preparation requires an explicit official release tag --ref vX.Y.Z."
    exit 2
  fi
  if [[ -z "$app_dir" || "$app_dir" != /* ]]; then
    mino_err "Release preparation requires an unused absolute --dir path."
    exit 2
  fi
  if [[ -n "$wheel_dir" ]]; then
    if [[ "$wheel_dir" != /* || ! -d "$wheel_dir" ]]; then
      mino_err "--wheel-dir must be an existing absolute directory: $wheel_dir"
      exit 2
    fi
    if [[ -n "$pip_index_url" ]]; then
      mino_err "--pip-index-url cannot be combined with offline --wheel-dir."
      exit 2
    fi
  fi
  if [[ -n "$extra_requirements" && ! -f "$extra_requirements" ]]; then
    mino_err "--extra-requirements file not found: $extra_requirements"
    exit 2
  fi

  MINO_PREP_APP_DIR="$app_dir"
  MINO_PREP_REF="$ref"

  mino_check_os
  mino_resolve_python "$python_bin"
  mino_inspect_target_dir "$app_dir"
  mino_resolve_and_verify_release "$repo_url" "$ref"
  mino_download_and_extract_release "$app_dir"
  mino_prepare_venv_and_deps "$app_dir" "$pip_index_url" "$wheel_dir" "$extra_requirements"
  mino_verify_cli_and_finalize "$app_dir" "$MINO_PREP_RESOLVED_VERSION"
  mino_emit_success "release_prepare" "$app_dir"
}

main "$@"
