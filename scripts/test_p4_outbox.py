#!/usr/bin/env python3
"""Прогон 4: outbox lock/SKIP LOCKED, upsert неактивной, delete ждёт event id.

Without DATABASE_URL: unit + fake session.
With DATABASE_URL: FOR UPDATE SKIP LOCKED на одной строке (не process_outbox —
чтобы не дренировать чужую очередь).
"""
from __future__ import annotations

import inspect
import sys
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

NOW = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)


class _Scalar:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)

    def first(self):
        return self._items[0] if self._items else None


class _FakeSession:
    def __init__(self, store: list):
        self.store = store

    def scalars(self, _stmt):
        processing = [r for r in self.store if r.status == "processing"]
        if processing:
            return _Scalar(processing)
        return _Scalar([r for r in self.store if r.status == "pending"])

    def get(self, _model, oid):
        return next((r for r in self.store if r.id == oid), None)

    def flush(self):
        pass


def _row(**kw):
    now = datetime.now(timezone.utc)
    base = dict(
        id=uuid.uuid4(),
        kind="notify_master",
        payload={"chat_id": 1, "text": "p4-once", "outcome": "cancelled"},
        status="pending",
        attempts=0,
        next_attempt_at=now - timedelta(seconds=1),
        created_at=now,
        last_error=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_claim_uses_skip_locked_and_shared_lock() -> None:
    from database.booking_service import kick_outbox
    from database.worker import process_outbox, tick

    src = inspect.getsource(process_outbox)
    assert "with_for_update" in src
    assert "skip_locked=True" in src
    assert "_outbox_lock" in src
    assert "WaitForUpsert" in src
    kick_src = inspect.getsource(kick_outbox)
    assert "process_outbox" in kick_src
    tick_src = inspect.getsource(tick)
    assert "process_outbox" in tick_src


def test_backfill_skips_done_and_dead() -> None:
    from database.appointments import enqueue_missing_calendar

    src = inspect.getsource(enqueue_missing_calendar)
    assert '"done"' in src
    assert '"dead"' in src
    assert "pending" in src
    assert "processing" in src


def test_upsert_should_write_skips_inactive() -> None:
    from database.worker import _upsert_should_write

    with patch("database.worker._appointment_status", return_value="confirmed"):
        assert _upsert_should_write({"appointment_id": str(uuid.uuid4())}) is True
    with patch("database.worker._appointment_status", return_value="cancelled"):
        assert _upsert_should_write({"appointment_id": str(uuid.uuid4())}) is False
    with patch("database.worker._appointment_status", return_value="superseded"):
        assert _upsert_should_write({"appointment_id": str(uuid.uuid4())}) is False
    assert _upsert_should_write({"summary": "block", "calendar_id": "cal"}) is True


def test_upsert_status_db_error_is_retry() -> None:
    """Сбой чтения статуса — не «не активна». Иначе upsert помечается done и календарь теряется."""
    from database.worker import _appointment_status, _upsert_should_write

    aid = str(uuid.uuid4())
    with patch("database.worker.session_scope", side_effect=RuntimeError("db down")):
        try:
            _appointment_status(aid)
        except RuntimeError as e:
            assert "db down" in str(e)
        else:
            raise AssertionError("status read must raise on db error")
        try:
            _upsert_should_write({"appointment_id": aid})
        except RuntimeError as e:
            assert "db down" in str(e)
        else:
            raise AssertionError("upsert must not treat a db error as inactive")
    assert _appointment_status("not-a-uuid") is None


def test_upsert_inactive_does_not_create_google() -> None:
    from database.worker import _calendar_api

    payload = {
        "appointment_id": str(uuid.uuid4()),
        "calendar_id": "cal",
        "start": "2026-09-15T10:00:00+00:00",
        "end": "2026-09-15T11:00:00+00:00",
        "summary": "ghost",
    }
    with (
        patch("database.worker._refresh_calendar_ids", side_effect=lambda p: dict(p)),
        patch("database.worker._appointment_status", return_value="cancelled"),
        patch("services.calendar.create_event") as create,
        patch("services.calendar.update_event") as update,
        patch("services.calendar.get_service") as gs,
        patch("database.worker.calendar_write_enabled", return_value=True),
        patch("database.appointments.set_google_event_id") as set_id,
    ):
        extra = _calendar_api("calendar_upsert", payload)
    assert extra == {}
    create.assert_not_called()
    update.assert_not_called()
    gs.assert_not_called()
    set_id.assert_not_called()


def test_delete_should_wait_deadline() -> None:
    from database.worker import DELETE_WAIT_DEADLINE_SEC, _delete_should_wait

    fresh = NOW - timedelta(seconds=60)
    old = NOW - timedelta(seconds=DELETE_WAIT_DEADLINE_SEC + 1)
    with patch("database.worker._upsert_still_open", return_value=True):
        assert _delete_should_wait("aid", "", created_at=fresh, now=NOW) is True
        assert _delete_should_wait("aid", "", created_at=old, now=NOW) is False
        assert _delete_should_wait("aid", "ev1", created_at=fresh, now=NOW) is False
    with patch("database.worker._upsert_still_open", return_value=False):
        assert _delete_should_wait("aid", "", created_at=fresh, now=NOW) is False


def test_delete_waits_while_upsert_in_flight() -> None:
    from database.worker import WaitForUpsert, _calendar_api

    payload = {"appointment_id": str(uuid.uuid4())}
    created = datetime.now(timezone.utc) - timedelta(seconds=10)
    with (
        patch("database.worker._refresh_calendar_ids", side_effect=lambda p: dict(p)),
        patch("database.worker._upsert_still_open", return_value=True),
        patch("services.calendar.delete_event") as delete,
        patch("services.calendar.get_service") as gs,
    ):
        try:
            _calendar_api("calendar_delete", payload, created_at=created)
            raise AssertionError("must wait for upsert")
        except WaitForUpsert:
            pass
        delete.assert_not_called()
        gs.assert_not_called()


def test_delete_noop_when_upsert_not_open() -> None:
    from database.worker import _calendar_api

    payload = {"appointment_id": str(uuid.uuid4())}
    with (
        patch("database.worker._refresh_calendar_ids", side_effect=lambda p: dict(p)),
        patch("database.worker._upsert_still_open", return_value=False),
        patch("services.calendar.delete_event") as delete,
    ):
        extra = _calendar_api("calendar_delete", payload, created_at=NOW)
    assert extra == {}
    delete.assert_not_called()


def test_fail_does_not_resurrect_done() -> None:
    from database.worker import _fail_or_retry_id, _finish_done

    row = _row(status="done", attempts=2)
    sess = _FakeSession([row])

    @contextmanager
    def scope():
        yield sess

    with patch("database.worker.session_scope", scope):
        assert _fail_or_retry_id(row.id, "boom") == "stale"
        _finish_done(row.id, {"google_event_id": "ghost"})
    assert row.status == "done"
    assert row.attempts == 2
    assert row.payload.get("google_event_id") is None


def test_two_process_outbox_one_row() -> None:
    from database.worker import process_outbox

    row = _row()
    store = [row]
    sends: list[str] = []
    barrier = threading.Barrier(2)

    @contextmanager
    def scope():
        yield _FakeSession(store)

    class Bot:
        def send_message(self, chat_id, text, parse_mode=None):
            sends.append(text)

    def run():
        barrier.wait(timeout=5)
        process_outbox(bot=Bot(), limit=20)

    with (
        patch("database.worker.pg_enabled", return_value=True),
        patch("database.worker.session_scope", scope),
        patch("database.worker.reclaim_stale_processing", return_value=0),
    ):
        t1 = threading.Thread(target=run)
        t2 = threading.Thread(target=run)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
    assert not t1.is_alive() and not t2.is_alive()
    assert sends == ["p4-once"], sends
    assert row.status == "done"
    assert row.attempts == 0


def test_delete_defer_does_not_burn_attempts() -> None:
    from database.worker import WaitForUpsert, process_outbox

    row = _row(kind="calendar_delete", payload={"appointment_id": str(uuid.uuid4())})
    store = [row]

    @contextmanager
    def scope():
        yield _FakeSession(store)

    with (
        patch("database.worker.pg_enabled", return_value=True),
        patch("database.worker.session_scope", scope),
        patch("database.worker.reclaim_stale_processing", return_value=0),
        patch("database.worker._calendar_api", side_effect=WaitForUpsert("waiting")),
    ):
        stats = process_outbox(bot=None, limit=5)
    assert stats["deferred"] == 1
    assert stats["done"] == 0
    assert row.status == "pending"
    assert row.attempts == 0
    assert row.last_error and "waiting" in row.last_error


def test_skip_locked_two_sessions_pg() -> None:
    """Две транзакции: одну строку берёт только первая (SKIP LOCKED)."""
    from database.models import Outbox
    from database.pg import init_pg, pg_enabled, session_scope
    from sqlalchemy import select

    if not init_pg() or not pg_enabled():
        print("SKIP skip_locked: DATABASE_URL not set")
        return

    oid = uuid.uuid4()
    marker = f"p4-lock-{oid}"
    with session_scope() as s:
        s.add(Outbox(
            id=oid,
            kind="notify_master",
            payload={"chat_id": 0, "text": marker, "outcome": "test"},
            status="pending",
        ))

    got: list[list] = []
    err: list[BaseException] = []
    hold = threading.Event()
    ready = threading.Event()

    def claim(wait_hold: bool) -> None:
        try:
            with session_scope() as s:
                rows = s.scalars(
                    select(Outbox)
                    .where(Outbox.id == oid, Outbox.status == "pending")
                    .with_for_update(skip_locked=True)
                ).all()
                got.append([str(r.id) for r in rows])
                if wait_hold:
                    ready.set()
                    hold.wait(timeout=5)
        except BaseException as e:
            err.append(e)

    t1 = threading.Thread(target=claim, args=(True,))
    t2 = threading.Thread(target=claim, args=(False,))
    t1.start()
    if not ready.wait(timeout=5):
        hold.set()
        t1.join(timeout=5)
        raise AssertionError("first session did not claim")
    t2.start()
    t2.join(timeout=5)
    hold.set()
    t1.join(timeout=5)
    try:
        assert not err, err
        nonempty = [g for g in got if g]
        empty = [g for g in got if not g]
        assert len(nonempty) == 1, got
        assert len(empty) == 1, got
    finally:
        with session_scope() as s:
            row = s.get(Outbox, oid)
            if row is not None:
                s.delete(row)


if __name__ == "__main__":
    test_claim_uses_skip_locked_and_shared_lock()
    test_backfill_skips_done_and_dead()
    test_upsert_should_write_skips_inactive()
    test_upsert_status_db_error_is_retry()
    test_upsert_inactive_does_not_create_google()
    test_delete_should_wait_deadline()
    test_delete_waits_while_upsert_in_flight()
    test_delete_noop_when_upsert_not_open()
    test_fail_does_not_resurrect_done()
    test_two_process_outbox_one_row()
    test_delete_defer_does_not_burn_attempts()
    print("OK: p4 unit")
    test_skip_locked_two_sessions_pg()
    print("OK: test_p4_outbox")
