"""Installed Linux unit identities shared by rendering, migration guards, and upgrades."""

SERVICE_NAME = "mino-nav-daily.service"
TIMER_NAME = "mino-nav-daily.timer"
EVENING_SERVICE_NAME = "mino-futu-evening.service"
EVENING_TIMER_NAME = "mino-futu-evening.timer"
CASH_FLOW_SERVICE_NAME = "mino-cash-flow-scan.service"
CASH_FLOW_TIMER_NAME = "mino-cash-flow-scan.timer"
API_SERVICE_NAME = "mino-api.service"
QUALITY_SERVICE_NAME = "mino-quality-refresh.service"
QUALITY_TIMER_NAME = "mino-quality-refresh.timer"
RECEIPT_SERVICE_NAME = "mino-receipt-dispatch.service"
RECEIPT_TIMER_NAME = "mino-receipt-dispatch.timer"
HOLDINGS_EVENT_SERVICE_NAME = "mino-holdings-event-listener.service"
FEISHU_PREFLIGHT_SERVICE_NAME = "mino-feishu-preflight.service"
SQLITE_BACKUP_SERVICE_NAME = "mino-sqlite-backup.service"
SQLITE_BACKUP_TIMER_NAME = "mino-sqlite-backup.timer"
SCHEDULE_LOCK_FILE = "/var/lock/mino-scheduled.lock"
QUALITY_LOCK_FILE = "/var/lock/mino-quality.lock"
RECEIPT_LOCK_FILE = "/var/lock/mino-receipts.lock"
SQLITE_BACKUP_LOCK_FILE = "/var/lock/mino-sqlite-backup.lock"

WEB_SERVICE_NAME = "mino-web.service"
OPTIONAL_SERVICES = (WEB_SERVICE_NAME,)

SERVICES = (API_SERVICE_NAME, HOLDINGS_EVENT_SERVICE_NAME)
TIMERS = (
    TIMER_NAME,
    EVENING_TIMER_NAME,
    CASH_FLOW_TIMER_NAME,
    QUALITY_TIMER_NAME,
    RECEIPT_TIMER_NAME,
)
OPTIONAL_TIMERS = (SQLITE_BACKUP_TIMER_NAME,)
JOBS = (
    SERVICE_NAME,
    EVENING_SERVICE_NAME,
    CASH_FLOW_SERVICE_NAME,
    QUALITY_SERVICE_NAME,
    RECEIPT_SERVICE_NAME,
)
OPTIONAL_JOBS = (SQLITE_BACKUP_SERVICE_NAME,)
JOB_LOCKS = (
    SCHEDULE_LOCK_FILE,
    QUALITY_LOCK_FILE,
    RECEIPT_LOCK_FILE,
)
OPTIONAL_JOB_LOCKS = (SQLITE_BACKUP_LOCK_FILE,)

# Legacy portfolio-management systemd identities kept strictly for fail-closed
# dual-service conflict detection during installation, migration, and activation.
LEGACY_SERVICES = (
    "portfolio-management-api.service",
    "portfolio-holdings-event-listener.service",
)
LEGACY_OPTIONAL_SERVICES = ("portfolio-web.service",)
LEGACY_TIMERS = (
    "portfolio-nav-daily.timer",
    "portfolio-futu-evening.timer",
    "portfolio-cash-flow-scan.timer",
    "portfolio-quality-refresh.timer",
    "portfolio-receipt-dispatch.timer",
)
LEGACY_OPTIONAL_TIMERS = ("portfolio-sqlite-backup.timer",)
LEGACY_JOBS = (
    "portfolio-nav-daily.service",
    "portfolio-futu-evening.service",
    "portfolio-cash-flow-scan.service",
    "portfolio-quality-refresh.service",
    "portfolio-receipt-dispatch.service",
    "portfolio-feishu-preflight.service",
)
LEGACY_OPTIONAL_JOBS = ("portfolio-sqlite-backup.service",)
LEGACY_JOB_LOCKS = (
    "/var/lock/portfolio-management-scheduled.lock",
    "/var/lock/portfolio-management-quality.lock",
    "/var/lock/portfolio-management-receipts.lock",
)
LEGACY_OPTIONAL_JOB_LOCKS = ("/var/lock/portfolio-management-sqlite-backup.lock",)
LEGACY_ALL_UNITS = (
    *LEGACY_SERVICES,
    *LEGACY_OPTIONAL_SERVICES,
    *LEGACY_TIMERS,
    *LEGACY_OPTIONAL_TIMERS,
    *LEGACY_JOBS,
    *LEGACY_OPTIONAL_JOBS,
)
