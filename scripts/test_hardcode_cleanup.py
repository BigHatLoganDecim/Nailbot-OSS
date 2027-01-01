#!/usr/bin/env python3
"""Hardcode cleanup: LLM prompt, preferred_master, parser fallback."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from llm import build_parser_system_prompt
from parsing import INTENT_BOOK, INTENT_CANCEL, detect_master, parse
from services.catalog import preferred_master_name
from utils import DEFAULT_SETTINGS, Knowledge, Master, Service, load_knowledge


def _kb() -> Knowledge:
    kb = Knowledge()
    kb.brand = {"name": "Test Studio", "emoji": "✂️"}
    kb.masters["Ольга"] = Master(name="Ольга", aliases=["оля"])
    kb.masters["Иван"] = Master(name="Иван", aliases=[])
    kb.settings = dict(DEFAULT_SETTINGS)
    kb.settings["preferred_master"] = "Иван"
    kb.services = [Service(name="Стрижка", price="1000 ₽", duration="60 мин")]
    return kb


def test_llm_prompt_uses_kb_masters() -> None:
    prompt = build_parser_system_prompt(_kb())
    assert "Ольга" in prompt and "Иван" in prompt, prompt[:400]
    assert "Анна" not in prompt and "Мария" not in prompt, prompt[:400]
    assert "Test Studio" in prompt
    assert "оля" in prompt


def test_llm_prompt_empty_kb_has_no_salon_names() -> None:
    prompt = build_parser_system_prompt(None)
    assert "Анна" not in prompt
    assert "Мария" not in prompt


def test_preferred_master_from_settings() -> None:
    kb = _kb()
    assert preferred_master_name(kb) == "Иван"
    kb.settings["preferred_master"] = "НетТакого"
    assert preferred_master_name(kb) == "Ольга"
    kb.settings["preferred_master"] = ""
    kb.masters.clear()
    assert preferred_master_name(kb) == ""


def test_parser_skips_legacy_when_kb_has_masters() -> None:
    kb = _kb()
    assert detect_master("хочу к оле завтра", kb) == "Ольга"
    assert detect_master("запишите к марии", kb) is None
    assert detect_master("к анне", kb) is None
    empty = Knowledge()
    assert detect_master("к марии", empty) == "Мария"


def test_cancel_beats_book_keyword() -> None:
    kb = _kb()
    assert parse("отменить запись", kb).intent == INTENT_CANCEL
    assert parse("запиши меня к ольге", kb).intent == INTENT_BOOK


def test_knowledge_preferred_master_maria() -> None:
    kb = load_knowledge(str(Path(__file__).resolve().parents[1] / "knowledge.md"))
    assert kb.settings.get("preferred_master") == "Мария"
    assert preferred_master_name(kb) == "Мария"


if __name__ == "__main__":
    test_llm_prompt_uses_kb_masters()
    test_llm_prompt_empty_kb_has_no_salon_names()
    test_preferred_master_from_settings()
    test_parser_skips_legacy_when_kb_has_masters()
    test_cancel_beats_book_keyword()
    test_knowledge_preferred_master_maria()
    print("OK hardcode cleanup")
