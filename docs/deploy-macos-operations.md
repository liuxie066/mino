# macOS LaunchAgent operations

The [macOS design](deploy-macos.md) owns the deployment decisions. This page is the implementation's command checklist. All jobs run only in the logged-in user's `gui/$UID` domain. Generating plists does not load them.

## Prepare and inspect

Install the verified official Release into `~/.mino/current` with the cross-platform program-only installer (`bash scripts/install.sh`, which checks Python 3.12+ and venv, verifies official Release status and `SHA256SUMS`, creates `.venv`, and checks `./mino --version` and `./mino --schema` — without registering any launchd job), or explicitly use a full Git checkout for development. Prepare a non-secret `~/.mino/config.yaml`, give the state and log directories mode `0700`, and give the config mode `0600`. Create `~/.mino/reports` and `~/Library/LaunchAgents` under the same user. Do not point a launchd job at a removable `/Volumes` checkout.

```bash
bash scripts/install.sh --dir "$HOME/.mino/current"
cd "$HOME/.mino/current"
.venv/bin/python -m pip install 'futu_api==10.6.6608'
.venv/bin/python -c 'import futu; print(futu.__version__)'
.venv/bin/python scripts/install_macos.py --plan
```

The package pin matches the SDK seen in the design investigation; verify compatibility with the target Mac and record the version in the deployment evidence. `requirements.txt` alone does not install it. An import in a global Python does not satisfy this gate.

The installer also requires an existing, user-owned login Keychain file. It pins that file in every plist. Create generic-password items in that **same** file with service `com.liuxie.mino` and accounts `mino-feishu-agent-app-secret`, `mino-feishu-listener-app-secret` (Feishu backend only), `mino-quality-read-token`, and—when enabling the optional Lynx API—`mino-lynx-api-token` (plus optional `mino-lynx-api-secondary-token`, `mino-lynx-api-read-token`, `mino-lynx-api-read-secondary-token`). Use `/usr/bin/security add-generic-password` interactively: put `-w` last so it prompts, and test the exact argument order with a disposable item first. Never put a secret in argv, an environment variable, a YAML file, a plist, or this runbook. Do not use `-A`. Grant access interactively to the intended executable, then prove noninteractive access from the LaunchAgent. This Keychain trust decision applies to the logged-in user and does not give Linux-style per-service isolation. `install_macos.py` fails closed if plaintext Feishu secrets or any Lynx token key (`token`, `secondary_token`, `read_token`, `read_secondary_token`, `tokens`, `read_tokens`, including empty string or empty list placeholders) appear in `config.yaml`—remove those keys completely from YAML so Keychain resolution does not fail with `insecure_secret_source`.

The non-secret config must include explicit Agent/Listener IDs (when Feishu is enabled), table references (Feishu backend), explicit `nav.accounts`, `quality.accounts`, and—when using Futu sync—`futu.profiles.<account>` entries. Because `./mino` in an interactive terminal does not inherit LaunchAgent environment variables, export `MINO_CONFIG_FILE="$HOME/.mino/config.yaml"`, `MINO_DATA_DIR="$HOME/.mino/data"`, and `MINO_REPORTS_DIR="$HOME/.mino/reports"` before running interactive `./mino` commands from `~/.mino/current`. Use `./mino admin config doctor --require-secure-feishu --json` to inspect the full Feishu setup (or `./mino admin config doctor --json` for SQLite with Feishu notifications disabled), `./mino admin config quality-preflight --json` for only the quality token and scope, `./mino admin config scheduled-scope --json` to inspect resolved `nav.accounts` and `futu.profiles`, and `./mino admin config futu-preflight --json` for SDK, configured account mappings and OpenD login readiness. The Futu command queries OpenD read-only; success requires `READY`, `qot_logined`, and `trd_logined` for each configured endpoint. Its exit status is the gate. `config doctor --require-futu` remains useful supplementary diagnostics; its SDK warning is not a hard error.

Set the Mac system timezone to Asia/Shanghai before timed jobs. The `TZ` process environment does not change launchd's trigger clock. Verify the intended account/Base is isolated from any existing writer, or complete a separate single-writer cutover plan.

## Install and verify preflights

```bash
cd "$HOME/.mino/current"
.venv/bin/python scripts/install_macos.py --plan
.venv/bin/python scripts/install_macos.py --apply
```

`--apply` writes eleven user-owned `0600` plists (including `com.liuxie.mino.sqlite-backup`, scheduled daily at 03:30 via `/usr/bin/lockf` + `scripts/mino_scheduled_job.sh sqlite-backup` with `MINO_BACKUP_QUIESCE_MODE=online` and `MINO_BACKUP_TIMEOUT=30`) and loads none. Review the JSON for paths, labels and arguments. Keep `preflight`, `quality-preflight`, and `futu-preflight` separate from consumers; none has an automatic trigger. Example for one preflight, repeated for the other two:

```bash
label=com.liuxie.mino.preflight
plist="$HOME/Library/LaunchAgents/$label.plist"
launchctl bootstrap "gui/$UID" "$plist"
launchctl print "gui/$UID/$label"
launchctl kickstart -p "gui/$UID/$label"
launchctl print "gui/$UID/$label"
```

Record the prior run count and timestamp before `kickstart`. The kickstart PID must finish, the count must increase, and the new exit status and timestamped redacted log must match this invocation. A successful `bootstrap` or `kickstart` request is insufficient. Treat `launchctl print` as operator diagnostics, not a stable parser API. If any preflight prompts, times out, or exits nonzero, leave its consumers unloaded. A failed quality check blocks acceptance of `/quality/status`; a failed Futu check blocks all financial write timers.

## Activate and recover

Activation is a separate service-change decision. First use a read-only business dry run and verify OpenD, clock, Keychain, and account mapping. If another host targets the same accounts/Base, stop its overlapping timers/listener, verify they stopped and no invocation remains, then load the Mac jobs. Enable API, quality refresh, financial write timers, and Feishu listener independently. The listener also needs its existing subscription and canary process. `launchctl bootstrap "gui/$UID" <plist>` loads one job; `launchctl bootout "gui/$UID" <plist>` unloads one job without deleting state. Observe `launchctl print`, the private logs, API `/health`, and role-specific business evidence. `/health` alone says nothing about Keychain token access.

Sleep can coalesce calendar wakeups; power-off and logout can miss runs. There is no automatic replay. Inspect durable receipts and duplicate NAV records before any separately authorized recovery write. A native `lockf` conflict is a skipped invocation. On failure, inspect the redacted log, repair the cause, rerun the affected preflight, and explicitly reload only the affected job. To roll back assets, unload affected jobs and restore earlier plists; preserve Keychain items, inbox, outbox, SQLite and NAV state. Rotation changes the exact Keychain item, then reruns its preflight before any separately authorized consumer restart.

## Local SQLite Mode & Cloud-to-Mac Consistent Recovery Takeover

When running `storage.backend: sqlite` locally on macOS (without Feishu Bitable), `install_macos.py` renders the `preflight` LaunchAgent to run `mino admin config doctor` directly (passing `--require-secure-feishu` only when `notifications.feishu.enabled: true`) and skips the Feishu-only `mino admin audit events status` check.

Interactive `./mino` calls do **not** inherit LaunchAgent `EnvironmentVariables`. Always bind the exact non-secret service paths in the shell before running cold-start, restore, verification, or quality refresh commands:

```bash
export MINO_CONFIG_FILE="$HOME/.mino/config.yaml"
export MINO_DATA_DIR="$HOME/.mino/data"
export MINO_REPORTS_DIR="$HOME/.mino/reports"
```

- **Cold start (brand-new ledger)**: set `storage.backend: sqlite` and `cash_flow.effects.cutover_date` in `"$MINO_CONFIG_FILE"`, then initialize the empty `"$MINO_DATA_DIR"`:

```bash
export MINO_CONFIG_FILE="$HOME/.mino/config.yaml"
export MINO_DATA_DIR="$HOME/.mino/data"
export MINO_REPORTS_DIR="$HOME/.mino/reports"

./mino admin storage init --backend sqlite --cutover-date YYYY-MM-DD --confirm --json
./mino admin config doctor --json
```

- **Seamless continuation from a Linux cloud host**: never copy a standalone `portfolio.sqlite3` file (`mino admin storage export-readonly` is read-only/cold-import only). Capture a verified `consistent-recovery` bundle on the source host, transfer it to the Mac, bind the target deployment config/data paths (and `FUTU_MMF_FUNDING_DIR` if configured), verify and restore into the **empty** `"$MINO_DATA_DIR"`, confirm `config doctor` points at that exact config and restored SQLite DB, and then regenerate quality status:

```bash
export MINO_CONFIG_FILE="$HOME/.mino/config.yaml"
export MINO_DATA_DIR="$HOME/.mino/data"
export MINO_REPORTS_DIR="$HOME/.mino/reports"
# Optional: export FUTU_MMF_FUNDING_DIR="$HOME/.mino/mmf"

./mino admin storage restore \
  --from /path/to/consistent-recovery-bundle \
  --target-data-dir "$MINO_DATA_DIR" \
  --expected-manifest-sha256 <MANIFEST_SHA256> \
  --verify-only --json

./mino admin storage restore \
  --from /path/to/consistent-recovery-bundle \
  --target-data-dir "$MINO_DATA_DIR" \
  --expected-manifest-sha256 <MANIFEST_SHA256> \
  --apply --confirm --json

# Confirm config_file and sqlite_db_path match the restored target directory before refreshing:
./mino admin config doctor --json
./mino admin job quality-refresh --json
```

- Keep `com.liuxie.mino.events` unloaded on SQLite (`mino admin audit events listen` is rejected with `FEISHU_BACKEND_REQUIRED`). Set `service.backup_quiesce.enabled: true` before loading `com.liuxie.mino.sqlite-backup` so scheduled online backups coordinate cleanly with the local API and `host-quiesce.lock`.

### Scheduled NAV scope

The shared `scripts/mino_scheduled_job.sh` resolves `nav.accounts` and `futu.profiles`
independently via read-only `mino admin config scheduled-scope --shell-kv`.
`nav.accounts` must be explicitly configured (legacy implicit defaults are no longer
assumed); when omitted or empty, morning and morning-resume fail closed before any
sync or write. Normal morning syncs every account configured in `futu.profiles`
(skipping sync for manual-only setups where `futu.profiles` is empty) and blocks
`daily-job` if any Futu sync fails; `morning-resume` runs `daily-job` directly on
`nav.accounts`; `evening` syncs only `futu.profiles` (skipping cleanly on manual-only
setups, and failing closed when both `nav.accounts` and `futu.profiles` are empty).
Existing installations that explicitly configure their own `nav.accounts` and
`futu.profiles` remain fully compatible. This code change does not modify installed
schedules or activate a new release; those require a separately authorized upgrade.
