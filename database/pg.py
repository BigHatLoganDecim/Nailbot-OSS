"""Sync SQLAlchemy engine for Postgres (slot source of truth).

Flask + telebot are sync. Spec wants async later; P0 does not rewrite the bot stack.
If DATABASE_URL uses postgresql+asyncpg:// it is rewritten to +psycopg.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from urllib.parse import urlparse

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

log = logging.getLogger("nailbot.pg")

_engine: Engine | None = None
_Session: sessionmaker[Session] | None = None
# Aiven Free снимает DNS, если в консоль давно не входили. SQL-тик это не
# сбрасывает. Флаг — один крик на эпизод, не каждые 45 с.
_pg_down = False
_alert_sender: Callable[[str], None] | None = None


def _clean(value: str | None) -> str:
    if not value:
        return ""
    return value.strip().strip('"').strip("'")


def database_url() -> str:
    return _clean(os.getenv("DATABASE_URL", ""))


def database_host() -> str:
    """Hostname only. Password stays out of logs and Telegram."""
    url = database_url()
    if not url:
        return ""
    try:
        return urlparse(url).hostname or ""
    except Exception:
        return ""


def set_pg_alert_sender(fn: Callable[[str], None] | None) -> None:
    global _alert_sender
    _alert_sender = fn


def reset_pg_alert_state() -> None:
    global _pg_down
    _pg_down = False


def _scrub_secret(text: str) -> str:
    return re.sub(r"://[^/\s:@]+:[^@\s/]+@", "://", text or "")


def note_pg_reachability(ok: bool, err: str = "") -> str | None:
    """One Telegram text per down edge and per recovery. None if nothing new.

    Returns the text even when no sender is registered, so tests can see the edge.
    The down flag flips only after a successful handoff (or when there is no sender).
    """
    global _pg_down
    if ok:
        if not _pg_down:
            return None
        text = "✅ Postgres снова доступен"
    else:
        if not database_url() or _pg_down:
            return None
        host = database_host() or "postgres"
        detail = _scrub_secret(err or "unknown").replace("\n", " ")[:400]
        text = f"⚠️ Postgres недоступен ({host}): {detail}"
    if not _handoff_pg_alert(text):
        return None
    _pg_down = not ok
    return text


def _handoff_pg_alert(text: str) -> bool:
    if _pg_down:
        log.info(text)
    else:
        log.error(text)
    fn = _alert_sender
    if fn is None:
        return True
    try:
        fn(text)
        return True
    except Exception as e:
        log.warning("postgres alert send: %s", e)
        return False


def normalize_db_url(url: str) -> str:
    if url.startswith("postgresql+asyncpg://"):
        return "postgresql+psycopg://" + url.split("://", 1)[1]
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.split("://", 1)[1]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.split("://", 1)[1]
    return url


def hold_minutes() -> int:
    try:
        return max(1, min(30, int(_clean(os.getenv("HOLD_MINUTES", "5")) or "5")))
    except ValueError:
        return 5


def prepay_enabled() -> bool:
    return _clean(os.getenv("PREPAY", "false")).lower() in ("1", "true", "yes", "on")


def google_credentials_present() -> bool:
    return bool(_clean(os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "")))


def google_enabled() -> bool:
    # По умолчанию пишем в Calendar, если есть ключ. false — только явный запрет.
    raw = _clean(os.getenv("GOOGLE_ENABLED", "true")).lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def pg_enabled() -> bool:
    return bool(database_url())


def inbound_calendar_sync_enabled() -> bool:
    """Google — проекция. Не затягивать события календаря в записи, пока слоты в Postgres."""
    return not pg_enabled()


def calendar_write_enabled() -> bool:
    """Always mirror bookings to Google when the service-account JSON is set."""
    return google_credentials_present()


def init_pg() -> bool:
    """Create engine if DATABASE_URL is set. Returns True when Postgres is the slot SoT."""
    global _engine, _Session
    url = database_url()
    if not url:
        log.warning(
            "DATABASE_URL не задан — слоты остаются на SQLite/Calendar. "
            "P0 SoT выключен."
        )
        return False
    url = normalize_db_url(url)
    # Aiven Free max_connections=20, часть занимает сам Aiven.
    # На деплое коротко живут два процесса: 2+2 остаётся внутри лимита.
    _engine = create_engine(url, pool_pre_ping=True, pool_size=2, max_overflow=2)
    _Session = sessionmaker(_engine, expire_on_commit=False)
    log.info(
        "Postgres slot SoT on | HOLD_MINUTES=%s PREPAY=%s GOOGLE_ENABLED=%s",
        hold_minutes(), prepay_enabled(), google_enabled(),
    )
    return True


def get_engine() -> Engine:
    if _engine is None:
        raise RuntimeError("Postgres не инициализирован (нет DATABASE_URL)")
    return _engine


@contextmanager
def session_scope() -> Iterator[Session]:
    if _Session is None:
        raise RuntimeError("Postgres не инициализирован (нет DATABASE_URL)")
    session = _Session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def ping_pg_detail() -> tuple[bool, str]:
    """(ok, error). error is '' on success; 'engine_none' or exception text on fail."""
    if _engine is None:
        if database_url():
            try:
                init_pg()
            except Exception as e:
                log.warning("postgres init retry failed: %s", e)
                note_pg_reachability(False, str(e))
                return False, str(e)
        if _engine is None:
            return False, "engine_none"
    try:
        with _engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        note_pg_reachability(True, "")
        return True, ""
    except Exception as e:
        log.warning("postgres ping failed: %s", e)
        note_pg_reachability(False, str(e))
        return False, str(e)


def ping_pg() -> bool:
    ok, _err = ping_pg_detail()
    return ok
