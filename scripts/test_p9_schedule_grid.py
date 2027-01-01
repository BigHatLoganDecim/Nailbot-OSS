#!/usr/bin/env python3
"""Прогон 9: сетка графика не молчит; меню мастера открывает редактор.

Without DATABASE_URL: unit + source. PG не нужен.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]


def test_menu_schedule_master_opens_editor() -> None:
    text = (ROOT / "handlers" / "menu.py").read_text(encoding="utf-8")
    chunk = text[text.index('if action == "schedule":'):]
    chunk = chunk[: chunk.index('if action == "rules":')]
    assert "cmd_edit_schedule" in chunk
    assert "is_master" in chunk
    assert "cmd_schedule" in chunk
    assert chunk.index("cmd_edit_schedule") < chunk.index("cmd_schedule")


def test_schedule_edit_does_not_delete_before_grid() -> None:
    text = (ROOT / "handlers" / "menu.py").read_text(encoding="utf-8")
    chunk = text[text.index('if action == "schedule_edit"'):]
    chunk = chunk[: chunk.index('if action == "off_today"')]
    assert "_close_menu" not in chunk
    assert "cmd_edit_schedule" in chunk


def test_show_sched_month_sends_error() -> None:
    text = (ROOT / "handlers" / "master.py").read_text(encoding="utf-8")
    assert "SCHED_PG_DOWN" in text
    chunk = text[text.index("def _show_sched_month"):]
    chunk = chunk[: chunk.index("def on_schedule_grid")]
    assert "month_work_map" in chunk
    assert "try:" in chunk
    assert "except Exception" in chunk
    assert "SCHED_PG_DOWN" in chunk
    assert "_sched_send" in chunk
    assert "return" in chunk
    cmd = text[text.index("def cmd_edit_schedule"):]
    cmd = cmd[: cmd.index("def _sched_error_kb")]
    assert "message.message_id" in cmd


def test_gs_write_keeps_grid_on_error() -> None:
    text = (ROOT / "handlers" / "master.py").read_text(encoding="utf-8")
    chunk = text[text.index("def on_schedule_grid"):]
    chunk = chunk[: chunk.index("def _hours_for_day")]
    assert "Не сохранилось: Postgres недоступен" in chunk
    assert "show_alert=True" in chunk
    assert "_gs_write_fail" in chunk
    fill = chunk[chunk.index('kind == "fill"'):]
    fill = fill[: fill.index('kind == "copy"')]
    assert "fill_weekdays" in fill
    assert "except Exception" in fill
    hour = chunk[chunk.index('kind in ("h", "full", "off")'):]
    assert "set_hours_on_date" in hour
    assert "except Exception" in hour


def test_health_includes_postgres_error() -> None:
    text = (ROOT / "main.py").read_text(encoding="utf-8")
    chunk = text[text.index("def health_check"):]
    chunk = chunk[: chunk.index("def telegram_webhook")]
    assert "ping_pg_detail" in chunk
    assert "postgres_error" in chunk
    # Render Health Check Path часто /health. 503 на Neon роняет деплой.
    assert "return payload, 503" not in chunk


def test_ping_pg_detail_without_url() -> None:
    import database.pg as pg

    old = os.environ.get("DATABASE_URL")
    os.environ.pop("DATABASE_URL", None)
    saved_engine = pg._engine
    saved_session = pg._Session
    pg._engine = None
    pg._Session = None
    try:
        ok, err = pg.ping_pg_detail()
        assert ok is False
        assert err == "engine_none"
        assert pg.ping_pg() is False
    finally:
        pg._engine = saved_engine
        pg._Session = saved_session
        if old is not None:
            os.environ["DATABASE_URL"] = old
        elif "DATABASE_URL" in os.environ:
            del os.environ["DATABASE_URL"]


def main() -> None:
    tests = [
        test_menu_schedule_master_opens_editor,
        test_schedule_edit_does_not_delete_before_grid,
        test_show_sched_month_sends_error,
        test_gs_write_keeps_grid_on_error,
        test_health_includes_postgres_error,
        test_ping_pg_detail_without_url,
    ]
    for fn in tests:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"PASS {len(tests)} tests")


if __name__ == "__main__":
    main()
