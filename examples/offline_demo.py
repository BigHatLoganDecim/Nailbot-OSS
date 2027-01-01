#!/usr/bin/env python3
"""Run real NLBot parser and scheduling code with fictional fixtures, without network."""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from parsing import INTENT_BOOK, INTENT_CANCEL, parse
from services.slots import knowledge_day_hours, window_from_hours
from utils import load_knowledge

def main() -> None:
    kb = load_knowledge(str(ROOT / "knowledge.md"))
    schedule = load_knowledge(str(ROOT / "scripts" / "fixtures" / "schedule.md"))
    sample = "Запиши меня к Анне на маникюр завтра в 14:00"
    result = parse(sample, kb)
    print("NLBot | offline demo (fictional data, no network)")
    print("\n01 / Parse a booking request")
    print("Input:", sample)
    print("Intent:", result.intent)
    print("Matched master:", result.master)
    print("Matched services:", ", ".join(result.services) or "(none)")
    print("Date/time text:", result.datetime_text)
    assert result.intent == INTENT_BOOK and result.master == "Анна" and result.services
    print("\n02 / Calculate published appointment slots")
    for day in (dt.date(2030, 1, 7), dt.date(2030, 1, 8), dt.date(2030, 1, 9)):
        hours = knowledge_day_hours(schedule.masters["Анна"], day)
        window = window_from_hours(hours, slot_duration_min=120)
        print(f"{day}: {', '.join(f'{h:02d}:00' for h in hours) or 'closed'}"
              + (f" | window {window[0]:02d}:00–{window[1]:02d}:00" if window else ""))
    print("\n03 / Cancellation wins over booking keywords")
    cancelled = parse("отменить запись", kb)
    print("Input: отменить запись")
    print("Intent:", cancelled.intent)
    assert cancelled.intent == INTENT_CANCEL
    print("\nDemo completed. No appointment was created and no service was contacted.")

if __name__ == "__main__":
    main()
