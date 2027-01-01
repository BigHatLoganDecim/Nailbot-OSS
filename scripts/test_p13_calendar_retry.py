#!/usr/bin/env python3
"""Прогон 13: повтор calendar_upsert не делает второй insert.

Ищем событие по privateExtendedProperty appointment_id.
google_event_id пишется до проверки статуса.
timeZone и UTC-iso payload не меняются.
Without DATABASE_URL.
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

START = "2026-10-06T07:00:00+00:00"
END = "2026-10-06T08:00:00+00:00"
TZ = "Europe/Moscow"


def _payload(**extra):
    base = {
        "appointment_id": str(uuid.uuid4()),
        "calendar_id": "cal-1",
        "start": START,
        "end": END,
        "time_zone": TZ,
        "summary": "запись",
        "description": "source=nailbot",
    }
    base.update(extra)
    return base


def _patches(status, find, create, update, delete, set_id):
    return (
        patch("database.worker._refresh_calendar_ids", side_effect=lambda p: dict(p)),
        patch("database.worker._appointment_status", side_effect=status),
        patch("database.worker.calendar_write_enabled", return_value=True),
        patch("services.calendar.get_service", return_value=object()),
        patch("services.calendar.find_event_by_appointment_id", side_effect=find),
        patch("services.calendar.create_event", side_effect=create),
        patch("services.calendar.update_event", side_effect=update),
        patch("services.calendar.delete_event", side_effect=delete),
        patch("database.appointments.set_google_event_id", side_effect=set_id),
    )


def _assert_event_body(event: dict) -> None:
    assert event["start"] == {"dateTime": START, "timeZone": TZ}
    assert event["end"] == {"dateTime": END, "timeZone": TZ}
    assert event["extendedProperties"]["private"]["source"] == "nailbot"


def test_status_error_after_create_saves_id_first() -> None:
    from database.worker import _calendar_api

    order: list = []
    saved: dict = {}

    def status(_aid):
        order.append("status")
        if order.count("status") == 1:
            return "confirmed"
        raise RuntimeError("db down")

    def find(*_a, **_k):
        order.append("find")
        return None

    def create(_svc, _calendar_id, event, raise_on_error=False):
        order.append("create")
        saved["event"] = event
        return {"id": "ev-new"}

    def update(*_a, **_k):
        order.append("update")
        return None

    def delete(*_a, **_k):
        order.append("delete")
        return True

    def set_id(_aid, event_id):
        order.append(("set", event_id))

    payload = _payload()
    ctx = _patches(status, find, create, update, delete, set_id)
    with ctx[0], ctx[1], ctx[2], ctx[3], ctx[4], ctx[5], ctx[6], ctx[7], ctx[8]:
        try:
            _calendar_api("calendar_upsert", payload)
        except RuntimeError as e:
            assert "db down" in str(e)
        else:
            raise AssertionError("status read must raise")
    assert order == ["status", "find", "create", ("set", "ev-new"), "status"]
    _assert_event_body(saved["event"])
    assert saved["event"]["extendedProperties"]["private"]["appointment_id"] == payload["appointment_id"]


def test_retry_with_saved_id_patches() -> None:
    from database.worker import _calendar_api

    order: list = []
    saved: dict = {}

    def status(_aid):
        order.append("status")
        return "confirmed"

    def find(*_a, **_k):
        order.append("find")
        return None

    def create(*_a, **_k):
        order.append("create")
        return {"id": "ev-second"}

    def update(_svc, _calendar_id, event_id, event, raise_on_error=False):
        order.append(("update", event_id))
        saved["event"] = event
        return {"id": event_id}

    def delete(*_a, **_k):
        order.append("delete")
        return True

    def set_id(_aid, event_id):
        order.append(("set", event_id))

    payload = _payload(google_event_id="ev-new")
    ctx = _patches(status, find, create, update, delete, set_id)
    with ctx[0], ctx[1], ctx[2], ctx[3], ctx[4], ctx[5], ctx[6], ctx[7], ctx[8]:
        extra = _calendar_api("calendar_upsert", payload)
    assert extra == {"google_event_id": "ev-new"}
    assert "create" not in order
    assert "find" not in order
    # Первая проверка — можно ли писать. set — до второй проверки статуса.
    assert order == ["status", ("update", "ev-new"), ("set", "ev-new"), "status"]
    _assert_event_body(saved["event"])


def test_find_reuses_event_without_stored_id() -> None:
    from database.worker import _calendar_api

    order: list = []

    def status(_aid):
        return "confirmed"

    def find(_svc, _calendar_id, aid, raise_on_error=False):
        order.append(("find", aid, raise_on_error))
        return "ev-old"

    def create(*_a, **_k):
        order.append("create")
        return {"id": "ev-second"}

    def update(_svc, _calendar_id, event_id, event, raise_on_error=False):
        order.append(("update", event_id))
        return {"id": event_id}

    def delete(*_a, **_k):
        order.append("delete")
        return True

    sets: list = []

    def set_id(_aid, event_id):
        sets.append(event_id)

    payload = _payload()
    ctx = _patches(status, find, create, update, delete, set_id)
    with ctx[0], ctx[1], ctx[2], ctx[3], ctx[4], ctx[5], ctx[6], ctx[7], ctx[8]:
        extra = _calendar_api("calendar_upsert", payload)
    assert extra == {"google_event_id": "ev-old"}
    assert ("update", "ev-old") in order
    assert "create" not in order
    assert sets == ["ev-old"]
    assert order[0] == ("find", payload["appointment_id"], True)


def test_find_error_does_not_insert() -> None:
    from database.worker import _calendar_api

    created = {"n": 0}

    def status(_aid):
        return "confirmed"

    def find(*_a, **_k):
        raise RuntimeError("list down")

    def create(*_a, **_k):
        created["n"] += 1
        return {"id": "ev-should-not"}

    ctx = _patches(status, find, create, lambda *_a, **_k: None, lambda *_a, **_k: True, lambda *_a, **_k: None)
    with ctx[0], ctx[1], ctx[2], ctx[3], ctx[4], ctx[5], ctx[6], ctx[7], ctx[8]:
        try:
            _calendar_api("calendar_upsert", _payload())
        except RuntimeError as e:
            assert "list down" in str(e)
        else:
            raise AssertionError("list error must retry, not insert")
    assert created["n"] == 0


def test_inactive_after_save_discards_ghost() -> None:
    from database.worker import _calendar_api

    calls = {"status": 0}
    sets: list = []
    deleted: list = []

    def status(_aid):
        calls["status"] += 1
        return "confirmed" if calls["status"] == 1 else "cancelled"

    def find(*_a, **_k):
        return None

    def create(_svc, _calendar_id, event, raise_on_error=False):
        return {"id": "ev-ghost"}

    def update(*_a, **_k):
        return None

    def delete(_svc, _calendar_id, event_id, raise_on_error=False):
        deleted.append(event_id)
        return True

    def set_id(_aid, event_id):
        sets.append(event_id)

    ctx = _patches(status, find, create, update, delete, set_id)
    with ctx[0], ctx[1], ctx[2], ctx[3], ctx[4], ctx[5], ctx[6], ctx[7], ctx[8]:
        extra = _calendar_api("calendar_upsert", _payload())
    assert extra == {}
    assert sets == ["ev-ghost", None]
    assert deleted == ["ev-ghost"]


def test_block_without_appointment_does_not_search() -> None:
    from database.worker import _calendar_api

    searched = {"n": 0}
    saved: dict = {}

    def find(*_a, **_k):
        searched["n"] += 1
        return None

    def create(_svc, _calendar_id, event, raise_on_error=False):
        saved["event"] = event
        return {"id": "ev-block"}

    def set_id(*_a, **_k):
        raise AssertionError("block has no appointment row")

    payload = {
        "calendar_id": "cal-1",
        "start": START,
        "end": END,
        "time_zone": TZ,
        "summary": "[Мария] 🚫 блок",
    }
    ctx = _patches(lambda _a: "confirmed", find, create, lambda *_a, **_k: None, lambda *_a, **_k: True, set_id)
    with ctx[0], ctx[1], ctx[2], ctx[3], ctx[4], ctx[5], ctx[6], ctx[7], ctx[8]:
        extra = _calendar_api("calendar_upsert", payload)
    assert extra == {}
    assert searched["n"] == 0
    _assert_event_body(saved["event"])
    assert saved["event"]["extendedProperties"]["private"]["appointment_id"] == ""


def test_find_lists_by_private_property() -> None:
    from services.calendar import find_event_by_appointment_id

    class _Exec:
        def __init__(self, items=None, err=None):
            self._items = items
            self._err = err

        def execute(self):
            if self._err:
                raise self._err
            return {"items": self._items or []}

    class _Events:
        def __init__(self):
            self.kwargs = None
            self.items = []
            self.err = None

        def list(self, **kwargs):
            self.kwargs = kwargs
            return _Exec(self.items, self.err)

    class _Svc:
        def __init__(self):
            self.api = _Events()

        def events(self):
            return self.api

    aid = str(uuid.uuid4())
    svc = _Svc()
    assert find_event_by_appointment_id(svc, "cal-1", "") is None
    assert svc.api.kwargs is None

    svc.api.items = [
        {"id": "gone", "status": "cancelled"},
        {"id": "ev-live", "status": "confirmed"},
    ]
    assert find_event_by_appointment_id(svc, "cal-1", aid, raise_on_error=True) == "ev-live"
    assert svc.api.kwargs == {
        "calendarId": "cal-1",
        "privateExtendedProperty": f"appointment_id={aid}",
        "maxResults": 10,
        "showDeleted": False,
    }
    assert "timeMin" not in svc.api.kwargs
    assert "timeMax" not in svc.api.kwargs

    svc.api.err = RuntimeError("list down")
    try:
        find_event_by_appointment_id(svc, "cal-1", aid, raise_on_error=True)
    except RuntimeError as e:
        assert "list down" in str(e)
    else:
        raise AssertionError("list error must raise")
    assert find_event_by_appointment_id(svc, "cal-1", aid, raise_on_error=False) is None


if __name__ == "__main__":
    test_status_error_after_create_saves_id_first()
    test_retry_with_saved_id_patches()
    test_find_reuses_event_without_stored_id()
    test_find_error_does_not_insert()
    test_inactive_after_save_discards_ghost()
    test_block_without_appointment_does_not_search()
    test_find_lists_by_private_property()
    print("OK: test_p13_calendar_retry")
