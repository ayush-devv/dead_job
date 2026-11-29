"""The Q&A bank (BF10, ON8, BF11)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from snoozehire.profile import FileQaBankStore, QaBank, QaConflict, question_key


@pytest.fixture
def bank() -> QaBank:
    qa = QaBank("asha")
    qa.add("Are you willing to work night shifts?", "No")
    qa.add("Are you authorized to work in the US?", True, country="US")
    qa.add("How did you hear about us?", "LinkedIn")
    qa.add("Do you have a driving licence?", False)
    return qa


def test_question_key_normalises() -> None:
    assert (
        question_key("  Could you please tell us: How did you HEAR about us?? ")
        == "how did you hear about us"
    )
    assert question_key("!!!") == "question"


def test_exact_and_fuzzy_lookup(bank: QaBank) -> None:
    entry = bank.find("How did you hear about us?")
    assert entry is not None
    assert entry.answer == "LinkedIn"
    fuzzy = bank.find("How did you hear about us")
    assert fuzzy is not None
    near = bank.find("Are you willing to work the night shifts?")
    assert near is not None
    assert near.answer == "No"


def test_fuzzy_never_bridges_countries_or_negation(bank: QaBank) -> None:
    assert bank.find("Are you authorized to work in the UK?") is None
    assert bank.find("Are you authorized to work in the US?", country="GB") is None
    assert bank.find("Are you NOT willing to work night shifts?") is None
    assert bank.find("What is your favourite colour?") is None


def test_country_entry_preferred_then_generic(bank: QaBank) -> None:
    bank.add("How did you hear about us?", "Referral", country="IN")
    entry = bank.find("How did you hear about us?", country="IN")
    assert entry is not None
    assert entry.answer == "Referral"
    other = bank.find("How did you hear about us?", country="US")
    assert other is not None
    assert other.answer == "LinkedIn"


def test_overwrite_needs_a_flag(bank: QaBank) -> None:
    with pytest.raises(QaConflict):
        bank.add("How did you hear about us?", "A friend")
    updated = bank.add("How did you hear about us?", "A friend", overwrite=True)
    assert updated.answer == "A friend"
    assert len(bank) == 4


def test_equal_fuzzy_matches_with_different_answers_are_ambiguous() -> None:
    qa = QaBank("asha")
    qa.add("Do you have a valid passport today?", "Yes")
    qa.add("Do you have a valid passport now?", "No")
    assert qa.find("Do you have a valid passport?") is None


def test_stats_and_use_counts(bank: QaBank) -> None:
    entry = bank.find("How did you hear about us?")
    assert entry is not None
    bank.record_use(entry)
    bank.record_use(bank.find("How did you hear about us?") or entry)
    stats = bank.stats()
    assert stats.total == 4
    assert stats.by_country == {"US": 1, "any": 3}
    assert stats.never_used == 3
    assert stats.most_used == [("how did you hear about us", 2)]


def test_json_round_trip(bank: QaBank) -> None:
    exported = bank.export_json()
    restored = QaBank("asha")
    report = restored.import_json(exported)
    assert report.added == 4
    assert {e.key: e.answer for e in restored.entries()} == {
        e.key: e.answer for e in bank.entries()
    }
    again = restored.import_json(exported)
    assert again.added == 0
    assert len(again.skipped) == 4
    forced = restored.import_json(exported, overwrite=True)
    assert forced.overwritten == 4
    with pytest.raises(ValueError, match="list"):
        restored.import_json(json.dumps({"not": "a list"}))


def test_csv_round_trip(bank: QaBank) -> None:
    exported = bank.export_csv()
    assert exported.splitlines()[0] == "key,question,answer,country,times_used"
    restored = QaBank("asha")
    report = restored.import_csv(exported)
    assert report.added == 4
    answers = {e.key: e.answer for e in restored.entries()}
    assert answers["are you authorized to work in the us"] is True
    assert answers["do you have a driving licence"] is False
    assert answers["how did you hear about us"] == "LinkedIn"


def test_csv_import_minimal_columns() -> None:
    qa = QaBank("asha")
    report = qa.import_csv("question,answer\nYears in Python?,4\nNotice?,two weeks\n,ignored\n")
    assert report.added == 2
    assert qa.get("years in python") is not None
    notice = qa.get("notice")
    assert notice is not None
    assert notice.answer == "two weeks"


def test_remove(bank: QaBank) -> None:
    assert bank.remove("how did you hear about us")
    assert not bank.remove("how did you hear about us")


def test_file_store_round_trip(tmp_path: Path, bank: QaBank) -> None:
    store = FileQaBankStore(tmp_path)
    assert len(store.load("asha")) == 0
    store.save(bank)
    loaded = store.load("asha")
    assert len(loaded) == 4
    assert (tmp_path / "asha" / "qa_bank.json").is_file()
