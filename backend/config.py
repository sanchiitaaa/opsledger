"""Application settings and time helpers."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

APP_TIMEZONE = ZoneInfo("Asia/Kolkata")
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
POLICIES_DIR = Path(__file__).resolve().parent.parent / "policies"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
OPERATION_TTL_MINUTES = 15
HIGH_VALUE_THRESHOLD_PAISE = 2_500_000  # Rs 25,000.00
VELOCITY_MAX_REFUNDS = 3
VELOCITY_WINDOW_DAYS = 30
MAX_AGENT_STEPS = 6
AGENT_WALL_CLOCK_SECONDS = 30.0
LLM_TIMEOUT_MS = 15_000
LLM_MAX_RETRIES = 2
SESSION_MAX_TURNS = 12
CHAT_RATE_LIMIT_PER_MINUTE = 30
GATEWAY_MAX_ATTEMPTS = 3
GATEWAY_RETRY_BACKOFFS: tuple[float, ...] = (0.5, 1.0)

load_dotenv()


def now_ist() -> datetime:
    """Return current timezone-aware timestamp in Asia/Kolkata."""
    return datetime.now(APP_TIMEZONE)


def now_ist_iso() -> str:
    """Return current IST timestamp formatted as ISO-8601."""
    return now_ist().isoformat()


def today_ist() -> date:
    """Return current calendar date in Asia/Kolkata."""
    return now_ist().date()


def parse_iso_date(value: str) -> date:
    """Parse and strictly validate a YYYY-MM-DD date string."""
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid ISO date '{value}'. Expected YYYY-MM-DD.") from exc


def resolve_sqlite_path(database_url: str) -> Path:
    """Convert a sqlite:/// URL into a filesystem Path."""
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        raise ValueError(
            f"Unsupported DATABASE_URL '{database_url}'. Only sqlite:/// URLs are supported."
        )
    raw_path = database_url[len(prefix) :]
    if not raw_path or raw_path == ":memory:":
        raise ValueError("File-backed sqlite:/// path is required for OpsLedger.")
    return Path(raw_path).resolve()


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings loaded from environment variables."""

    gemini_api_key: str
    gemini_model: str
    database_url: str
    db_path: Path
    ledger_date_override: date | None


def load_settings() -> Settings:
    """Load settings from the environment without requiring any API key."""
    database_url = os.getenv("DATABASE_URL", "sqlite:///./opsledger.db").strip()
    raw_ledger_date = os.getenv("LEDGER_DATE", "").strip()
    ledger_date_override = parse_iso_date(raw_ledger_date) if raw_ledger_date else None
    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "").strip(),
        database_url=database_url,
        db_path=resolve_sqlite_path(database_url),
        ledger_date_override=ledger_date_override,
    )
