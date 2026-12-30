#!/usr/bin/env bash
set -uo pipefail

MODE="${1:-}"
MINO_BIN="${MINO_BIN:-/usr/local/bin/mino}"

if [[ "$MODE" != "morning" && "$MODE" != "evening" && "$MODE" != "morning-resume" && "$MODE" != "sqlite-backup" ]]; then
  echo "usage: $0 morning|evening|morning-resume|sqlite-backup" >&2
  exit 2
fi
if [[ ! -x "$MINO_BIN" ]]; then
  echo "mino launcher is not executable: $MINO_BIN" >&2
  exit 1
fi

if [[ "$MODE" == "sqlite-backup" ]]; then
  QUIESCE_MODE="${MINO_BACKUP_QUIESCE_MODE-online}"
  if [[ "$QUIESCE_MODE" != "online" && "$QUIESCE_MODE" != "maintenance" ]]; then
    echo "unsupported MINO_BACKUP_QUIESCE_MODE: $QUIESCE_MODE (expected online or maintenance)" >&2
    exit 2
  fi
  TIMEOUT="${MINO_BACKUP_TIMEOUT-30}"
  if [[ -z "$TIMEOUT" ]]; then
    echo "invalid MINO_BACKUP_TIMEOUT: must be a finite non-negative number" >&2
    exit 2
  fi
  BACKUP_ROOT="${MINO_BACKUP_DIR:-${MINO_DATA_DIR:-${HOME}/.mino/data}/backups}"
  STAMP="$(date -u +%Y%m%dT%H%M%SZ)-$$"
  OUT_DIR="${BACKUP_ROOT}/consistent-recovery-${STAMP}"
  exec "$MINO_BIN" admin storage backup \
    --mode consistent-recovery \
    --out "$OUT_DIR" \
    --quiesce-mode "$QUIESCE_MODE" \
    --timeout "$TIMEOUT" \
    --json
fi

scope_output=""
if ! scope_output="$("$MINO_BIN" admin config scheduled-scope --shell-kv)"; then
  echo "Failed to resolve scheduled account scope from configuration; aborting without writes" >&2
  exit 1
fi

NAV_ACCOUNTS=""
FUTU_ACCOUNTS=""
seen_nav=0
seen_futu=0

validate_account_csv() {
  local label="$1"
  local csv="$2"
  if [[ -z "$csv" ]]; then
    return 0
  fi
  if [[ "$csv" == ,* || "$csv" == *, || "$csv" == *,,* || "$csv" =~ [[:space:]] ]]; then
    echo "Invalid account list format in ${label}: ${csv}" >&2
    return 1
  fi
  local IFS=','
  local -a items=()
  read -r -a items <<< "$csv"
  local acct
  for acct in "${items[@]}"; do
    if [[ ! "$acct" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]]; then
      echo "Invalid account identifier in ${label}: ${acct}" >&2
      return 1
    fi
  done
  return 0
}

while IFS= read -r line || [[ -n "$line" ]]; do
  [[ -z "$line" ]] && continue
  case "$line" in
    NAV_ACCOUNTS=*)
      if [[ "$seen_nav" -ne 0 ]]; then
        echo "Duplicate NAV_ACCOUNTS in scheduled-scope output; aborting without writes" >&2
        exit 1
      fi
      NAV_ACCOUNTS="${line#NAV_ACCOUNTS=}"
      seen_nav=1
      ;;
    FUTU_ACCOUNTS=*)
      if [[ "$seen_futu" -ne 0 ]]; then
        echo "Duplicate FUTU_ACCOUNTS in scheduled-scope output; aborting without writes" >&2
        exit 1
      fi
      FUTU_ACCOUNTS="${line#FUTU_ACCOUNTS=}"
      seen_futu=1
      ;;
    NAV_CONFIGURED=true|NAV_CONFIGURED=false|FUTU_CONFIGURED=true|FUTU_CONFIGURED=false)
      ;;
    *)
      echo "Unexpected output from scheduled-scope; aborting without writes" >&2
      exit 1
      ;;
  esac
done <<< "$scope_output"

if [[ "$seen_nav" -ne 1 || "$seen_futu" -ne 1 ]]; then
  echo "Incomplete output from scheduled-scope; aborting without writes" >&2
  exit 1
fi

if ! validate_account_csv "NAV_ACCOUNTS" "$NAV_ACCOUNTS" || ! validate_account_csv "FUTU_ACCOUNTS" "$FUTU_ACCOUNTS"; then
  exit 1
fi

if [[ "$MODE" == "morning-resume" ]]; then
  if [[ -z "$NAV_ACCOUNTS" ]]; then
    echo "nav.accounts is not explicitly configured; morning-resume aborted without writes" >&2
    exit 1
  fi
  export MINO_SCHEDULED_MORNING=1
  exec "$MINO_BIN" admin job daily-job --accounts "$NAV_ACCOUNTS" --write --confirm --json --no-service
fi

if [[ "$MODE" == "morning" ]]; then
  if [[ -z "$NAV_ACCOUNTS" ]]; then
    echo "nav.accounts is not explicitly configured; morning job aborted before Futu sync or NAV writes" >&2
    exit 1
  fi
  failed_futu=""
  if [[ -n "$FUTU_ACCOUNTS" ]]; then
    IFS=',' read -r -a futu_list <<< "$FUTU_ACCOUNTS"
    for acct in "${futu_list[@]}"; do
      if ! "$MINO_BIN" admin audit futu sync --account "$acct" --write --confirm --json --no-service; then
        echo "Futu holdings sync failed for account $acct; continuing isolated NAV accounts" >&2
        if [[ -z "$failed_futu" ]]; then
          failed_futu="$acct"
        else
          failed_futu="${failed_futu},${acct}"
        fi
      fi
    done
  fi
  export MINO_SCHEDULED_MORNING=1
  if [[ -n "$failed_futu" ]]; then
    export MINO_FAILED_FUTU_ACCOUNTS="$failed_futu"
  else
    unset MINO_FAILED_FUTU_ACCOUNTS || true
  fi
  nav_rc=0
  "$MINO_BIN" admin job daily-job --accounts "$NAV_ACCOUNTS" --write --confirm --json --no-service || nav_rc=$?
  if [[ "$nav_rc" -ne 0 ]]; then
    exit "$nav_rc"
  fi
  if [[ -n "$failed_futu" ]]; then
    exit 1
  fi
  exit 0
fi

if [[ "$MODE" == "evening" ]]; then
  if [[ -z "$FUTU_ACCOUNTS" ]]; then
    if [[ -z "$NAV_ACCOUNTS" ]]; then
      echo "Neither futu.profiles nor nav.accounts is configured; evening sync aborted without writes" >&2
      exit 1
    fi
    echo "No futu.profiles configured (manual-only accounts); skipping evening Futu sync without writes" >&2
    exit 0
  fi
  sync_failed=0
  IFS=',' read -r -a futu_list <<< "$FUTU_ACCOUNTS"
  for acct in "${futu_list[@]}"; do
    "$MINO_BIN" admin audit futu sync --account "$acct" --write --confirm --json --no-service || sync_failed=1
  done
  if [[ "$sync_failed" -ne 0 ]]; then
    echo "Futu holdings sync failed" >&2
    exit 1
  fi
  exit 0
fi
