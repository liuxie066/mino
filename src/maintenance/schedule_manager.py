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


def _parse_systemd_env_lines(service_lines: Sequence[str]) -> dict[str, str]:
    env_map: dict[str, str] = {}
    for ln in service_lines:
        if not ln.startswith("Environment="):
            continue
        rhs = ln.split("=", 1)[1].strip()
        try:
            parts = shlex.split(rhs)
        except ValueError:
            parts = [rhs.strip('"').strip("'")]
        for part in parts:
            if "=" in part:
                k, _, v = part.partition("=")
                env_map[k.strip()] = v.strip()
    return env_map


def _parse_systemd_env_files(service_lines: Sequence[str]) -> tuple[dict[str, str], list[str]]:
    """Read systemd ``EnvironmentFile=`` directives (overrides inline ``Environment=``).

    Returns ``(file_env_map, unreadable_paths)``. Required or optional files that cannot be
    read are reported in ``unreadable_paths`` so callers can distinguish unverifiable
    ownership (``unknown``) from explicit mismatch (``registered_broken``).
    """
    env_map: dict[str, str] = {}
    unreadable: list[str] = []
    for ln in service_lines:
        if not ln.startswith("EnvironmentFile="):
            continue
        raw = ln.split("=", 1)[1].strip()
        if not raw:
            continue
        optional = raw.startswith("-")
        path_str = raw[1:].strip() if optional else raw
        try:
            parts = shlex.split(path_str)
            path_str = parts[0] if parts else path_str
        except ValueError:
            path_str = path_str.strip('"').strip("'")
        p = Path(path_str)
        try:
            content = p.read_text(encoding="utf-8")
        except OSError:
            if not optional or p.exists():
                unreadable.append(path_str)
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
    return env_map, unreadable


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
            tok_path = Path(tok)
            try:
                if _has_broken_symlink(tok_path):
                    broken_err = f"systemd service ExecStart script symlink is broken: {tok}"
                    continue
                tok_exists = tok_path.exists()
                exp_exists = expected_script.exists()
                if tok_exists and exp_exists:
                    if tok_path.resolve(strict=True) == expected_script.resolve(strict=True):
                        return None
                elif tok == expected_str:
                    return None
                elif not tok_exists and not exp_exists:
                    if tok_path.resolve(strict=False) == expected_script.resolve(strict=False):
                        return None
            except PermissionError as exc:
                unverifiable_err = (
                    f"unable to read systemd service ExecStart script target ({tok}): {exc}; "
                    "instance ownership unknown"
                )
                continue
            except OSError:
                continue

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
    service_lines = [ln.strip() for ln in service_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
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
    exec_lines = [ln.split("=", 1)[1].strip() for ln in service_lines if ln.startswith("ExecStart=")]
    parsed_execs: list[list[str]] = []
    for cmd in exec_lines:
        try:
            parsed_execs.append(shlex.split(cmd))
        except ValueError:
            parsed_execs.append(cmd.split())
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
    inline_env = _parse_systemd_env_lines(service_lines)
    file_env, unreadable_env_files = _parse_systemd_env_files(service_lines)
    # Per systemd.exec(5), EnvironmentFile= overrides earlier inline Environment= assignments.
    effective_env = {**inline_env, **file_env}

    # Check explicit contradictions FIRST (known values that explicitly disagree with expected instance -> broken!)
    if expected_config_file is not None:
        actual_cfg = effective_env.get("MINO_CONFIG_FILE", "")
        if actual_cfg and actual_cfg != str(expected_config_file):
            return (
                f"systemd service MINO_CONFIG_FILE mismatch (expected {expected_config_file}, got {actual_cfg})",
                hour, minute, weekdays, tz_name, rule_verified,
            )
    if expected_data_dir is not None:
        actual_data = effective_env.get("MINO_DATA_DIR") or effective_env.get("MINO_DEFAULT_DATA_DIR") or ""
        if actual_data and actual_data != str(expected_data_dir):
            return (
                f"systemd service MINO_DATA_DIR mismatch (expected {expected_data_dir}, got {actual_data})",
                hour, minute, weekdays, tz_name, rule_verified,
            )

    # If an EnvironmentFile is unreadable, we cannot verify whether it overrides config/data dir -> ownership unknown!
    if unreadable_env_files and (expected_config_file is not None or expected_data_dir is not None):
        return (
            f"unable to read systemd EnvironmentFile ({', '.join(unreadable_env_files)}); instance ownership unknown",
            hour, minute, weekdays, tz_name, rule_verified,
        )

    # Otherwise check missing required env bindings (when no unreadable EnvironmentFile hides them)
    if expected_config_file is not None and not effective_env.get("MINO_CONFIG_FILE"):
        return (
            f"systemd service MINO_CONFIG_FILE mismatch (expected {expected_config_file}, got <missing>)",
            hour, minute, weekdays, tz_name, rule_verified,
        )
    if expected_data_dir is not None and not (
        effective_env.get("MINO_DATA_DIR") or effective_env.get("MINO_DEFAULT_DATA_DIR")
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
