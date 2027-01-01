#!/usr/bin/env python3
"""Планка A: inbound Google off, income, protected cron, vacation overlay."""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_inbound_sync_xor_pg() -> None:
    from database.pg import inbound_calendar_sync_enabled, pg_enabled
    assert inbound_calendar_sync_enabled() is (not pg_enabled())


def test_protected_scheduler_jobs() -> None:
    from handlers.admin import PROTECTED_SCHEDULER_JOB_IDS
    assert "p1_worker_tick" in PROTECTED_SCHEDULER_JOB_IDS
    assert "backup_evening" in PROTECTED_SCHEDULER_JOB_IDS
    assert "reminder_abc" not in PROTECTED_SCHEDULER_JOB_IDS


def test_master_reschedule_hour_keeps_message_date() -> None:
    from handlers.master import parse_master_reschedule_time

    assert parse_master_reschedule_time("mr:t:14") == (None, 14)
    assert parse_master_reschedule_time("mr:t:2026-10-06:14") == ("2026-10-06", 14)
    assert parse_master_reschedule_time("mr:t:2026-10-06:9") == ("2026-10-06", 9)
    assert parse_master_reschedule_time("mr:t:nope:14") == (None, None)
    assert parse_master_reschedule_time("mr:t:14:00") == (None, None)
    assert parse_master_reschedule_time("mr:d:2026-10-06") == (None, None)
    text = Path(__file__).resolve().parents[1].joinpath("handlers", "master.py").read_text(
        encoding="utf-8"
    )
    assert 'callback_data=f"mr:t:{day.isoformat()}:{h}"' in text


def test_master_reschedule_refuses_zero_tg() -> None:
    from handlers.master import master_reschedule_client_tg
    assert master_reschedule_client_tg({"client_tg_id": 100000001}) == 100000001
    assert master_reschedule_client_tg({"client_tg_id": 0}) == 0
    assert master_reschedule_client_tg({"client_tg_id": None}) == 0
    assert master_reschedule_client_tg({}) == 0
    assert master_reschedule_client_tg(None) == 0


def test_income_excludes_noshow_and_held() -> None:
    from handlers.master import INCOME_STATUSES, income_from_appointment_rows
    assert "no_show" not in INCOME_STATUSES
    assert "held" not in INCOME_STATUSES
    rows = [
        {"status": "confirmed", "services": ["Маникюр"]},
        {"status": "no_show", "services": ["Маникюр"]},
        {"status": "held", "services": ["Маникюр"]},
        {"status": "completed", "services": ["Педикюр"]},
    ]
    out = income_from_appointment_rows(rows, lambda titles: 1000)
    assert out["visits"] == 2
    assert out["total"] == 2000


def test_closed_dates_empty_without_rows() -> None:
    from database.appointments import closed_dates
    from database.pg import pg_enabled
    if not pg_enabled():
        assert closed_dates("Мария", date(2026, 10, 1), date(2026, 10, 31)) == set()


def test_dump_snapshot_off_without_url() -> None:
    from database.appointments import dump_pg_snapshot
    from database.pg import pg_enabled
    if not pg_enabled():
        snap = dump_pg_snapshot()
        assert snap.get("ok") is False


def test_worker_notify_master_kind() -> None:
    import inspect
    from database import worker
    src = inspect.getsource(worker.process_outbox)
    assert 'kind == "notify_master"' in src
    assert "_notify_master" in src
    master_src = inspect.getsource(worker._notify_master)
    assert "bot.send_message" in master_src
    assert "_MASTER_NEEDS_CONFIRMED" in master_src or "confirmed" in master_src


def test_aiven_pool_and_scheduler_heal() -> None:
    root = Path(__file__).resolve().parents[1]
    pg = (root / "database" / "pg.py").read_text(encoding="utf-8")
    assert "pool_size=2, max_overflow=2" in pg
    assert "note_pg_reachability" in pg
    worker = (root / "database" / "worker.py").read_text(encoding="utf-8")
    assert "ping_pg_detail()" in worker
    main = (root / "main.py").read_text(encoding="utf-8")
    assert '_REQUIRED_JOB_IDS = (\n    "idle_check",\n    "birthday_check",\n    "p1_worker_tick",\n    "backup_evening",\n)' in main
    assert "_ensure_recurring_jobs()" in main


def test_pg_alert_once_per_episode() -> None:
    import os

    import database.pg as pg

    old_url = os.environ.get("DATABASE_URL")
    old_sender = pg._alert_sender
    os.environ["DATABASE_URL"] = (
        "postgresql+psycopg://test_user:s3cret-pass@pg-example.f.aivencloud.com:12345/defaultdb"
    )
    sent: list[str] = []

    def sender(text: str) -> None:
        sent.append(text)

    pg.set_pg_alert_sender(sender)
    pg.reset_pg_alert_state()
    try:
        err = (
            "failed to resolve host pg-example.f.aivencloud.com: "
            "postgresql+psycopg://test_user:s3cret-pass@pg-example.f.aivencloud.com:12345/defaultdb"
        )
        first = pg.note_pg_reachability(False, err)
        second = pg.note_pg_reachability(False, err)
        assert first is not None
        assert second is None
        assert sent == [first]
        assert "s3cret-pass" not in first
        assert "pg-example.f.aivencloud.com" in first
        assert "Postgres недоступен" in first
        back = pg.note_pg_reachability(True, "")
        assert back is not None
        assert "снова доступен" in back
        assert pg.note_pg_reachability(True, "") is None
        assert len(sent) == 2

        def boom(_text: str) -> None:
            raise RuntimeError("telegram down")

        pg.set_pg_alert_sender(boom)
        missed = pg.note_pg_reachability(False, "resolve failed")
        assert missed is None
        assert pg._pg_down is False
        pg.set_pg_alert_sender(sender)
        retried = pg.note_pg_reachability(False, "resolve failed")
        assert retried is not None
        assert "s3cret-pass" not in retried
    finally:
        pg.set_pg_alert_sender(old_sender)
        pg.reset_pg_alert_state()
        if old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = old_url


def test_backup_kicks_outbox() -> None:
    text = Path(__file__).resolve().parents[1].joinpath("handlers", "admin.py").read_text(
        encoding="utf-8"
    )
    assert "kick_outbox" in text
    assert "backup outbox kick" in text


if __name__ == "__main__":
    test_inbound_sync_xor_pg()
    test_protected_scheduler_jobs()
    test_master_reschedule_hour_keeps_message_date()
    test_master_reschedule_refuses_zero_tg()
    test_income_excludes_noshow_and_held()
    test_closed_dates_empty_without_rows()
    test_dump_snapshot_off_without_url()
    test_worker_notify_master_kind()
    test_aiven_pool_and_scheduler_heal()
    test_pg_alert_once_per_episode()
    test_backup_kicks_outbox()
    print("OK: test_plan_a")
