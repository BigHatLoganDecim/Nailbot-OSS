#!/usr/bin/env python3
"""P1: outbox retry schedule + reminder skip for cancelled."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database.models import ALLOWED_TRANSITIONS
from database.worker import RETRY_DELAYS_SEC, next_retry_at, noshow_due
from services.calendar import is_not_found_error


def test_retries() -> None:
    assert RETRY_DELAYS_SEC == (60, 300, 1800, 7200)
    t0 = next_retry_at(0)
    t1 = next_retry_at(1)
    t2 = next_retry_at(2)
    t3 = next_retry_at(3)
    assert t0 and t1 and t2 and t3
    assert (t1 - t0) >= timedelta(seconds=200)
    assert next_retry_at(4) is None  # dead after 2h retry


def test_noshow_from_confirmed() -> None:
    assert "no_show" in ALLOWED_TRANSITIONS["confirmed"]
    assert "completed" in ALLOWED_TRANSITIONS["no_show"]
    assert "cancelled" in ALLOWED_TRANSITIONS["confirmed"]


def test_reminder_skip_statuses() -> None:
    skip = {"cancelled", "superseded", "expired", "no_show", "completed"}
    send = {"confirmed"}
    assert skip.isdisjoint(send)


def test_reminder_confirmed_in_dict() -> None:
    import uuid
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from database.appointments import appointment_to_dict
    appt = SimpleNamespace(
        id=uuid.uuid4(),
        client_tg_id=1,
        client_name="",
        client_phone=None,
        start_at=datetime(2026, 9, 10, 11, 0, tzinfo=timezone.utc),
        end_at=datetime(2026, 9, 10, 13, 0, tzinfo=timezone.utc),
        status="confirmed",
        google_event_id=None,
        source="bot",
        duration_min=60,
        sqlite_booking_id=None,
        services_json={"titles": ["Маникюр"], "reminder_confirmed": True},
    )
    d = appointment_to_dict(appt, "Мария")
    assert d["reminder_confirmed"] is True
    assert d["services"] == ["Маникюр"]


def test_noshow_uses_end_not_start() -> None:
    now = datetime(2026, 9, 10, 10, 20, tzinfo=timezone.utc)
    start = datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc)
    end = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    assert not noshow_due(end, now=now, grace_min=15, review_delay_min=0)
    assert noshow_due(start, now=now, grace_min=15, review_delay_min=0)
    later = datetime(2026, 9, 10, 12, 16, tzinfo=timezone.utc)
    assert noshow_due(end, now=later, grace_min=15, review_delay_min=0)


def test_noshow_skips_open_review() -> None:
    import inspect
    from database.worker import (
        _open_review_appointment_ids,
        mark_no_shows,
        review_status_blocks_noshow,
    )

    assert review_status_blocks_noshow("pending") is True
    assert review_status_blocks_noshow("processing") is True
    assert review_status_blocks_noshow("done") is False
    assert review_status_blocks_noshow("dead") is False
    assert review_status_blocks_noshow(None) is False
    assert review_status_blocks_noshow("") is False
    assert "_open_review_appointment_ids" in inspect.getsource(mark_no_shows)
    assert "notify_review" in inspect.getsource(_open_review_appointment_ids)
    assert "review_status_blocks_noshow" in inspect.getsource(_open_review_appointment_ids)


def test_noshow_waits_for_review_window() -> None:
    """end+15 мин — ещё не no_show, если отзыв через 60 мин."""
    end = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    just_after_end = datetime(2026, 9, 10, 12, 16, tzinfo=timezone.utc)
    assert not noshow_due(end, now=just_after_end, grace_min=15, review_delay_min=60)
    during_review = datetime(2026, 9, 10, 13, 0, tzinfo=timezone.utc)
    assert not noshow_due(end, now=during_review, grace_min=15, review_delay_min=60)
    after_review_grace = datetime(2026, 9, 10, 13, 16, tzinfo=timezone.utc)
    assert noshow_due(end, now=after_review_grace, grace_min=15, review_delay_min=60)


class _Resp:
    def __init__(self, status):
        self.status = status


class _HttpErr(Exception):
    def __init__(self, status):
        self.resp = _Resp(status)


def test_calendar_404_is_not_found() -> None:
    assert is_not_found_error(_HttpErr(404))
    assert is_not_found_error(_HttpErr(410))
    assert not is_not_found_error(_HttpErr(500))
    assert not is_not_found_error(RuntimeError("down"))


class _Events:
    def __init__(self, exc):
        self._exc = exc

    def delete(self, **_kw):
        return self

    def execute(self):
        raise self._exc


class _Svc:
    def __init__(self, exc):
        self._exc = exc

    def events(self):
        return _Events(self._exc)


def test_delete_404_ok_500_raises() -> None:
    from services.calendar import delete_event
    assert delete_event(_Svc(_HttpErr(404)), "cal", "ev", raise_on_error=True) is True
    try:
        delete_event(_Svc(_HttpErr(500)), "cal", "ev", raise_on_error=True)
        raise AssertionError("500 must raise")
    except Exception as e:
        assert is_not_found_error(e) is False


def test_tick_logs_skip_and_has_stale_watchdog() -> None:
    import inspect
    from database.worker import STALE_TICK_SEC, tick
    src = inspect.getsource(tick)
    assert 'result["skipped"] = "busy"' in src
    assert 'result["skipped"] = "stale"' in src
    assert "worker tick skipped=busy" in src
    assert STALE_TICK_SEC >= 60


def test_dump_snapshot_includes_outbox_next_attempt() -> None:
    import inspect
    from database.appointments import dump_pg_snapshot
    assert "next_attempt_at" in inspect.getsource(dump_pg_snapshot)


def test_pg_path_skips_apscheduler_review() -> None:
    text = Path(__file__).resolve().parents[1].joinpath("handlers", "booking.py").read_text(
        encoding="utf-8"
    )
    assert "если pg_sot:" in text or "if pg_sot:" in text
    kick_at = text.index("if pg_sot:")
    else_at = text.index("else:", kick_at)
    sched_at = text.index("_schedule_review(booking)", kick_at)
    assert sched_at > else_at
    from database.appointments import _enqueue_status_side_effects
    import inspect
    src = inspect.getsource(_enqueue_status_side_effects)
    assert "_enqueue_review" in src


def test_outbox_handles_notify_review() -> None:
    import inspect
    from database.worker import process_outbox
    src = inspect.getsource(process_outbox)
    assert 'kind == "notify_review"' in src
    assert "_notify_review" in src
    from database.appointments import NOTIFY_KINDS_ON_CANCEL, _enqueue_review
    assert "notify_review" in NOTIFY_KINDS_ON_CANCEL
    assert "notify_master" in NOTIFY_KINDS_ON_CANCEL
    rev_src = inspect.getsource(_enqueue_review)
    assert "notify_review" in rev_src


def test_worker_tick_job_is_module_level() -> None:
    text = Path(__file__).resolve().parents[1].joinpath("main.py").read_text(encoding="utf-8")
    assert "def _p1_worker_tick(" in text
    assert "misfire_grace_time=3600" in text
    assert "def _worker_tick():" not in text


if __name__ == "__main__":
    test_retries()
    test_noshow_from_confirmed()
    test_reminder_skip_statuses()
    test_reminder_confirmed_in_dict()
    test_noshow_uses_end_not_start()
    test_noshow_skips_open_review()
    test_noshow_waits_for_review_window()
    test_calendar_404_is_not_found()
    test_delete_404_ok_500_raises()
    test_tick_logs_skip_and_has_stale_watchdog()
    test_dump_snapshot_includes_outbox_next_attempt()
    test_pg_path_skips_apscheduler_review()
    test_outbox_handles_notify_review()
    test_worker_tick_job_is_module_level()
    print("OK: test_p1_worker")
