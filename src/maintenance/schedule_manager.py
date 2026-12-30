"""Zero-config single-task OS daily-NAV schedule manager with injectable backends.

Supports macOS launchd (user agent), Linux systemd --user, Linux system
systemd (read-only probe + guided command), and an isolated MockSchedulerBackend.
Never registers or modifies real host schedulers unless explicitly invoked via
a live backend targeting the host.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import platform
import plistlib
import re
import shlex
import socket
import subprocess
import tempfile
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence
from zoneinfo import ZoneInfo

import yaml


BEIJING_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SCHEDULE_TIMEZONE = "Asia/Shanghai"
DEFAULT_NAV_HOUR_BJ = 8
DEFAULT_NAV_MINUTE_BJ = 10
DEFAULT_NAV_WEEKDAYS_ISO = (1, 2, 3, 4, 5, 6)  # Mon..Sat (ISO weekday: Mon=1 .. Sun=7)

MACOS_NAV_MORNING_LABEL = "com.liuxie.mino.nav-morning"
MACOS_LEGACY_PREFIX = "com.liuxie.portfolio-management."
LINUX_NAV_TIMER_UNIT = "mino-nav-daily.timer"
LINUX_NAV_SERVICE_UNIT = "mino-nav-daily.service"
LINUX_API_SERVICE_UNIT = "mino-api.service"
LINUX_LEGACY_PREFIX = "portfolio-"

OFFLINE_LIMITATIONS_SUMMARY = (
    "仅当本机在定时窗口处于开机且可唤醒状态时才会按时自动运行；"
    "若关机、休眠或断网错过窗口，可在下次启动后通过缺日检测查看缺失日期，关闭前端页面不影响后台定时任务运行。"
)

SCHEDULE_STATES = frozenset({
    "enabled_healthy",
    "unconfigured",
    "user_disabled",
    "registered_broken",
    "legacy_conflict",
    "legacy_disabled_present",
    "unknown",
})


def compute_next_run_at_bj(
    *,
    now_utc: Optional[datetime] = None,
    hour: int = DEFAULT_NAV_HOUR_BJ,
    minute: int = DEFAULT_NAV_MINUTE_BJ,
    iso_weekdays: Sequence[int] = DEFAULT_NAV_WEEKDAYS_ISO,
    tz_name: str = DEFAULT_SCHEDULE_TIMEZONE,
) -> Optional[str]:
    """Deterministically compute the next firing timestamp in Asia/Shanghai (+08:00)."""
    allowed = {int(w) for w in iso_weekdays if 1 <= int(w) <= 7}
    if not allowed:
        return None
    tz = ZoneInfo(tz_name)
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=BEIJING_TZ).astimezone(timezone.utc)
    now_local = now.astimezone(tz)

    for offset in range(0, 15):
        candidate_date = now_local.date() + timedelta(days=offset)
        if candidate_date.isoweekday() not in allowed:
            continue
        candidate_dt = datetime(
            candidate_date.year,
            candidate_date.month,
            candidate_date.day,
            hour,
            minute,
            0,
            tzinfo=tz,
        )
        if candidate_dt > now_local:
            return candidate_dt.astimezone(BEIJING_TZ).isoformat()
    return None


@dataclass(frozen=True)
class CommandOutput:
    returncode: int
    stdout: str = ""
    stderr: str = ""


CommandRunner = Callable[[Sequence[str]], CommandOutput]


def _default_command_runner(argv: Sequence[str]) -> CommandOutput:
    completed = subprocess.run(
        list(argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    return CommandOutput(
        returncode=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
    )


@dataclass
class BackendProbeResult:
    backend: str
    platform_name: str
    host: str
    unit_id: str
    state: str  # one of SCHEDULE_STATES
    enabled: bool
    os_user_disabled: bool = False
    timezone: str = DEFAULT_SCHEDULE_TIMEZONE
    hour: int = DEFAULT_NAV_HOUR_BJ
    minute: int = DEFAULT_NAV_MINUTE_BJ
    iso_weekdays: tuple[int, ...] = DEFAULT_NAV_WEEKDAYS_ISO
    rule_verified: bool = True
    conflict_units: list[str] = field(default_factory=list)
    legacy_disabled_units: list[str] = field(default_factory=list)
    error: Optional[str] = None
    unit_path: Optional[str] = None


class SystemSchedulerBackend(Protocol):
    backend_name: str

    def probe(self) -> BackendProbeResult:
        ...

    def enable_daily_nav(self) -> BackendProbeResult:
        ...

    def disable_daily_nav(self) -> BackendProbeResult:
        ...


class LaunchdBackend:
    """macOS per-user launchd backend managing ONLY ``com.liuxie.mino.nav-morning``."""

    backend_name = "launchd"

    def __init__(
        self,
        *,
        launch_agents_dir: Path,
        plist_renderer: Optional[Callable[[], bytes]] = None,
        command_runner: Optional[CommandRunner] = None,
        uid: Optional[int] = None,
        host: Optional[str] = None,
        expected_app_dir: Optional[Path] = None,
        expected_config_file: Optional[Path] = None,
        expected_data_dir: Optional[Path] = None,
    ) -> None:
        self.launch_agents_dir = Path(launch_agents_dir)
        self.plist_renderer = plist_renderer
        self.command_runner = command_runner or _default_command_runner
        self.uid = os.getuid() if uid is None else int(uid)
        self.host = host or socket.gethostname()
        self.expected_app_dir = Path(expected_app_dir) if expected_app_dir is not None else None
        self.expected_config_file = Path(expected_config_file) if expected_config_file is not None else None
        self.expected_data_dir = Path(expected_data_dir) if expected_data_dir is not None else None

    @property
    def plist_path(self) -> Path:
        return self.launch_agents_dir / f"{MACOS_NAV_MORNING_LABEL}.plist"

    def _is_label_disabled_in_launchctl(self, label: str) -> bool:
        res = self.command_runner(["launchctl", "print-disabled", f"gui/{self.uid}"])
        if res.returncode != 0:
            return False
        for line in res.stdout.splitlines():
            if f'"{label}"' in line and ("=> disabled" in line or "=> true" in line):
                return True
        return False

    def _is_label_loaded(self, label: str) -> tuple[bool, Optional[str]]:
        res = self.command_runner(["launchctl", "print", f"gui/{self.uid}/{label}"])
        if res.returncode != 0:
            return False, (res.stderr or res.stdout).strip() or None
        # Check for broken state or non-zero last exit if reported
        text = res.stdout or ""
        if "state = spawn scheduled" in text or "state = waiting" in text or "state = running" in text or "path =" in text:
            return True, None
        return True, None

    def _scan_legacy(self) -> tuple[list[str], list[str]]:
        active: list[str] = []
        disabled: list[str] = []
        if not self.launch_agents_dir.is_dir():
            return active, disabled
        for entry in sorted(self.launch_agents_dir.iterdir()):
            if entry.name.startswith(MACOS_LEGACY_PREFIX) and entry.name.endswith(".plist"):
                label = entry.name[:-len(".plist")]
                loaded, _ = self._is_label_loaded(label)
                if loaded and not self._is_label_disabled_in_launchctl(label):
                    active.append(label)
                else:
                    disabled.append(label)
        return active, disabled

    def _parse_plist_schedule(self, data: bytes) -> tuple[int, int, tuple[int, ...], bool, Optional[str]]:
        try:
            obj = plistlib.loads(data)
        except Exception as exc:
            return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, False, f"invalid plist: {exc}"
        if not isinstance(obj, dict) or obj.get("Label") != MACOS_NAV_MORNING_LABEL:
            return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, False, "plist label mismatch"
        prog_args = obj.get("ProgramArguments")
        if not isinstance(prog_args, list) or not prog_args:
            return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, False, "plist missing ProgramArguments"
        args_str = [str(a) for a in prog_args]
        if not any(a.endswith("scripts/mino_scheduled_job.sh") for a in args_str) or "morning" not in args_str:
            return (
                DEFAULT_NAV_HOUR_BJ,
                DEFAULT_NAV_MINUTE_BJ,
                DEFAULT_NAV_WEEKDAYS_ISO,
                False,
                "plist ProgramArguments must invoke scripts/mino_scheduled_job.sh morning",
            )
        if self.expected_app_dir is not None:
            expected_script = str(self.expected_app_dir / "scripts/mino_scheduled_job.sh")
            if expected_script not in args_str:
                return (
                    DEFAULT_NAV_HOUR_BJ,
                    DEFAULT_NAV_MINUTE_BJ,
                    DEFAULT_NAV_WEEKDAYS_ISO,
                    False,
                    f"plist script target mismatch (expected {expected_script})",
                )
        env_vars = obj.get("EnvironmentVariables") if isinstance(obj.get("EnvironmentVariables"), dict) else {}
        if self.expected_config_file is not None:
            actual_cfg = str(env_vars.get("MINO_CONFIG_FILE") or "").strip()
            if actual_cfg != str(self.expected_config_file):
                return (
                    DEFAULT_NAV_HOUR_BJ,
                    DEFAULT_NAV_MINUTE_BJ,
                    DEFAULT_NAV_WEEKDAYS_ISO,
                    False,
                    f"plist MINO_CONFIG_FILE mismatch (expected {self.expected_config_file}, got {actual_cfg or '<missing>'})",
                )
        if self.expected_data_dir is not None:
            actual_data = str(env_vars.get("MINO_DATA_DIR") or "").strip()
            if actual_data != str(self.expected_data_dir):
                return (
                    DEFAULT_NAV_HOUR_BJ,
                    DEFAULT_NAV_MINUTE_BJ,
                    DEFAULT_NAV_WEEKDAYS_ISO,
                    False,
                    f"plist MINO_DATA_DIR mismatch (expected {self.expected_data_dir}, got {actual_data or '<missing>'})",
                )
        sci = obj.get("StartCalendarInterval")
        entries = sci if isinstance(sci, list) else ([sci] if isinstance(sci, dict) else [])
        valid_entries = [item for item in entries if isinstance(item, dict) and ("Hour" in item or "Minute" in item)]
        if not valid_entries:
            return (
                DEFAULT_NAV_HOUR_BJ,
                DEFAULT_NAV_MINUTE_BJ,
                DEFAULT_NAV_WEEKDAYS_ISO,
                False,
                "plist missing valid StartCalendarInterval trigger",
            )
        # Single weekly (hour, minute) model can only accurately represent uniform Hour+Minute
        # across all entries without Month/Day restrictions. Any mixed-time, partial wildcard,
        # or non-weekly rule marks rule_verified=False so next_run_at_bj is honestly unknown!
        rule_verified = True
        if len(valid_entries) != len(entries):
            rule_verified = False
        hm_pairs: set[tuple[int, int]] = set()
        weekdays: list[int] = []
        has_wd_entries = 0
        no_wd_entries = 0
        hour = DEFAULT_NAV_HOUR_BJ
        minute = DEFAULT_NAV_MINUTE_BJ
        for item in valid_entries:
            if "Month" in item or "Day" in item:
                rule_verified = False
            if "Hour" not in item or "Minute" not in item:
                rule_verified = False
                if "Hour" in item:
                    hour = int(item["Hour"])
                if "Minute" in item:
                    minute = int(item["Minute"])
            else:
                h_val = int(item["Hour"])
                m_val = int(item["Minute"])
                if not (0 <= h_val <= 23 and 0 <= m_val <= 59):
                    rule_verified = False
                else:
                    hour, minute = h_val, m_val
                    hm_pairs.add((h_val, m_val))
            if "Weekday" in item:
                has_wd_entries += 1
                w = int(item["Weekday"])
                # launchd Weekday: 0 or 7 = Sunday; 1..6 = Mon..Sat
                if 0 <= w <= 7:
                    weekdays.append(7 if w == 0 else w)
                else:
                    rule_verified = False
            else:
                no_wd_entries += 1
        if len(hm_pairs) != 1:
            rule_verified = False
        if has_wd_entries > 0 and no_wd_entries > 0:
            rule_verified = False
        resolved_weekdays = (
            tuple(sorted(set(weekdays)))
            if has_wd_entries > 0
            else (1, 2, 3, 4, 5, 6, 7)
        )
        return hour, minute, resolved_weekdays, rule_verified, None

    def probe(self) -> BackendProbeResult:
        legacy_active, legacy_disabled = self._scan_legacy()
        if legacy_active:
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="darwin",
                host=self.host,
                unit_id=MACOS_NAV_MORNING_LABEL,
                state="legacy_conflict",
                enabled=False,
                conflict_units=legacy_active,
                legacy_disabled_units=legacy_disabled,
                error=f"检测到旧版活跃调度任务: {', '.join(legacy_active)}",
                unit_path=str(self.plist_path),
            )

        os_disabled = self._is_label_disabled_in_launchctl(MACOS_NAV_MORNING_LABEL)
        if not self.plist_path.exists():
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="darwin",
                host=self.host,
                unit_id=MACOS_NAV_MORNING_LABEL,
                state="user_disabled" if os_disabled else "unconfigured",
                enabled=False,
                os_user_disabled=os_disabled,
                legacy_disabled_units=legacy_disabled,
                unit_path=str(self.plist_path),
            )

        hour, minute, weekdays, rule_verified, parse_err = self._parse_plist_schedule(self.plist_path.read_bytes())
        if parse_err:
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="darwin",
                host=self.host,
                unit_id=MACOS_NAV_MORNING_LABEL,
                state="registered_broken",
                enabled=False,
                rule_verified=False,
                error=parse_err,
                legacy_disabled_units=legacy_disabled,
                unit_path=str(self.plist_path),
            )

        if os_disabled:
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="darwin",
                host=self.host,
                unit_id=MACOS_NAV_MORNING_LABEL,
                state="user_disabled",
                enabled=False,
                os_user_disabled=True,
                hour=hour,
                minute=minute,
                iso_weekdays=weekdays,
                rule_verified=rule_verified,
                legacy_disabled_units=legacy_disabled,
                unit_path=str(self.plist_path),
            )

        loaded, load_err = self._is_label_loaded(MACOS_NAV_MORNING_LABEL)
        if not loaded:
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="darwin",
                host=self.host,
                unit_id=MACOS_NAV_MORNING_LABEL,
                state="registered_broken",
                enabled=False,
                hour=hour,
                minute=minute,
                iso_weekdays=weekdays,
                rule_verified=rule_verified,
                legacy_disabled_units=legacy_disabled,
                error=load_err or "launchd job plist exists but is not loaded",
                unit_path=str(self.plist_path),
            )

        state = "legacy_disabled_present" if legacy_disabled else "enabled_healthy"
        return BackendProbeResult(
            backend=self.backend_name,
            platform_name="darwin",
            host=self.host,
            unit_id=MACOS_NAV_MORNING_LABEL,
            state=state,
            enabled=True,
            hour=hour,
            minute=minute,
            iso_weekdays=weekdays,
            rule_verified=rule_verified,
            legacy_disabled_units=legacy_disabled,
            unit_path=str(self.plist_path),
        )

    def enable_daily_nav(self) -> BackendProbeResult:
        current = self.probe()
        if current.state == "legacy_conflict":
            return current
        if not callable(self.plist_renderer):
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="darwin",
                host=self.host,
                unit_id=MACOS_NAV_MORNING_LABEL,
                state="unconfigured",
                enabled=False,
                error="plist_renderer not configured",
                unit_path=str(self.plist_path),
            )
        blob = self.plist_renderer()
        self.launch_agents_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.launch_agents_dir, prefix=".mino-nav.", delete=False) as h:
                tmp_path = Path(h.name)
                os.fchmod(h.fileno(), 0o600)
                h.write(blob)
                h.flush()
                os.fsync(h.fileno())
            os.replace(tmp_path, self.plist_path)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

        self.command_runner(["launchctl", "enable", f"gui/{self.uid}/{MACOS_NAV_MORNING_LABEL}"])
        boot = self.command_runner(["launchctl", "bootstrap", f"gui/{self.uid}", str(self.plist_path)])
        if boot.returncode != 0 and "already" not in (boot.stderr or "").lower():
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="darwin",
                host=self.host,
                unit_id=MACOS_NAV_MORNING_LABEL,
                state="registered_broken",
                enabled=False,
                error=(boot.stderr or boot.stdout).strip() or f"launchctl bootstrap failed ({boot.returncode})",
                unit_path=str(self.plist_path),
            )
        return self.probe()

    def disable_daily_nav(self) -> BackendProbeResult:
        bootout = self.command_runner(["launchctl", "bootout", f"gui/{self.uid}/{MACOS_NAV_MORNING_LABEL}"])
        dis = self.command_runner(["launchctl", "disable", f"gui/{self.uid}/{MACOS_NAV_MORNING_LABEL}"])
        res = self.probe()
        if dis.returncode != 0 or res.enabled:
            err = (
                (dis.stderr or dis.stdout).strip()
                or (bootout.stderr or bootout.stdout).strip()
                or res.error
                or f"launchctl disable failed (rc={dis.returncode})"
            )
            return BackendProbeResult(
                backend=res.backend,
                platform_name=res.platform_name,
                host=res.host,
                unit_id=res.unit_id,
                state=res.state,
                enabled=res.enabled,
                os_user_disabled=res.os_user_disabled,
                hour=res.hour,
                minute=res.minute,
                iso_weekdays=res.iso_weekdays,
                conflict_units=res.conflict_units,
                legacy_disabled_units=res.legacy_disabled_units,
                error=err,
                unit_path=res.unit_path,
            )
        return BackendProbeResult(
            backend=res.backend,
            platform_name=res.platform_name,
            host=res.host,
            unit_id=res.unit_id,
            state="user_disabled",
            enabled=False,
            os_user_disabled=True,
            hour=res.hour,
            minute=res.minute,
            iso_weekdays=res.iso_weekdays,
            legacy_disabled_units=res.legacy_disabled_units,
            error=None,
            unit_path=res.unit_path,
        )


_SYSTEMD_DAY_TO_ISO = {
    "mon": 1, "monday": 1,
    "tue": 2, "tuesday": 2,
    "wed": 3, "wednesday": 3,
    "thu": 4, "thursday": 4,
    "fri": 5, "friday": 5,
    "sat": 6, "saturday": 6,
    "sun": 7, "sunday": 7,
}


def _parse_systemd_weekdays(spec: str) -> Optional[tuple[int, ...]]:
    days: set[int] = set()
    for part in spec.split(","):
        p = part.strip().lower()
        if not p:
            continue
        if ".." in p:
            lo_s, _, hi_s = p.partition("..")
            lo = _SYSTEMD_DAY_TO_ISO.get(lo_s.strip())
            hi = _SYSTEMD_DAY_TO_ISO.get(hi_s.strip())
            if lo is None or hi is None:
                return None
            if lo <= hi:
                days.update(range(lo, hi + 1))
            else:
                days.update(range(lo, 8))
                days.update(range(1, hi + 1))
        else:
            val = _SYSTEMD_DAY_TO_ISO.get(p)
            if val is None:
                return None
            days.add(val)
    return tuple(sorted(days)) if days else None


def _parse_systemd_on_calendar(expr: str) -> tuple[int, int, tuple[int, ...], str, bool]:
    """Parse standard weekly systemd OnCalendar expressions.

    Returns ``(hour, minute, iso_weekdays, timezone_name, rule_verified)``.
    Complex or non-weekly expressions return ``rule_verified=False`` (unknown next run).
    """
    tokens = [t for t in str(expr or "").strip().split() if t]
    if not tokens:
        return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, DEFAULT_SCHEDULE_TIMEZONE, False
    idx = 0
    weekdays: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7)
    if re.match(r"^[A-Za-z]+(?:(?:\.\.|,)[A-Za-z]+)*$", tokens[0]):
        parsed_wd = _parse_systemd_weekdays(tokens[0])
        if parsed_wd is None:
            return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, DEFAULT_SCHEDULE_TIMEZONE, False
        weekdays = parsed_wd
        idx = 1
    if idx >= len(tokens):
        return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, DEFAULT_SCHEDULE_TIMEZONE, False
    # Date spec MUST be wildcard '*-*-*' (non-wildcard day-of-month/month like '*-*-1' is unverified!)
    if tokens[idx] != "*-*-*":
        return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, DEFAULT_SCHEDULE_TIMEZONE, False
    idx += 1
    if idx >= len(tokens):
        return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, DEFAULT_SCHEDULE_TIMEZONE, False
    tm_match = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", tokens[idx])
    if not tm_match:
        return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, DEFAULT_SCHEDULE_TIMEZONE, False
    hour = int(tm_match.group(1))
    minute = int(tm_match.group(2))
    second = int(tm_match.group(3)) if tm_match.group(3) is not None else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and second == 0):
        return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, DEFAULT_SCHEDULE_TIMEZONE, False
    idx += 1
    tz_name = DEFAULT_SCHEDULE_TIMEZONE
    if idx < len(tokens):
        tz_cand = tokens[idx]
        try:
            ZoneInfo(tz_cand)
            tz_name = tz_cand
        except Exception:
            return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, DEFAULT_SCHEDULE_TIMEZONE, False
        idx += 1
    if idx != len(tokens):
        return DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, DEFAULT_SCHEDULE_TIMEZONE, False
    return hour, minute, weekdays, tz_name, True


_SYSTEMD_INSTANCE_ENV_KEYS = (
    "MINO_CONFIG_FILE",
    "PORTFOLIO_CONFIG_FILE",
    "MINO_DATA_DIR",
    "PM_DATA_DIR",
    "MINO_DEFAULT_DATA_DIR",
    "MINO_SQLITE_DB_PATH",
    "PM_SQLITE_DB_PATH",
    "MINO_OPERATION_STATE_DB_PATH",
    "PM_OPERATION_STATE_DB_PATH",
    "MINO_CASH_FLOW_EFFECTS_DB_PATH",
    "PM_CASH_FLOW_EFFECTS_DB_PATH",
)


_KNOWN_INSTALLER_ENV_EXEC_KEYS = frozenset({
    "MINO_REQUIRE_SECURE_FEISHU_CREDENTIALS",
    "CREDENTIALS_DIRECTORY",
})


@dataclass(frozen=True)
class _ParsedSystemdService:
    inline_env: dict[str, str]
    env_files: tuple[tuple[bool, str, str], ...]  # (optional, normalized_path, raw_path)
    invalid_env_files: tuple[str, ...]
    exec_starts: tuple[tuple[str, ...], ...]
    working_directory: Optional[str]
    unset_env: tuple[str, ...] = ()
    pass_env: tuple[str, ...] = ()


def _extract_systemd_service_directives(unit_text: str) -> list[tuple[str, str]]:
    """Extract ordered ``(key, value)`` pairs from ``[Service]`` sections only.

    Supports ``systemctl cat`` output containing the main unit and any drop-ins.
    If ``unit_text`` has no section headers at all, all non-comment key=value lines
    are treated as ``[Service]`` directives.
    """
    raw_lines = unit_text.splitlines()
    has_section_header = any(
        ln.strip().startswith("[") and ln.strip().endswith("]")
        for ln in raw_lines
    )
    in_service = not has_section_header
    directives: list[tuple[str, str]] = []
    for raw in raw_lines:
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        if s.startswith("[") and s.endswith("]"):
            in_service = (s == "[Service]")
            continue
        if not in_service or "=" not in s:
            continue
        k, _, v = s.partition("=")
        directives.append((k.strip(), v.strip()))
    return directives


def _parse_systemd_service_spec(unit_text: str) -> _ParsedSystemdService:
    inline_env: dict[str, str] = {}
    env_files: list[tuple[bool, str, str]] = []
    invalid_env_files: list[str] = []
    exec_starts: list[tuple[str, ...]] = []
    working_directory: Optional[str] = None
    unset_env: list[str] = []
    pass_env: list[str] = []

    for key, val in _extract_systemd_service_directives(unit_text):
        if key == "Environment":
            if not val:
                inline_env.clear()
                continue
            try:
                parts = shlex.split(val)
            except ValueError:
                parts = [val.strip('"').strip("'")]
            for part in parts:
                if "=" in part:
                    ek, _, ev = part.partition("=")
                    inline_env[ek.strip()] = ev.strip()
        elif key == "EnvironmentFile":
            if not val:
                env_files.clear()
                invalid_env_files.clear()
                continue
            optional = val.startswith("-")
            rest = val[1:].strip() if optional else val
            if not rest:
                invalid_env_files.append(val)
                continue
            try:
                parts = shlex.split(rest)
            except ValueError:
                invalid_env_files.append(val)
                continue
            if len(parts) != 1 or not parts[0]:
                invalid_env_files.append(val)
                continue
            raw_path = parts[0]
            norm_path = os.path.normpath(raw_path)
            env_files.append((optional, norm_path, raw_path))
        elif key == "ExecStart":
            if not val:
                exec_starts.clear()
                continue
            try:
                toks = tuple(shlex.split(val))
            except ValueError:
                toks = tuple(val.split())
            if toks:
                exec_starts.append(toks)
        elif key == "WorkingDirectory":
            if not val:
                working_directory = None
                continue
            try:
                parts = shlex.split(val)
                working_directory = parts[0] if len(parts) == 1 else val
            except ValueError:
                working_directory = val.strip('"').strip("'")
        elif key == "UnsetEnvironment":
            if not val:
                unset_env.clear()
                continue
            try:
                parts = shlex.split(val)
            except ValueError:
                parts = val.split()
            for part in parts:
                entry = part.strip()
                if entry:
                    unset_env.append(entry)
        elif key == "PassEnvironment":
            if not val:
                pass_env.clear()
                continue
            try:
                parts = shlex.split(val)
            except ValueError:
                parts = val.split()
            for part in parts:
                name = part.strip()
                if name:
                    pass_env.append(name)

    return _ParsedSystemdService(
        inline_env=inline_env,
        env_files=tuple(env_files),
        invalid_env_files=tuple(invalid_env_files),
        exec_starts=tuple(exec_starts),
        working_directory=working_directory,
        unset_env=tuple(unset_env),
        pass_env=tuple(pass_env),
    )


def _read_systemd_env_files(
    env_files: Sequence[tuple[bool, str, str]],
) -> tuple[dict[str, str], list[str], list[str]]:
    """Read systemd ``EnvironmentFile=`` directives (overrides inline ``Environment=``).

    Returns ``(file_env_map, permission_denied_paths, other_unreadable_paths)``.
    Separating ``PermissionError`` from missing/other I/O errors ensures only genuine
    permission denials on protected ``EnvironmentFile`` entries can use read-only
    managed-API co-source verification.
    """
    env_map: dict[str, str] = {}
    permission_denied: list[str] = []
    other_unreadable: list[str] = []
    for optional, norm_path, raw_path in env_files:
        p = Path(raw_path)
        try:
            content = p.read_text(encoding="utf-8")
        except PermissionError:
            permission_denied.append(norm_path)
            continue
        except FileNotFoundError:
            if not optional:
                other_unreadable.append(norm_path)
            continue
        except (OSError, UnicodeError):
            other_unreadable.append(norm_path)
            continue
        for fln in content.splitlines():
            s = fln.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            if s.startswith("export "):
                s = s[len("export ") :].strip()
            k, _, v = s.partition("=")
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
                v = v[1:-1]
            env_map[k.strip()] = v
    return env_map, permission_denied, other_unreadable


def _has_broken_symlink(path: Path) -> bool:
    """Return True if ``path`` or any ancestor component is a broken symlink."""
    cur = path
    while True:
        if cur.is_symlink() and not cur.exists():
            return True
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent


def _compare_systemd_paths(actual: str | Path, expected: Path) -> str:
    """Return ``'match'``, ``'mismatch'``, or ``'permission_denied'``."""
    try:
        actual_path = Path(actual).expanduser()
        expected_path = Path(expected).expanduser()
        if _has_broken_symlink(actual_path) or _has_broken_symlink(expected_path):
            return "mismatch"
        actual_exists = actual_path.exists()
        expected_exists = expected_path.exists()
        if actual_exists and expected_exists:
            return "match" if actual_path.resolve(strict=True) == expected_path.resolve(strict=True) else "mismatch"
        if os.path.normpath(str(actual_path)) == os.path.normpath(str(expected_path)):
            return "match"
        if not actual_exists and not expected_exists:
            return "match" if actual_path.resolve(strict=False) == expected_path.resolve(strict=False) else "mismatch"
        return "mismatch"
    except PermissionError:
        return "permission_denied"
    except (OSError, RuntimeError):
        return "mismatch"


def _verify_systemd_target_path(
    actual_path: Path,
    expected_path: Path,
    *,
    label: str,
) -> Optional[str]:
    """Verify ``actual_path`` matches ``expected_path`` (supports ``current`` symlinks, rejects broken symlinks)."""
    try:
        if _has_broken_symlink(actual_path):
            return f"{label} symlink is broken: {actual_path}"
        if _has_broken_symlink(expected_path):
            return f"{label} expected path symlink is broken: {expected_path}"
        actual_exists = actual_path.exists()
        exp_exists = expected_path.exists()
        if actual_exists and exp_exists:
            if actual_path.resolve(strict=True) == expected_path.resolve(strict=True):
                return None
        elif os.path.normpath(str(actual_path)) == os.path.normpath(str(expected_path)):
            return None
        elif not actual_exists and not exp_exists:
            if actual_path.resolve(strict=False) == expected_path.resolve(strict=False):
                return None
    except PermissionError as exc:
        return f"unable to read {label} ({actual_path}): {exc}; instance ownership unknown"
    except (OSError, RuntimeError):
        pass
    return f"{label} mismatch (expected {expected_path}, got {actual_path})"


def _is_static_systemd_env_file_path(raw_path: str) -> bool:
    """Return True only for concrete absolute EnvironmentFile paths without systemd specifiers or globs."""
    if not raw_path or not raw_path.startswith("/"):
        return False
    return not any(ch in raw_path for ch in "%*?[]")


def _check_nav_inline_conflicts(
    inline_env: Mapping[str, str],
    *,
    expected_config_file: Optional[Path],
    expected_data_dir: Optional[Path],
) -> Optional[tuple[str, str]]:
    """Independently check explicit NAV inline config/data directives for contradictions.

    Used in the permission-denied branch so explicit NAV inline conflicts cannot be
    masked by subsequent readable EnvironmentFiles or ``MINO_DATA_DIR`` / ``MINO_DEFAULT_DATA_DIR``
    precedence chains. Returns ``('broken' | 'unknown', message)`` or ``None``.
    """
    if expected_config_file is not None:
        for key in ("MINO_CONFIG_FILE", "PORTFOLIO_CONFIG_FILE"):
            val = (inline_env.get(key) or "").strip()
            if not val:
                continue
            cmp_res = _compare_systemd_paths(val, expected_config_file)
            if cmp_res == "permission_denied":
                return (
                    "unknown",
                    f"unable to read systemd service inline {key} target ({val}); instance ownership unknown",
                )
            if cmp_res != "match":
                return (
                    "broken",
                    f"systemd service inline {key} mismatch (expected {expected_config_file}, got {val})",
                )
    if expected_data_dir is not None:
        for key in ("MINO_DATA_DIR", "PM_DATA_DIR", "MINO_DEFAULT_DATA_DIR"):
            val = (inline_env.get(key) or "").strip()
            if not val:
                continue
            cmp_res = _compare_systemd_paths(val, expected_data_dir)
            if cmp_res == "permission_denied":
                return (
                    "unknown",
                    f"unable to read systemd service inline {key} target ({val}); instance ownership unknown",
                )
            if cmp_res != "match":
                return (
                    "broken",
                    f"systemd service inline {key} mismatch (expected {expected_data_dir}, got {val})",
                )
    return None


def _inspect_env_wrapper_instance_conflict(toks: Sequence[str]) -> Optional[str]:
    """Detect explicit ``/usr/bin/env`` options/assignments that break instance-identity inheritance.

    Handles ``--`` (which in ``env`` ends option parsing but still allows subsequent ``NAME=VALUE``
    assignments before the command).
    """
    idx = 1
    parsing_options = True
    while idx < len(toks):
        tok = toks[idx]
        if parsing_options:
            if tok == "--":
                parsing_options = False
                idx += 1
                continue
            if tok in {"-i", "--ignore-environment"}:
                return "ExecStart env wrapper clears inherited EnvironmentFile variables"
            if tok in {"-u", "--unset"}:
                if idx + 1 < len(toks) and toks[idx + 1].strip() in _SYSTEMD_INSTANCE_ENV_KEYS:
                    return f"ExecStart env wrapper unsets instance-identity variable {toks[idx + 1].strip()}"
                idx += 2
                continue
            if tok.startswith("-u") and len(tok) > 2:
                unset_key = tok[2:].strip()
                if unset_key in _SYSTEMD_INSTANCE_ENV_KEYS:
                    return f"ExecStart env wrapper unsets instance-identity variable {unset_key}"
                idx += 1
                continue
            if tok.startswith("--unset="):
                unset_key = tok.split("=", 1)[1].strip()
                if unset_key in _SYSTEMD_INSTANCE_ENV_KEYS:
                    return f"ExecStart env wrapper unsets instance-identity variable {unset_key}"
                idx += 1
                continue
            if tok.startswith("-"):
                idx += 1
                continue
        if "=" in tok:
            k, _, _ = tok.partition("=")
            if k.strip() in _SYSTEMD_INSTANCE_ENV_KEYS:
                return f"ExecStart env wrapper overrides instance-identity variable {k.strip()}"
            idx += 1
            continue
        break
    return None


def _verify_known_installer_nav_exec(
    exec_starts: Sequence[Sequence[str]],
    expected_app_dir: Path,
) -> tuple[str, Optional[str]]:
    """Strictly verify NAV ``ExecStart`` matches known ``install_linux.py`` forms.

    Allowed positive form (only used on system-level permission-denied co-source proof):
      ``[/usr/bin/env [SAFE_CRED_KEY=VAL ...]] [/usr/bin/flock -n <lockfile>] <app>/scripts/mino_scheduled_job.sh morning``

    Returns ``('ok', None)``, ``('broken', err)`` for explicit NAV defects, or
    ``('unknown', err)`` for non-installer wrappers whose behavior cannot be proven.
    """
    if not exec_starts:
        return "broken", "systemd service missing ExecStart"
    if len(exec_starts) != 1:
        return "unknown", "systemd service has multiple ExecStart entries; instance ownership unknown"

    toks = exec_starts[0]
    if not toks:
        return "broken", "systemd service empty ExecStart"

    idx = 0
    if os.path.basename(toks[idx].lstrip("-@+!:")) == "env":
        conflict = _inspect_env_wrapper_instance_conflict(toks)
        if conflict is not None:
            return "broken", f"systemd service {conflict}"
        if toks[idx] != "/usr/bin/env":
            return "unknown", "systemd service ExecStart env wrapper is not known installer form"
        idx += 1
        while idx < len(toks) and "=" in toks[idx] and not toks[idx].startswith("-"):
            ek = toks[idx].partition("=")[0].strip()
            if ek not in _KNOWN_INSTALLER_ENV_EXEC_KEYS:
                return "unknown", f"systemd service ExecStart env sets non-installer variable {ek}"
            idx += 1
        if idx >= len(toks) or toks[idx].startswith("-"):
            return "unknown", "systemd service ExecStart env options do not match known installer form"

    if idx < len(toks) and toks[idx] == "/usr/bin/flock":
        if idx + 2 >= len(toks) or toks[idx + 1] != "-n" or toks[idx + 2].startswith("-"):
            return "unknown", "systemd service ExecStart flock arguments do not match known installer form"
        idx += 3

    if idx >= len(toks) or not toks[idx].endswith("scripts/mino_scheduled_job.sh"):
        return "unknown", "systemd service ExecStart does not match known installer command form"

    script_err = _verify_systemd_target_path(
        Path(toks[idx]),
        expected_app_dir / "scripts/mino_scheduled_job.sh",
        label="systemd service ExecStart script",
    )
    if script_err is not None:
        if script_err.startswith("unable to read"):
            return "unknown", script_err
        return "broken", script_err

    remaining = tuple(toks[idx + 1 :])
    if remaining != ("morning",):
        return (
            "broken",
            f"systemd service ExecStart must invoke scripts/mino_scheduled_job.sh with sole argument 'morning' (got {list(remaining)})",
        )
    return "ok", None


def _verify_known_installer_api_exec(
    exec_starts: Sequence[Sequence[str]],
    expected_app_dir: Path,
) -> Optional[str]:
    """Strictly verify ``mino-api.service`` ``ExecStart`` matches known ``install_linux.py`` forms.

    Allowed positive form:
      ``[/usr/bin/env [SAFE_CRED_KEY=VAL ...]] <python_bin> <app>/scripts/serve.py [args...]``
    """
    if len(exec_starts) != 1 or not exec_starts[0]:
        return f"{LINUX_API_SERVICE_UNIT} ExecStart cannot be verified; instance ownership unknown"

    toks = exec_starts[0]
    idx = 0
    if os.path.basename(toks[idx].lstrip("-@+!:")) == "env":
        if toks[idx] != "/usr/bin/env":
            return f"{LINUX_API_SERVICE_UNIT} ExecStart env wrapper is not known installer form; instance ownership unknown"
        idx += 1
        while idx < len(toks) and "=" in toks[idx] and not toks[idx].startswith("-"):
            ek = toks[idx].partition("=")[0].strip()
            if ek not in _KNOWN_INSTALLER_ENV_EXEC_KEYS:
                return f"{LINUX_API_SERVICE_UNIT} ExecStart env sets non-installer variable {ek}; instance ownership unknown"
            idx += 1
        if idx >= len(toks) or toks[idx].startswith("-"):
            return f"{LINUX_API_SERVICE_UNIT} ExecStart env options do not match known installer form; instance ownership unknown"

    if idx + 1 >= len(toks):
        return f"{LINUX_API_SERVICE_UNIT} ExecStart does not match known installer python serve.py form; instance ownership unknown"

    python_tok = toks[idx]
    serve_tok = toks[idx + 1]
    if (
        python_tok.startswith("-")
        or not python_tok.startswith("/")
        or not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", os.path.basename(python_tok))
    ):
        return f"{LINUX_API_SERVICE_UNIT} ExecStart wrapper ({python_tok}) is not known installer form; instance ownership unknown"
    if not serve_tok.endswith("scripts/serve.py"):
        return f"{LINUX_API_SERVICE_UNIT} ExecStart does not directly target scripts/serve.py; instance ownership unknown"

    api_exec_err = _verify_systemd_target_path(
        Path(serve_tok),
        expected_app_dir / "scripts/serve.py",
        label=f"{LINUX_API_SERVICE_UNIT} ExecStart",
    )
    if api_exec_err is not None:
        return f"{api_exec_err}; instance ownership unknown"
    return None


def _verify_systemd_exec_script_target(
    parsed_execs: Sequence[Sequence[str]],
    expected_app_dir: Path,
) -> Optional[str]:
    """Verify ExecStart targets the same ``scripts/mino_scheduled_job.sh`` as ``expected_app_dir``.

    Supports managed deployments where the unit points through a symlink such as
    ``/opt/mino/current/scripts/mino_scheduled_job.sh`` while runtime resolves ``expected_app_dir``
    to ``/opt/mino/releases/<ver>``. Strictly rejects symlinks pointing to other instances or broken
    symlinks, and returns ``unable to read ...`` when permission errors prevent ownership verification.
    """
    expected_script = Path(expected_app_dir) / "scripts/mino_scheduled_job.sh"
    expected_str = str(expected_script)
    broken_err: Optional[str] = None
    unverifiable_err: Optional[str] = None

    for toks in parsed_execs:
        if "morning" not in toks:
            continue
        for tok in toks:
            if not tok.endswith("scripts/mino_scheduled_job.sh"):
                continue
            err = _verify_systemd_target_path(
                Path(tok),
                expected_script,
                label="systemd service ExecStart script",
            )
            if err is None:
                return None
            if "symlink is broken" in err:
                broken_err = err
            elif err.startswith("unable to read"):
                unverifiable_err = err

    if broken_err is not None:
        return broken_err
    if unverifiable_err is not None:
        return unverifiable_err
    return f"systemd service ExecStart script target mismatch (expected {expected_str})"


def _validate_systemd_unit_files(
    *,
    timer_path: Path,
    service_path: Path,
    expected_app_dir: Optional[Path] = None,
    expected_config_file: Optional[Path] = None,
    expected_data_dir: Optional[Path] = None,
    api_permission_fallback: Optional[Callable[[_ParsedSystemdService], tuple[str, Optional[str]]]] = None,
) -> tuple[Optional[str], int, int, tuple[int, ...], str, bool]:
    try:
        timer_text = timer_path.read_text(encoding="utf-8")
        service_text = service_path.read_text(encoding="utf-8")
    except OSError as exc:
        return (
            f"unable to read systemd unit files: {exc}",
            DEFAULT_NAV_HOUR_BJ,
            DEFAULT_NAV_MINUTE_BJ,
            DEFAULT_NAV_WEEKDAYS_ISO,
            DEFAULT_SCHEDULE_TIMEZONE,
            False,
        )
    timer_lines = [ln.strip() for ln in timer_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    on_cal_vals = [ln.split("=", 1)[1].strip() for ln in timer_lines if ln.startswith("OnCalendar=") and ln.split("=", 1)[1].strip()]
    if not on_cal_vals:
        return (
            "systemd timer missing OnCalendar trigger",
            DEFAULT_NAV_HOUR_BJ,
            DEFAULT_NAV_MINUTE_BJ,
            DEFAULT_NAV_WEEKDAYS_ISO,
            DEFAULT_SCHEDULE_TIMEZONE,
            False,
        )
    if len(on_cal_vals) == 1:
        hour, minute, weekdays, tz_name, rule_verified = _parse_systemd_on_calendar(on_cal_vals[0])
    else:
        hour, minute, weekdays, tz_name, rule_verified = (
            DEFAULT_NAV_HOUR_BJ, DEFAULT_NAV_MINUTE_BJ, DEFAULT_NAV_WEEKDAYS_ISO, DEFAULT_SCHEDULE_TIMEZONE, False
        )

    unit_lines = [ln.split("=", 1)[1].strip() for ln in timer_lines if ln.startswith("Unit=")]
    if unit_lines and LINUX_NAV_SERVICE_UNIT not in unit_lines:
        return (
            f"systemd timer Unit mismatch (expected {LINUX_NAV_SERVICE_UNIT}, got {unit_lines})",
            hour, minute, weekdays, tz_name, rule_verified,
        )

    parsed_service = _parse_systemd_service_spec(service_text)
    parsed_execs = parsed_service.exec_starts
    if not parsed_execs or not any(
        any(tok.endswith("scripts/mino_scheduled_job.sh") for tok in toks) and "morning" in toks
        for toks in parsed_execs
    ):
        return (
            "systemd service ExecStart must invoke scripts/mino_scheduled_job.sh morning",
            hour, minute, weekdays, tz_name, rule_verified,
        )
    if expected_app_dir is not None:
        exec_target_err = _verify_systemd_exec_script_target(parsed_execs, expected_app_dir)
        if exec_target_err is not None:
            return exec_target_err, hour, minute, weekdays, tz_name, rule_verified

    inline_env = parsed_service.inline_env
    file_env, permission_denied_env_files, other_unreadable_env_files = _read_systemd_env_files(
        parsed_service.env_files
    )

    # System-level permission-denied branch: check explicit NAV inline conflicts independently
    # BEFORE any effective_env/precedence masking, then require full managed-API co-source proof
    # (never bypassed even when expected_config_file/expected_data_dir are omitted).
    if permission_denied_env_files and api_permission_fallback is not None:
        deferred_unknown: Optional[str] = None
        inline_conflict = _check_nav_inline_conflicts(
            inline_env,
            expected_config_file=expected_config_file,
            expected_data_dir=expected_data_dir,
        )
        if inline_conflict is not None:
            conflict_kind, conflict_msg = inline_conflict
            if conflict_kind == "broken":
                return conflict_msg, hour, minute, weekdays, tz_name, rule_verified
            deferred_unknown = deferred_unknown or conflict_msg
        readable_conflict = _check_nav_inline_conflicts(
            file_env,
            expected_config_file=expected_config_file,
            expected_data_dir=expected_data_dir,
        )
        if readable_conflict is not None:
            conflict_kind, conflict_msg = readable_conflict
            if conflict_kind == "broken":
                return conflict_msg, hour, minute, weekdays, tz_name, rule_verified
            deferred_unknown = deferred_unknown or conflict_msg
        fb_status, fb_err = api_permission_fallback(parsed_service)
        if fb_status == "broken":
            return fb_err or "systemd service invalid for managed instance", hour, minute, weekdays, tz_name, rule_verified
        if parsed_service.invalid_env_files:
            return (
                f"unable to read systemd EnvironmentFile (invalid directive: {', '.join(parsed_service.invalid_env_files)}); instance ownership unknown",
                hour, minute, weekdays, tz_name, rule_verified,
            )
        if other_unreadable_env_files:
            all_unreadable = [*other_unreadable_env_files, *permission_denied_env_files]
            return (
                f"unable to read systemd EnvironmentFile ({', '.join(all_unreadable)}); instance ownership unknown",
                hour, minute, weekdays, tz_name, rule_verified,
            )
        if deferred_unknown is not None:
            return (
                f"unable to read systemd EnvironmentFile ({', '.join(permission_denied_env_files)}); {deferred_unknown}",
                hour, minute, weekdays, tz_name, rule_verified,
            )
        if fb_status == "ok":
            return None, hour, minute, weekdays, tz_name, rule_verified
        return (
            f"unable to read systemd EnvironmentFile ({', '.join(permission_denied_env_files)}); {fb_err or 'instance ownership unknown'}",
            hour, minute, weekdays, tz_name, rule_verified,
        )

    # Full readable / systemd --user path: preserve original effective_env precedence unchanged.
    # Per systemd.exec(5), EnvironmentFile= overrides earlier inline Environment= assignments.
    effective_env = {**inline_env, **file_env}

    # Check explicit contradictions FIRST (known values that explicitly disagree with expected instance -> broken!)
    if expected_config_file is not None:
        actual_cfg_can = (effective_env.get("MINO_CONFIG_FILE") or "").strip()
        actual_cfg_leg = (effective_env.get("PORTFOLIO_CONFIG_FILE") or "").strip()
        if actual_cfg_can and actual_cfg_leg:
            cmp_both = _compare_systemd_paths(actual_cfg_can, Path(actual_cfg_leg))
            if cmp_both == "permission_denied":
                return (
                    "unable to read systemd service MINO_CONFIG_FILE target; instance ownership unknown",
                    hour, minute, weekdays, tz_name, rule_verified,
                )
            if cmp_both != "match":
                return (
                    f"systemd service conflicting MINO_CONFIG_FILE ({actual_cfg_can}) and PORTFOLIO_CONFIG_FILE ({actual_cfg_leg})",
                    hour, minute, weekdays, tz_name, rule_verified,
                )
        actual_cfg = actual_cfg_can or actual_cfg_leg
        if actual_cfg:
            cmp_cfg = _compare_systemd_paths(actual_cfg, expected_config_file)
            if cmp_cfg == "permission_denied":
                return (
                    f"unable to read systemd service MINO_CONFIG_FILE target ({actual_cfg}); instance ownership unknown",
                    hour, minute, weekdays, tz_name, rule_verified,
                )
            if cmp_cfg != "match":
                return (
                    f"systemd service MINO_CONFIG_FILE mismatch (expected {expected_config_file}, got {actual_cfg})",
                    hour, minute, weekdays, tz_name, rule_verified,
                )
    if expected_data_dir is not None:
        actual_data_can = (effective_env.get("MINO_DATA_DIR") or "").strip()
        actual_data_leg = (effective_env.get("PM_DATA_DIR") or "").strip()
        if actual_data_can and actual_data_leg:
            cmp_both_d = _compare_systemd_paths(actual_data_can, Path(actual_data_leg))
            if cmp_both_d == "permission_denied":
                return (
                    "unable to read systemd service MINO_DATA_DIR target; instance ownership unknown",
                    hour, minute, weekdays, tz_name, rule_verified,
                )
            if cmp_both_d != "match":
                return (
                    f"systemd service conflicting MINO_DATA_DIR ({actual_data_can}) and PM_DATA_DIR ({actual_data_leg})",
                    hour, minute, weekdays, tz_name, rule_verified,
                )
        actual_data = actual_data_can or actual_data_leg or (effective_env.get("MINO_DEFAULT_DATA_DIR") or "").strip()
        if actual_data:
            cmp_data = _compare_systemd_paths(actual_data, expected_data_dir)
            if cmp_data == "permission_denied":
                return (
                    f"unable to read systemd service MINO_DATA_DIR target ({actual_data}); instance ownership unknown",
                    hour, minute, weekdays, tz_name, rule_verified,
                )
            if cmp_data != "match":
                return (
                    f"systemd service MINO_DATA_DIR mismatch (expected {expected_data_dir}, got {actual_data})",
                    hour, minute, weekdays, tz_name, rule_verified,
                )

    # If an EnvironmentFile directive is invalid or unreadable, ownership cannot be proven directly.
    if expected_config_file is not None or expected_data_dir is not None:
        if parsed_service.invalid_env_files:
            return (
                f"unable to read systemd EnvironmentFile (invalid directive: {', '.join(parsed_service.invalid_env_files)}); instance ownership unknown",
                hour, minute, weekdays, tz_name, rule_verified,
            )
        unreadable_env_files = [*other_unreadable_env_files, *permission_denied_env_files]
        if unreadable_env_files:
            return (
                f"unable to read systemd EnvironmentFile ({', '.join(unreadable_env_files)}); instance ownership unknown",
                hour, minute, weekdays, tz_name, rule_verified,
            )

    # Otherwise check missing required env bindings (when no unreadable EnvironmentFile hides them)
    if expected_config_file is not None and not (
        (effective_env.get("MINO_CONFIG_FILE") or "").strip()
        or (effective_env.get("PORTFOLIO_CONFIG_FILE") or "").strip()
    ):
        return (
            f"systemd service MINO_CONFIG_FILE mismatch (expected {expected_config_file}, got <missing>)",
            hour, minute, weekdays, tz_name, rule_verified,
        )
    if expected_data_dir is not None and not (
        (effective_env.get("MINO_DATA_DIR") or "").strip()
        or (effective_env.get("PM_DATA_DIR") or "").strip()
        or (effective_env.get("MINO_DEFAULT_DATA_DIR") or "").strip()
    ):
        return (
            f"systemd service MINO_DATA_DIR mismatch (expected {expected_data_dir}, got <missing>)",
            hour, minute, weekdays, tz_name, rule_verified,
        )
    return None, hour, minute, weekdays, tz_name, rule_verified


class SystemdUserBackend:
    """Linux systemd --user backend managing ONLY ``mino-nav-daily.timer``."""

    backend_name = "systemd_user"

    def __init__(
        self,
        *,
        systemd_dir: Path,
        unit_renderer: Optional[Callable[[], Mapping[str, str]]] = None,
        command_runner: Optional[CommandRunner] = None,
        host: Optional[str] = None,
        expected_app_dir: Optional[Path] = None,
        expected_config_file: Optional[Path] = None,
        expected_data_dir: Optional[Path] = None,
    ) -> None:
        self.systemd_dir = Path(systemd_dir)
        self.unit_renderer = unit_renderer
        self.command_runner = command_runner or _default_command_runner
        self.host = host or socket.gethostname()
        self.expected_app_dir = Path(expected_app_dir) if expected_app_dir is not None else None
        self.expected_config_file = Path(expected_config_file) if expected_config_file is not None else None
        self.expected_data_dir = Path(expected_data_dir) if expected_data_dir is not None else None

    def _validate_unit_files(self) -> tuple[Optional[str], int, int, tuple[int, ...], str, bool]:
        return _validate_systemd_unit_files(
            timer_path=self.timer_path,
            service_path=self.service_path,
            expected_app_dir=self.expected_app_dir,
            expected_config_file=self.expected_config_file,
            expected_data_dir=self.expected_data_dir,
        )

    @property
    def timer_path(self) -> Path:
        return self.systemd_dir / LINUX_NAV_TIMER_UNIT

    @property
    def service_path(self) -> Path:
        return self.systemd_dir / LINUX_NAV_SERVICE_UNIT

    def _scan_legacy(self) -> tuple[list[str], list[str]]:
        active: list[str] = []
        disabled: list[str] = []
        if not self.systemd_dir.is_dir():
            return active, disabled
        for entry in sorted(self.systemd_dir.iterdir()):
            if entry.name.startswith(LINUX_LEGACY_PREFIX) and entry.name.endswith(".timer"):
                chk = self.command_runner(["systemctl", "--user", "is-active", entry.name])
                if chk.returncode == 0 and chk.stdout.strip() == "active":
                    active.append(entry.name)
                else:
                    disabled.append(entry.name)
        return active, disabled

    def probe(self) -> BackendProbeResult:
        legacy_active, legacy_disabled = self._scan_legacy()
        if legacy_active:
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="legacy_conflict",
                enabled=False,
                conflict_units=legacy_active,
                legacy_disabled_units=legacy_disabled,
                error=f"检测到旧版活跃定时任务: {', '.join(legacy_active)}",
                unit_path=str(self.timer_path),
            )

        if not self.timer_path.exists():
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="unconfigured",
                enabled=False,
                legacy_disabled_units=legacy_disabled,
                unit_path=str(self.timer_path),
            )

        if not self.service_path.exists():
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="registered_broken",
                enabled=False,
                legacy_disabled_units=legacy_disabled,
                error=f"missing companion service unit: {LINUX_NAV_SERVICE_UNIT}",
                unit_path=str(self.timer_path),
            )

        unit_err, hour, minute, weekdays, tz_name, rule_verified = self._validate_unit_files()
        if unit_err:
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="registered_broken",
                enabled=False,
                timezone=tz_name,
                hour=hour,
                minute=minute,
                iso_weekdays=weekdays,
                rule_verified=rule_verified,
                legacy_disabled_units=legacy_disabled,
                error=unit_err,
                unit_path=str(self.timer_path),
            )

        en_res = self.command_runner(["systemctl", "--user", "is-enabled", LINUX_NAV_TIMER_UNIT])
        en_text = en_res.stdout.strip().lower()
        act_res = self.command_runner(["systemctl", "--user", "is-active", LINUX_NAV_TIMER_UNIT])
        act_text = act_res.stdout.strip().lower()

        if en_text in {"disabled", "masked", "static"} and act_text != "active":
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="user_disabled",
                enabled=False,
                os_user_disabled=True,
                timezone=tz_name,
                hour=hour,
                minute=minute,
                iso_weekdays=weekdays,
                rule_verified=rule_verified,
                legacy_disabled_units=legacy_disabled,
                unit_path=str(self.timer_path),
            )

        if en_res.returncode == 0 and en_text == "enabled" and act_res.returncode == 0 and act_text == "active":
            state = "legacy_disabled_present" if legacy_disabled else "enabled_healthy"
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state=state,
                enabled=True,
                timezone=tz_name,
                hour=hour,
                minute=minute,
                iso_weekdays=weekdays,
                rule_verified=rule_verified,
                legacy_disabled_units=legacy_disabled,
                unit_path=str(self.timer_path),
            )

        return BackendProbeResult(
            backend=self.backend_name,
            platform_name="linux",
            host=self.host,
            unit_id=LINUX_NAV_TIMER_UNIT,
            state="registered_broken",
            enabled=False,
            timezone=tz_name,
            hour=hour,
            minute=minute,
            iso_weekdays=weekdays,
            rule_verified=rule_verified,
            legacy_disabled_units=legacy_disabled,
            error=f"systemd timer unhealthy (enabled={en_text or en_res.returncode}, active={act_text or act_res.returncode})",
            unit_path=str(self.timer_path),
        )

    def enable_daily_nav(self) -> BackendProbeResult:
        current = self.probe()
        if current.state == "legacy_conflict":
            return current
        if not callable(self.unit_renderer):
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="unconfigured",
                enabled=False,
                error="unit_renderer not configured",
                unit_path=str(self.timer_path),
            )
        units = dict(self.unit_renderer())
        self.systemd_dir.mkdir(parents=True, exist_ok=True)
        for filename, content in units.items():
            if filename not in {LINUX_NAV_TIMER_UNIT, LINUX_NAV_SERVICE_UNIT}:
                raise ValueError(f"single-task daily NAV enabler refuses unrelated unit: {filename}")
            target = self.systemd_dir / filename
            target.write_text(str(content), encoding="utf-8")
        reload_res = self.command_runner(["systemctl", "--user", "daemon-reload"])
        if reload_res.returncode != 0:
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="registered_broken",
                enabled=False,
                error=(reload_res.stderr or reload_res.stdout).strip() or "daemon-reload failed",
                unit_path=str(self.timer_path),
            )
        en_res = self.command_runner(["systemctl", "--user", "enable", "--now", LINUX_NAV_TIMER_UNIT])
        if en_res.returncode != 0:
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="registered_broken",
                enabled=False,
                error=(en_res.stderr or en_res.stdout).strip() or "systemctl enable --now failed",
                unit_path=str(self.timer_path),
            )
        return self.probe()

    def disable_daily_nav(self) -> BackendProbeResult:
        dis = self.command_runner(["systemctl", "--user", "disable", "--now", LINUX_NAV_TIMER_UNIT])
        res = self.probe()
        if dis.returncode != 0 or res.enabled:
            err = (
                (dis.stderr or dis.stdout).strip()
                or res.error
                or f"systemctl --user disable failed (rc={dis.returncode})"
            )
            return BackendProbeResult(
                backend=res.backend,
                platform_name=res.platform_name,
                host=res.host,
                unit_id=res.unit_id,
                state=res.state,
                enabled=res.enabled,
                os_user_disabled=res.os_user_disabled,
                conflict_units=res.conflict_units,
                legacy_disabled_units=res.legacy_disabled_units,
                error=err,
                unit_path=res.unit_path,
            )
        return BackendProbeResult(
            backend=res.backend,
            platform_name=res.platform_name,
            host=res.host,
            unit_id=res.unit_id,
            state="user_disabled",
            enabled=False,
            os_user_disabled=True,
            legacy_disabled_units=res.legacy_disabled_units,
            error=None,
            unit_path=res.unit_path,
        )


class SystemdSystemReadOnlyBackend:
    """Read-only probe for root-managed Linux ``/etc/systemd/system`` deployments."""

    backend_name = "systemd_system_readonly"

    def __init__(
        self,
        *,
        systemd_dir: Path = Path("/etc/systemd/system"),
        command_runner: Optional[CommandRunner] = None,
        host: Optional[str] = None,
        expected_app_dir: Optional[Path] = None,
        expected_config_file: Optional[Path] = None,
        expected_data_dir: Optional[Path] = None,
    ) -> None:
        self.systemd_dir = Path(systemd_dir)
        self.command_runner = command_runner or _default_command_runner
        self.host = host or socket.gethostname()
        self.expected_app_dir = Path(expected_app_dir) if expected_app_dir is not None else None
        self.expected_config_file = Path(expected_config_file) if expected_config_file is not None else None
        self.expected_data_dir = Path(expected_data_dir) if expected_data_dir is not None else None

    def _verify_permission_denied_env_via_api(
        self,
        _nav_main_spec: _ParsedSystemdService,
    ) -> tuple[str, Optional[str]]:
        """Prove same-instance ownership without reading protected ``0600`` ``EnvironmentFile``.

        Uses ONLY the existing read-only ``command_runner`` (``systemctl cat`` on both
        ``mino-nav-daily.service`` and ``mino-api.service``, plus ``systemctl show`` on
        ``mino-api.service``) and live calling-process identity/env.
        Returns ``('ok', None)`` only when all equivalence and provenance checks pass;
        ``('broken', reason)`` for explicit NAV defects; ``('unknown', reason)`` otherwise.
        """
        # 0. Require all three expected instance bindings (never bypass provenance checks)
        if (
            self.expected_app_dir is None
            or self.expected_config_file is None
            or self.expected_data_dir is None
        ):
            return (
                "unknown",
                "expected_app_dir, expected_config_file, and expected_data_dir are all required "
                "to verify managed API co-sourcing; instance ownership unknown",
            )

        # 1. Read complete NAV unit declaration (including drop-ins) via read-only systemctl cat
        nav_cat_res = self.command_runner(["systemctl", "cat", LINUX_NAV_SERVICE_UNIT])
        if nav_cat_res.returncode != 0 or not (nav_cat_res.stdout or "").strip():
            return "unknown", f"{LINUX_NAV_SERVICE_UNIT} unavailable via systemctl cat; instance ownership unknown"

        nav_spec = _parse_systemd_service_spec(nav_cat_res.stdout)

        # Check ALL explicit NAV 'broken' defects FIRST before returning any 'unknown'
        nav_unknown_reason: Optional[str] = None

        nav_inline_conflict = _check_nav_inline_conflicts(
            nav_spec.inline_env,
            expected_config_file=self.expected_config_file,
            expected_data_dir=self.expected_data_dir,
        )
        if nav_inline_conflict is not None:
            if nav_inline_conflict[0] == "broken":
                return nav_inline_conflict
            nav_unknown_reason = nav_unknown_reason or nav_inline_conflict[1]

        # Unconditional UnsetEnvironment on instance-identity keys -> explicit broken;
        # conditional (KEY=VAL) or unrelated keys (e.g. LANG) -> deferred to unknown.
        for unset_item in nav_spec.unset_env:
            if "=" not in unset_item and unset_item in _SYSTEMD_INSTANCE_ENV_KEYS:
                return (
                    "broken",
                    f"{LINUX_NAV_SERVICE_UNIT} UnsetEnvironment removes instance-identity variable {unset_item}",
                )

        # Strictly verify NAV ExecStart matches known installer form (and WorkingDirectory if present)
        nav_exec_status, nav_exec_err = _verify_known_installer_nav_exec(
            nav_spec.exec_starts,
            self.expected_app_dir,
        )
        if nav_exec_status == "broken":
            return "broken", nav_exec_err
        if nav_exec_status != "ok":
            nav_unknown_reason = nav_unknown_reason or nav_exec_err

        if nav_spec.working_directory is not None:
            nav_wd_err = _verify_systemd_target_path(
                Path(nav_spec.working_directory),
                self.expected_app_dir,
                label=f"{LINUX_NAV_SERVICE_UNIT} WorkingDirectory",
            )
            if nav_wd_err is not None:
                if nav_wd_err.startswith("unable to read"):
                    nav_unknown_reason = nav_unknown_reason or nav_wd_err
                else:
                    return "broken", nav_wd_err

        nav_file_env, _, nav_other_unreadable = _read_systemd_env_files(nav_spec.env_files)
        nav_readable_conflict = _check_nav_inline_conflicts(
            nav_file_env,
            expected_config_file=self.expected_config_file,
            expected_data_dir=self.expected_data_dir,
        )
        if nav_readable_conflict is not None:
            if nav_readable_conflict[0] == "broken":
                return nav_readable_conflict
            nav_unknown_reason = nav_unknown_reason or nav_readable_conflict[1]

        # Now return any deferred NAV uncertainty ('unknown') after all explicit NAV 'broken' checks passed
        if nav_unknown_reason is not None:
            return "unknown", nav_unknown_reason
        if nav_spec.unset_env or nav_spec.pass_env:
            return (
                "unknown",
                f"{LINUX_NAV_SERVICE_UNIT} modifies environment inheritance via UnsetEnvironment/PassEnvironment; instance ownership unknown",
            )
        if nav_spec.invalid_env_files:
            return "unknown", f"{LINUX_NAV_SERVICE_UNIT} has invalid EnvironmentFile directive; instance ownership unknown"
        if nav_other_unreadable:
            return (
                "unknown",
                f"{LINUX_NAV_SERVICE_UNIT} has non-permission unreadable EnvironmentFile ({', '.join(nav_other_unreadable)}); instance ownership unknown",
            )

        # 2. Read complete API unit declaration (including drop-ins) via read-only systemctl cat
        cat_res = self.command_runner(["systemctl", "cat", LINUX_API_SERVICE_UNIT])
        if cat_res.returncode != 0 or not (cat_res.stdout or "").strip():
            return "unknown", f"{LINUX_API_SERVICE_UNIT} unavailable via systemctl cat; instance ownership unknown"

        api_spec = _parse_systemd_service_spec(cat_res.stdout)
        if api_spec.invalid_env_files:
            return "unknown", f"{LINUX_API_SERVICE_UNIT} has invalid EnvironmentFile directive; instance ownership unknown"
        if api_spec.unset_env or api_spec.pass_env:
            return (
                "unknown",
                f"{LINUX_API_SERVICE_UNIT} modifies environment inheritance via UnsetEnvironment/PassEnvironment; instance ownership unknown",
            )

        # 3. Exact normalized static EnvironmentFile declaration list parity (order, optional '-', count, path)
        for _, _, raw_path in (*nav_spec.env_files, *api_spec.env_files):
            if not _is_static_systemd_env_file_path(raw_path):
                return (
                    "unknown",
                    f"EnvironmentFile path ({raw_path}) contains dynamic specifier/glob or is non-absolute; instance ownership unknown",
                )
        nav_decl = [(opt, norm) for opt, norm, _ in nav_spec.env_files]
        api_decl = [(opt, norm) for opt, norm, _ in api_spec.env_files]
        if not nav_decl or nav_decl != api_decl:
            return (
                "unknown",
                f"{LINUX_API_SERVICE_UNIT} EnvironmentFile declarations differ from "
                f"{LINUX_NAV_SERVICE_UNIT}; instance ownership unknown",
            )

        # 4. Strictly verify API ExecStart matches known installer form (and WorkingDirectory if present)
        api_exec_err = _verify_known_installer_api_exec(api_spec.exec_starts, self.expected_app_dir)
        if api_exec_err is not None:
            return "unknown", api_exec_err

        if api_spec.working_directory is not None:
            api_wd_err = _verify_systemd_target_path(
                Path(api_spec.working_directory),
                self.expected_app_dir,
                label=f"{LINUX_API_SERVICE_UNIT} WorkingDirectory",
            )
            if api_wd_err is not None:
                return "unknown", f"{api_wd_err}; instance ownership unknown"

        # 5. Verify API inline config/data has no contradiction and matches NAV inline instance-identity env
        api_cfg_can = (api_spec.inline_env.get("MINO_CONFIG_FILE") or "").strip()
        api_cfg_leg = (api_spec.inline_env.get("PORTFOLIO_CONFIG_FILE") or "").strip()
        if api_cfg_can and api_cfg_leg and _compare_systemd_paths(api_cfg_can, Path(api_cfg_leg)) != "match":
            return "unknown", f"{LINUX_API_SERVICE_UNIT} has conflicting inline config vars; instance ownership unknown"
        api_cfg = api_cfg_can or api_cfg_leg
        if api_cfg and _compare_systemd_paths(api_cfg, self.expected_config_file) != "match":
            return "unknown", f"{LINUX_API_SERVICE_UNIT} inline config points to another instance; instance ownership unknown"

        api_data_can = (api_spec.inline_env.get("MINO_DATA_DIR") or "").strip()
        api_data_leg = (api_spec.inline_env.get("PM_DATA_DIR") or "").strip()
        api_data_def = (api_spec.inline_env.get("MINO_DEFAULT_DATA_DIR") or "").strip()
        if api_data_can and api_data_leg and _compare_systemd_paths(api_data_can, Path(api_data_leg)) != "match":
            return "unknown", f"{LINUX_API_SERVICE_UNIT} has conflicting inline data dir vars; instance ownership unknown"
        api_data = api_data_can or api_data_leg or api_data_def
        if api_data and _compare_systemd_paths(api_data, self.expected_data_dir) != "match":
            return "unknown", f"{LINUX_API_SERVICE_UNIT} inline data dir points to another instance; instance ownership unknown"

        for key in _SYSTEMD_INSTANCE_ENV_KEYS:
            nv = (nav_spec.inline_env.get(key) or "").strip()
            av = (api_spec.inline_env.get(key) or "").strip()
            if bool(nv) != bool(av):
                return (
                    "unknown",
                    f"inline {key} differs between {LINUX_NAV_SERVICE_UNIT} and "
                    f"{LINUX_API_SERVICE_UNIT}; instance ownership unknown",
                )
            if nv and av and _compare_systemd_paths(nv, Path(av)) != "match":
                return (
                    "unknown",
                    f"inline {key} mismatch between {LINUX_NAV_SERVICE_UNIT} and "
                    f"{LINUX_API_SERVICE_UNIT}; instance ownership unknown",
                )

        # 6. Prove the current calling process IS this active managed mino-api.service instance
        show_res = self.command_runner([
            "systemctl",
            "show",
            LINUX_API_SERVICE_UNIT,
            "--property=LoadState,ActiveState,SubState,MainPID,InvocationID,NeedDaemonReload",
        ])
        if show_res.returncode != 0:
            return "unknown", f"unable to inspect active state of {LINUX_API_SERVICE_UNIT}; instance ownership unknown"

        props: dict[str, str] = {}
        for ln in (show_res.stdout or "").splitlines():
            if "=" in ln:
                pk, _, pv = ln.partition("=")
                props[pk.strip()] = pv.strip()

        if (
            props.get("LoadState") != "loaded"
            or props.get("ActiveState") != "active"
            or props.get("SubState") != "running"
            or props.get("NeedDaemonReload", "").lower() == "yes"
        ):
            return "unknown", f"{LINUX_API_SERVICE_UNIT} is not an active up-to-date managed service; instance ownership unknown"

        main_pid_raw = props.get("MainPID", "")
        if not main_pid_raw.isdigit() or int(main_pid_raw) <= 0 or int(main_pid_raw) != os.getpid():
            return "unknown", f"calling process is not active {LINUX_API_SERVICE_UNIT} MainPID; instance ownership unknown"

        proc_env = os.environ
        unit_inv_id = props.get("InvocationID", "")
        proc_inv_id = str(proc_env.get("INVOCATION_ID") or "").strip()
        if not unit_inv_id or proc_inv_id != unit_inv_id:
            return "unknown", f"calling process INVOCATION_ID does not match active {LINUX_API_SERVICE_UNIT}; instance ownership unknown"

        # 7. Prove the calling managed API process is co-sourced with expected config & data dir
        p_cfg_can = str(proc_env.get("MINO_CONFIG_FILE") or "").strip()
        p_cfg_leg = str(proc_env.get("PORTFOLIO_CONFIG_FILE") or "").strip()
        if p_cfg_can and p_cfg_leg and _compare_systemd_paths(p_cfg_can, Path(p_cfg_leg)) != "match":
            return "unknown", "calling process has conflicting config env vars; instance ownership unknown"
        p_cfg = p_cfg_can or p_cfg_leg
        if not p_cfg or _compare_systemd_paths(p_cfg, self.expected_config_file) != "match":
            return "unknown", "calling process config file does not match expected_config_file; instance ownership unknown"

        p_data_can = str(proc_env.get("MINO_DATA_DIR") or "").strip()
        p_data_leg = str(proc_env.get("PM_DATA_DIR") or "").strip()
        if p_data_can and p_data_leg and _compare_systemd_paths(p_data_can, Path(p_data_leg)) != "match":
            return "unknown", "calling process has conflicting data dir env vars; instance ownership unknown"
        p_explicit_data = p_data_can or p_data_leg
        if p_explicit_data:
            if _compare_systemd_paths(p_explicit_data, self.expected_data_dir) != "match":
                return "unknown", "calling process MINO_DATA_DIR does not match expected_data_dir; instance ownership unknown"
        else:
            yaml_data_dir: Optional[str] = None
            try:
                cfg_obj = yaml.safe_load(self.expected_config_file.read_text(encoding="utf-8")) or {}
            except Exception:
                return "unknown", "unable to read config.yaml to verify calling process data.dir; instance ownership unknown"
            if not isinstance(cfg_obj, dict):
                return "unknown", "invalid config.yaml mapping while verifying calling process data.dir; instance ownership unknown"
            data_sec = cfg_obj.get("data")
            if isinstance(data_sec, dict) and data_sec.get("dir"):
                yaml_data_dir = str(data_sec["dir"]).strip()
            if yaml_data_dir:
                try:
                    resolved_yaml_data = Path(yaml_data_dir).expanduser()
                except (OSError, RuntimeError):
                    return "unknown", "calling process config.yaml data.dir cannot be expanded; instance ownership unknown"
                if not resolved_yaml_data.is_absolute():
                    resolved_yaml_data = self.expected_app_dir / resolved_yaml_data
                if _compare_systemd_paths(resolved_yaml_data, self.expected_data_dir) != "match":
                    return "unknown", "calling process config.yaml data.dir does not match expected_data_dir; instance ownership unknown"
            else:
                p_default_data = str(proc_env.get("MINO_DEFAULT_DATA_DIR") or "").strip()
                if not p_default_data or _compare_systemd_paths(p_default_data, self.expected_data_dir) != "match":
                    return "unknown", "calling process MINO_DEFAULT_DATA_DIR does not match expected_data_dir; instance ownership unknown"

        return "ok", None

    def probe(self) -> BackendProbeResult:
        timer = self.systemd_dir / LINUX_NAV_TIMER_UNIT
        service = self.systemd_dir / LINUX_NAV_SERVICE_UNIT
        if not timer.exists():
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="unconfigured",
                enabled=False,
                unit_path=str(timer),
            )
        act = self.command_runner(["systemctl", "is-active", LINUX_NAV_TIMER_UNIT])
        en = self.command_runner(["systemctl", "is-enabled", LINUX_NAV_TIMER_UNIT])
        if en.stdout.strip() in {"disabled", "masked"}:
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="user_disabled",
                enabled=False,
                os_user_disabled=True,
                unit_path=str(timer),
            )
        if not (act.returncode == 0 and act.stdout.strip() == "active" and en.returncode == 0 and en.stdout.strip() == "enabled"):
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="registered_broken",
                enabled=False,
                error="system timer exists but is not active",
                unit_path=str(timer),
            )
        # Verify companion service & exact instance ownership before claiming enabled_healthy!
        if not service.is_file():
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="unknown",
                enabled=False,
                rule_verified=False,
                error=f"system timer is active but companion service {LINUX_NAV_SERVICE_UNIT} is unreadable or missing; instance ownership unknown",
                unit_path=str(timer),
            )
        unit_err, hour, minute, weekdays, tz_name, rule_verified = _validate_systemd_unit_files(
            timer_path=timer,
            service_path=service,
            expected_app_dir=self.expected_app_dir,
            expected_config_file=self.expected_config_file,
            expected_data_dir=self.expected_data_dir,
            api_permission_fallback=self._verify_permission_denied_env_via_api,
        )
        if unit_err:
            if unit_err.startswith("unable to read"):
                return BackendProbeResult(
                    backend=self.backend_name,
                    platform_name="linux",
                    host=self.host,
                    unit_id=LINUX_NAV_TIMER_UNIT,
                    state="unknown",
                    enabled=False,
                    rule_verified=False,
                    error=unit_err,
                    unit_path=str(timer),
                )
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name="linux",
                host=self.host,
                unit_id=LINUX_NAV_TIMER_UNIT,
                state="registered_broken",
                enabled=False,
                timezone=tz_name,
                hour=hour,
                minute=minute,
                iso_weekdays=weekdays,
                rule_verified=rule_verified,
                error=unit_err,
                unit_path=str(timer),
            )
        return BackendProbeResult(
            backend=self.backend_name,
            platform_name="linux",
            host=self.host,
            unit_id=LINUX_NAV_TIMER_UNIT,
            state="enabled_healthy",
            enabled=True,
            timezone=tz_name,
            hour=hour,
            minute=minute,
            iso_weekdays=weekdays,
            rule_verified=rule_verified,
            unit_path=str(timer),
        )

    def enable_daily_nav(self) -> BackendProbeResult:
        cur = self.probe()
        if cur.enabled:
            return cur
        return BackendProbeResult(
            backend=self.backend_name,
            platform_name="linux",
            host=self.host,
            unit_id=LINUX_NAV_TIMER_UNIT,
            state=cur.state,
            enabled=False,
            error="system-wide systemd unit requires root: run `sudo scripts/install_linux.py --apply --enable-nav-daily-timer`",
            unit_path=cur.unit_path,
        )

    def disable_daily_nav(self) -> BackendProbeResult:
        cur = self.probe()
        return BackendProbeResult(
            backend=self.backend_name,
            platform_name="linux",
            host=self.host,
            unit_id=LINUX_NAV_TIMER_UNIT,
            state=cur.state,
            enabled=cur.enabled,
            os_user_disabled=cur.os_user_disabled,
            error="system-wide systemd unit requires root to stop: run `sudo systemctl disable --now mino-nav-daily.timer`",
            unit_path=cur.unit_path,
        )


class MockSchedulerBackend:
    """In-memory mock OS scheduler backend for fully isolated tests."""

    backend_name = "mock"

    def __init__(
        self,
        *,
        state: str = "unconfigured",
        host: str = "test-host",
        platform_name: str = "darwin",
        unit_id: str = MACOS_NAV_MORNING_LABEL,
        conflict_units: Optional[Sequence[str]] = None,
        legacy_disabled_units: Optional[Sequence[str]] = None,
        fail_enable_error: Optional[str] = None,
    ) -> None:
        self.state = state
        self.host = host
        self.platform_name = platform_name
        self.unit_id = unit_id
        self.conflict_units = list(conflict_units or ())
        self.legacy_disabled_units = list(legacy_disabled_units or ())
        self.fail_enable_error = fail_enable_error
        self.enable_calls = 0
        self.disable_calls = 0

    def probe(self) -> BackendProbeResult:
        enabled = self.state in {"enabled_healthy", "legacy_disabled_present"}
        return BackendProbeResult(
            backend=self.backend_name,
            platform_name=self.platform_name,
            host=self.host,
            unit_id=self.unit_id,
            state=self.state,
            enabled=enabled,
            os_user_disabled=(self.state == "user_disabled"),
            conflict_units=list(self.conflict_units),
            legacy_disabled_units=list(self.legacy_disabled_units),
            error=(
                f"legacy active units: {', '.join(self.conflict_units)}"
                if self.state == "legacy_conflict"
                else ("registered unit broken" if self.state == "registered_broken" else None)
            ),
        )

    def enable_daily_nav(self) -> BackendProbeResult:
        self.enable_calls += 1
        if self.state == "legacy_conflict":
            return self.probe()
        if self.fail_enable_error:
            return BackendProbeResult(
                backend=self.backend_name,
                platform_name=self.platform_name,
                host=self.host,
                unit_id=self.unit_id,
                state=self.state,
                enabled=False,
                error=self.fail_enable_error,
            )
        self.state = "legacy_disabled_present" if self.legacy_disabled_units else "enabled_healthy"
        return self.probe()

    def disable_daily_nav(self) -> BackendProbeResult:
        self.disable_calls += 1
        self.state = "user_disabled"
        return self.probe()


def render_macos_nav_morning_plist(
    *,
    app_dir: Path,
    config_file: Path,
    data_dir: Path,
    reports_dir: Path,
    log_dir: Path,
    keychain_file: Optional[Path] = None,
    storage_backend: str = "sqlite",
    feishu_notifications_enabled: bool = False,
    requires_keychain: bool = False,
) -> bytes:
    """Render ONLY ``com.liuxie.mino.nav-morning.plist`` matching scripts/install_macos.py."""
    app = Path(app_dir)
    mino = str(app / "mino")
    state = Path(data_dir)
    env: dict[str, str] = {
        "MINO_CONFIG_FILE": str(Path(config_file)),
        "MINO_DATA_DIR": str(state),
        "MINO_REPORTS_DIR": str(Path(reports_dir)),
        "MINO_BIN": mino,
        "TZ": DEFAULT_SCHEDULE_TIMEZONE,
        "MINO_REQUIRE_VENV": "1",
    }
    if keychain_file is not None and (requires_keychain or Path(keychain_file).exists()):
        env["MINO_CREDENTIAL_BACKEND"] = "keychain"
        env["MINO_KEYCHAIN_FILE"] = str(Path(keychain_file))
    if storage_backend == "feishu" or feishu_notifications_enabled:
        env["MINO_REQUIRE_SECURE_FEISHU_CREDENTIALS"] = "1"
    job = {
        "Label": MACOS_NAV_MORNING_LABEL,
        "ProgramArguments": [
            "/usr/bin/lockf",
            "-k",
            "-t",
            "0",
            str(state / "scheduled.lock"),
            str(app / "scripts/mino_scheduled_job.sh"),
            "morning",
        ],
        "WorkingDirectory": str(app),
        "EnvironmentVariables": env,
        "Umask": 0o077,
        "StandardOutPath": str(Path(log_dir) / "nav-morning.out.log"),
        "StandardErrorPath": str(Path(log_dir) / "nav-morning.err.log"),
        "StartCalendarInterval": [
            {"Weekday": day, "Hour": DEFAULT_NAV_HOUR_BJ, "Minute": DEFAULT_NAV_MINUTE_BJ}
            for day in DEFAULT_NAV_WEEKDAYS_ISO
        ],
    }
    return plistlib.dumps(job, sort_keys=True)


def render_linux_user_nav_daily_units(
    *,
    app_dir: Path,
    config_file: Path,
    data_dir: Path,
    reports_dir: Path,
) -> dict[str, str]:
    """Render ONLY ``mino-nav-daily.service`` and ``mino-nav-daily.timer`` for systemd --user."""
    app = Path(app_dir)
    state = Path(data_dir)
    mino = str(app / "mino")
    service_text = "\n".join([
        "[Unit]",
        "Description=Mino Daily NAV Morning Job (single-task personal schedule)",
        "",
        "[Service]",
        "Type=oneshot",
        f"WorkingDirectory={app}",
        f'Environment="MINO_CONFIG_FILE={Path(config_file)}"',
        f'Environment="MINO_DATA_DIR={state}"',
        f'Environment="MINO_REPORTS_DIR={Path(reports_dir)}"',
        f'Environment="MINO_BIN={mino}"',
        f'Environment="TZ={DEFAULT_SCHEDULE_TIMEZONE}"',
        f"ExecStart=/usr/bin/flock -n {state / 'scheduled.lock'} {app / 'scripts/mino_scheduled_job.sh'} morning",
        "",
    ])
    timer_text = "\n".join([
        "[Unit]",
        "Description=Mino Daily NAV Morning Timer (Mon..Sat 08:10 Asia/Shanghai)",
        "",
        "[Timer]",
        "OnCalendar=Mon..Sat *-*-* 08:10:00 Asia/Shanghai",
        "Persistent=false",
        f"Unit={LINUX_NAV_SERVICE_UNIT}",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])
    return {
        LINUX_NAV_SERVICE_UNIT: service_text,
        LINUX_NAV_TIMER_UNIT: timer_text,
    }


def _inspect_nav_accounts_scope(
    *,
    account_id: str,
    config_file: Optional[Path],
) -> dict[str, Any]:
    """Read-only inspection of ``nav.accounts`` in config.yaml without writing."""
    if config_file is None or not Path(config_file).is_file():
        return {"scope_action": "config_not_present", "scope_warning": None}
    path = Path(config_file)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        return {"scope_action": "config_unreadable", "scope_warning": f"config_read_error: {exc}"}
    if not isinstance(data, dict):
        return {"scope_action": "config_invalid", "scope_warning": "config_not_mapping"}
    nav_section = data.get("nav")
    existing_accounts = nav_section.get("accounts") if isinstance(nav_section, dict) else None
    normalized_existing = (
        [str(a).strip() for a in existing_accounts if str(a).strip()]
        if isinstance(existing_accounts, list)
        else ([str(existing_accounts).strip()] if isinstance(existing_accounts, str) and existing_accounts.strip() else [])
    )
    if normalized_existing:
        if account_id in normalized_existing:
            return {
                "scope_action": "already_in_nav_accounts",
                "configured_nav_accounts": normalized_existing,
                "scope_warning": None,
            }
        return {
            "scope_action": "preserved_explicit_nav_accounts",
            "configured_nav_accounts": normalized_existing,
            "scope_warning": "account_not_in_configured_nav_accounts",
            "scope_guidance": (
                f"当前配置已显式指定 nav.accounts={normalized_existing}，未自动改写；"
                f"如需将新账户 {account_id} 纳入每日定时净值，请在 config.yaml 的 nav.accounts 中显式添加。"
            ),
        }
    return {"scope_action": "unconfigured_nav_accounts", "configured_nav_accounts": [], "scope_warning": None}


def _check_and_maybe_register_nav_accounts(
    *,
    account_id: str,
    config_file: Optional[Path],
    storage_backend: str,
) -> dict[str, Any]:
    """Protect explicit ``nav.accounts`` (including template ``demo``); only register first account
    when ``nav.accounts`` is genuinely unconfigured/empty on a personal SQLite config."""
    if config_file is None or not Path(config_file).is_file():
        return {"scope_action": "config_not_present", "scope_warning": None}
    path = Path(config_file)
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw_text) or {}
    except Exception as exc:
        return {"scope_action": "config_unreadable", "scope_warning": f"config_read_error: {exc}"}
    if not isinstance(data, dict):
        return {"scope_action": "config_invalid", "scope_warning": "config_not_mapping"}

    nav_section = data.get("nav")
    existing_accounts = nav_section.get("accounts") if isinstance(nav_section, dict) else None
    normalized_existing = (
        [str(a).strip() for a in existing_accounts if str(a).strip()]
        if isinstance(existing_accounts, list)
        else ([str(existing_accounts).strip()] if isinstance(existing_accounts, str) and existing_accounts.strip() else [])
    )

    # Rule: If ANY explicit nav.accounts exists (INCLUDING template 'demo'!), NEVER silently rewrite!
    if normalized_existing:
        if account_id in normalized_existing:
            return {
                "scope_action": "already_in_nav_accounts",
                "configured_nav_accounts": normalized_existing,
                "scope_warning": None,
            }
        return {
            "scope_action": "preserved_explicit_nav_accounts",
            "configured_nav_accounts": normalized_existing,
            "scope_warning": "account_not_in_configured_nav_accounts",
            "scope_guidance": (
                f"当前配置已显式指定 nav.accounts={normalized_existing}，未自动改写；"
                f"如需将新账户 {account_id} 纳入每日定时净值，请在 config.yaml 的 nav.accounts 中显式添加。"
            ),
        }

    # Genuinely unconfigured nav.accounts on personal SQLite -> register first account atomically
    if storage_backend != "sqlite":
        return {"scope_action": "skipped_non_sqlite", "scope_warning": None}

    updated = dict(data)
    updated_nav = dict(nav_section) if isinstance(nav_section, dict) else {}
    updated_nav["accounts"] = [account_id]
    updated["nav"] = updated_nav
    rendered = yaml.safe_dump(updated, sort_keys=False, allow_unicode=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return {
        "scope_action": "registered_first_nav_account",
        "configured_nav_accounts": [account_id],
        "scope_warning": None,
    }


class ScheduleManager:
    """High-level single-task daily NAV schedule manager (independent of other timers)."""

    def __init__(
        self,
        *,
        backend: SystemSchedulerBackend,
        operation_state_store: Any = None,
        now_utc_factory: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.backend = backend
        self.operation_state_store = operation_state_store
        self.now_utc_factory = now_utc_factory or (lambda: datetime.now(timezone.utc))

    def _local_state(self) -> Optional[dict[str, Any]]:
        if self.operation_state_store is None:
            return None
        getter = getattr(self.operation_state_store, "get_nav_schedule_state", None)
        return getter() if callable(getter) else None

    def _save_state(self, status_payload: Mapping[str, Any]) -> None:
        if self.operation_state_store is None:
            return
        saver = getattr(self.operation_state_store, "upsert_nav_schedule_state", None)
        if not callable(saver):
            return
        saver(
            status=str(status_payload["state"]),
            user_disabled=bool(status_payload["user_disabled"]),
            backend=status_payload.get("backend"),
            unit_id=status_payload.get("unit_id"),
            last_error=status_payload.get("last_error"),
            details={
                "host": status_payload.get("host"),
                "platform": status_payload.get("platform"),
                "timezone": status_payload.get("timezone"),
                "hour": status_payload.get("hour"),
                "minute": status_payload.get("minute"),
                "iso_weekdays": list(status_payload.get("iso_weekdays") or ()),
                "rule_verified": bool(status_payload.get("rule_verified", True)),
                "next_run_at_bj": status_payload.get("next_run_at_bj"),
                "offline_limitations": status_payload.get("offline_limitations"),
                "conflict_units": status_payload.get("conflict_units") or [],
                "legacy_disabled_units": status_payload.get("legacy_disabled_units") or [],
            },
        )

    def _format_status(
        self,
        probe: BackendProbeResult,
        *,
        local_user_disabled: bool,
        last_error: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> dict[str, Any]:
        effective_user_disabled = bool(local_user_disabled or probe.os_user_disabled)
        effective_state = probe.state
        effective_enabled = bool(probe.enabled)
        if effective_user_disabled and effective_state == "unconfigured":
            effective_state = "user_disabled"
            effective_enabled = False
        if probe.os_user_disabled:
            effective_state = "user_disabled"
            effective_enabled = False

        next_run = (
            compute_next_run_at_bj(
                now_utc=now_utc or self.now_utc_factory(),
                hour=probe.hour,
                minute=probe.minute,
                iso_weekdays=probe.iso_weekdays,
                tz_name=probe.timezone,
            )
            if (effective_enabled and probe.rule_verified)
            else None
        )
        legacy_hint = (
            f"检测到已停用的旧版调度单元（{', '.join(probe.legacy_disabled_units)}），不影响当前 Mino 定时任务运行，可按需清理。"
            if probe.legacy_disabled_units
            else None
        )
        return {
            "host": probe.host,
            "platform": probe.platform_name or platform.system().lower(),
            "backend": probe.backend,
            "enabled": effective_enabled,
            "state": effective_state,
            "user_disabled": effective_user_disabled,
            "unit_id": probe.unit_id,
            "timezone": probe.timezone,
            "hour": probe.hour,
            "minute": probe.minute,
            "iso_weekdays": list(probe.iso_weekdays),
            "rule_verified": bool(probe.rule_verified),
            "next_run_at_bj": next_run,
            "offline_limitations": OFFLINE_LIMITATIONS_SUMMARY,
            "conflict_units": list(probe.conflict_units),
            "legacy_disabled_units": list(probe.legacy_disabled_units),
            "legacy_cleanup_hint": legacy_hint,
            "last_error": last_error if last_error is not None else probe.error,
            "unit_path": probe.unit_path,
        }

    def get_status(
        self,
        *,
        now_utc: Optional[datetime] = None,
        persist_state: bool = False,
    ) -> dict[str, Any]:
        local = self._local_state()
        probe = self.backend.probe()
        payload = self._format_status(
            probe,
            local_user_disabled=bool((local or {}).get("user_disabled", False)),
            last_error=probe.error or (local or {}).get("last_error") if not probe.enabled else None,
            now_utc=now_utc,
        )
        if persist_state:
            self._save_state(payload)
        return payload

    def enable_daily_nav(self, *, now_utc: Optional[datetime] = None) -> dict[str, Any]:
        probe = self.backend.enable_daily_nav()
        payload = self._format_status(
            probe,
            local_user_disabled=False,
            last_error=probe.error,
            now_utc=now_utc,
        )
        self._save_state(payload)
        return {
            "success": bool(payload["enabled"]),
            "action": "enabled" if payload["enabled"] else "enable_failed",
            "schedule": payload,
        }

    def disable_daily_nav(self, *, now_utc: Optional[datetime] = None) -> dict[str, Any]:
        local = self._local_state()
        prior_local_disabled = bool((local or {}).get("user_disabled", False))
        probe = self.backend.disable_daily_nav()
        disable_succeeded = (
            (not probe.enabled)
            and (probe.error is None)
            and (probe.state in {"user_disabled", "unconfigured"})
        )
        if disable_succeeded:
            payload = self._format_status(
                probe,
                local_user_disabled=True,
                last_error=None,
                now_utc=now_utc,
            )
            payload["disable_requested"] = True
            self._save_state(payload)
            return {
                "success": True,
                "action": "disabled",
                "schedule": payload,
            }

        err_msg = probe.error or "disable failed: OS scheduler unit remains active"
        payload = self._format_status(
            probe,
            local_user_disabled=prior_local_disabled,
            last_error=err_msg,
            now_utc=now_utc,
        )
        payload["disable_requested"] = True
        self._save_state(payload)
        return {
            "success": False,
            "action": "disable_failed",
            "error": err_msg,
            "schedule": payload,
        }

    def ensure_daily_nav_schedule_on_first_account(
        self,
        *,
        account_id: str,
        nav_enabled: bool,
        is_first_nav_eligible_account: bool = True,
        config_file: Optional[Path] = None,
        storage_backend: str = "sqlite",
        now_utc: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Zero-config single-task daily NAV enable hook on account creation.

        - Checks ``nav_enabled``, ``is_first_nav_eligible_account``, ``user_disabled``, and
          ``legacy_conflict`` BEFORE ever modifying ``nav.accounts`` YAML.
        - Never re-enables if user manually disabled (locally or on OS side).
        - Never registers duplicates if already enabled & healthy.
        - Never blocks account creation when config write, probe, or OS scheduler enable fails.
        - Never silently rewrites explicit ``nav.accounts`` (including template ``demo``).
        """
        try:
            local = self._local_state()
            local_disabled = bool((local or {}).get("user_disabled", False))
            probe = self.backend.probe()
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__
            return {
                "action": "schedule_probe_failed",
                "error": err_msg,
                "manual_enable_hint": "mino admin schedule enable",
                "scope_action": "skipped_due_to_probe_error",
                "scope_warning": err_msg,
            }

        if not nav_enabled:
            scope_info = _inspect_nav_accounts_scope(account_id=account_id, config_file=config_file)
            payload = self._format_status(probe, local_user_disabled=local_disabled, now_utc=now_utc)
            return {"action": "skipped_nav_disabled", "schedule": payload, **scope_info}

        if local_disabled or probe.os_user_disabled or probe.state == "user_disabled":
            scope_info = _inspect_nav_accounts_scope(account_id=account_id, config_file=config_file)
            payload = self._format_status(probe, local_user_disabled=True, now_utc=now_utc)
            try:
                self._save_state(payload)
            except Exception:
                pass
            return {"action": "skipped_user_disabled", "schedule": payload, **scope_info}

        if probe.state == "legacy_conflict":
            scope_info = _inspect_nav_accounts_scope(account_id=account_id, config_file=config_file)
            payload = self._format_status(probe, local_user_disabled=False, now_utc=now_utc)
            try:
                self._save_state(payload)
            except Exception:
                pass
            return {"action": "blocked_legacy_conflict", "schedule": payload, **scope_info}

        if is_first_nav_eligible_account:
            try:
                scope_result = _check_and_maybe_register_nav_accounts(
                    account_id=account_id,
                    config_file=config_file,
                    storage_backend=storage_backend,
                )
            except Exception as exc:
                err_msg = str(exc) or exc.__class__.__name__
                scope_result = {
                    "scope_action": "config_write_failed",
                    "scope_warning": f"config_write_error: {err_msg}",
                }
            if scope_result.get("scope_action") in {
                "config_write_failed",
                "config_unreadable",
                "config_invalid",
                "config_not_present",
            }:
                action_code = str(scope_result["scope_action"])
                payload = self._format_status(
                    probe,
                    local_user_disabled=False,
                    last_error=str(scope_result.get("scope_warning") or action_code),
                    now_utc=now_utc,
                )
                try:
                    self._save_state(payload)
                except Exception:
                    pass
                return {
                    "action": action_code,
                    "schedule": payload,
                    "account_in_nav_scope": None,
                    "schedule_unit_state": payload["state"],
                    "effective_for_account": False,
                    "manual_enable_hint": "mino admin schedule enable",
                    **scope_result,
                }
        else:
            scope_result = _inspect_nav_accounts_scope(account_id=account_id, config_file=config_file)

        if probe.enabled and probe.state in {"enabled_healthy", "legacy_disabled_present"}:
            payload = self._format_status(probe, local_user_disabled=False, now_utc=now_utc)
            try:
                self._save_state(payload)
            except Exception:
                pass
            return {"action": "already_configured", "schedule": payload, **scope_result}

        if not is_first_nav_eligible_account:
            payload = self._format_status(probe, local_user_disabled=False, now_utc=now_utc)
            return {"action": "skipped_not_first_account", "schedule": payload, **scope_result}

        # Attempt zero-config single-task enable; catch any exception so account creation NEVER fails!
        try:
            after_probe = self.backend.enable_daily_nav()
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__
            payload = self._format_status(
                probe,
                local_user_disabled=False,
                last_error=err_msg,
                now_utc=now_utc,
            )
            try:
                self._save_state(payload)
            except Exception:
                pass
            return {
                "action": "enable_failed",
                "schedule": payload,
                "manual_enable_hint": "mino admin schedule enable",
                **scope_result,
            }

        payload = self._format_status(
            after_probe,
            local_user_disabled=False,
            last_error=after_probe.error,
            now_utc=now_utc,
        )
        try:
            self._save_state(payload)
        except Exception:
            pass
        return {
            "action": "enabled" if payload["enabled"] else "enable_failed",
            "schedule": payload,
            **({"manual_enable_hint": "mino admin schedule enable"} if not payload["enabled"] else {}),
            **scope_result,
        }
