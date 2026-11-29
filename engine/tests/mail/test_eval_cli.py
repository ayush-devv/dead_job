"""QA3 eval gate on the synthetic set, and the ``snoozehire mail`` CLI."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import JsonValue
from typer.testing import CliRunner

from snoozehire.cli import get_app
from snoozehire.contracts.connectors import MessageClass
from snoozehire.contracts.driver import FakeDriver, StepResult, StepSpec
from snoozehire.mail.classifier import MailClassifier
from snoozehire.mail.eval import EvalReport, evaluate, load_samples, passes_qa3
from snoozehire.mail.rules import HIGH_RECALL_CLASSES
from tests.mail.fakes import make_email

EVAL_SET = (
    Path(__file__).resolve().parents[1] / "fixtures" / "mail" / "eval" / "job_mail_eval.jsonl"
)
runner = CliRunner()


def test_eval_set_is_synthetic_and_balanced() -> None:
    samples = load_samples(EVAL_SET)
    assert len(samples) >= 90
    labels = {s.label for s in samples}
    assert labels >= HIGH_RECALL_CLASSES
    assert all(s.sender.endswith((".example", ".com", ".io", ".co")) for s in samples)
    text = EVAL_SET.read_text(encoding="utf-8")
    assert "@gmail.com" not in text  # synthetic senders only


async def test_rules_meet_qa3_on_the_eval_set() -> None:
    report = await evaluate(MailClassifier(), load_samples(EVAL_SET))
    assert passes_qa3(report), report.misses
    for cls in HIGH_RECALL_CLASSES:
        assert report.recall[cls] >= 0.98


async def test_model_path_is_merged_with_recall_guard() -> None:
    """A model that labels every open item 'other' cannot lower high-recall classes."""

    def everything_other(spec: StepSpec) -> StepResult:
        messages = spec.input["messages"]
        assert isinstance(messages, list)
        items: list[JsonValue] = []
        for m in messages:
            assert isinstance(m, dict)
            items.append({"id": m["id"], "classification": "other", "confidence": 0.99})
        return StepResult.ok({"items": items})

    driver = FakeDriver([everything_other] * 20)
    report = await evaluate(MailClassifier(driver), load_samples(EVAL_SET))
    for cls in HIGH_RECALL_CLASSES:
        assert report.recall[cls] >= 0.98


def test_passes_qa3_gate() -> None:
    good = EvalReport(total=100, correct=96, accuracy=0.96, recall={MessageClass.OFFER: 1.0})
    assert passes_qa3(good)
    low_recall = good.model_copy(update={"recall": {MessageClass.INTERVIEW: 0.9}})
    assert not passes_qa3(low_recall)
    low_accuracy = good.model_copy(update={"accuracy": 0.9})
    assert not passes_qa3(low_accuracy)


def test_cli_classify_assessment(tmp_path: Path) -> None:
    eml = tmp_path / "a.eml"
    email = make_email(
        sender="no-reply@greenhouse-mail.io",
        subject="Thanks for applying to Globex Labs - online assessment",
        text="Please complete the HackerRank test within 72 hours: https://www.hackerrank.com/tests/x",
    )
    eml.write_bytes(email.as_bytes())
    result = runner.invoke(get_app(), ["mail", "classify", str(eml)])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["classification"] == "assessment"
    assert data["action_items"][0]["platform"] == "hackerrank"


def test_cli_classify_withholds_otp(tmp_path: Path) -> None:
    eml = tmp_path / "otp.eml"
    email = make_email(
        sender="no-reply@greenhouse-mail.io",
        subject="Code",
        text="Your verification code is 482913",
    )
    eml.write_bytes(email.as_bytes())
    result = runner.invoke(get_app(), ["mail", "classify", str(eml)])
    assert result.exit_code == 0
    assert "482913" not in result.output
    assert json.loads(result.output)["classification"] == "otp"


def test_cli_eval(tmp_path: Path) -> None:
    ok = runner.invoke(get_app(), ["mail", "eval", str(EVAL_SET)])
    assert ok.exit_code == 0, ok.output
    bad = tmp_path / "bad.jsonl"
    bad.write_text(
        json.dumps(
            {
                "id": "x1",
                "label": "offer",
                "sender": "a@b.example",
                "subject": "Hello",
                "text": "Hi",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    failed = runner.invoke(get_app(), ["mail", "eval", str(bad)])
    assert failed.exit_code == 1
