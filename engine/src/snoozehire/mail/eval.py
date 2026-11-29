"""Evaluation of the mail classifier against a labelled set (QA3, OS5).

QA3 asks for at least 95% accuracy, with offer, interview and assessment recall of at
least 98%. :func:`evaluate` runs any :class:`MailClassifier` (rules only, or rules plus
a model driver) over :class:`EvalSample` records and :func:`passes_qa3` applies the gate.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import Field

from snoozehire.contracts._base import ContractModel, MemberId
from snoozehire.contracts.connectors import MailMessage, MessageClass

from .classifier import MailClassifier
from .rules import HIGH_RECALL_CLASSES

__all__ = [
    "QA3_ACCURACY",
    "QA3_RECALL",
    "EvalReport",
    "EvalSample",
    "evaluate",
    "load_samples",
    "passes_qa3",
]

QA3_ACCURACY = 0.95
QA3_RECALL = 0.98
_EVAL_TIME = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)


class EvalSample(ContractModel):
    """One labelled email (synthetic: fictional companies, the Asha Test persona)."""

    id: str
    label: MessageClass
    sender: str
    sender_name: str = ""
    subject: str
    text: str
    html: str | None = None
    headers: dict[str, str] = Field(default_factory=dict[str, str])

    def message(self) -> MailMessage:
        """The sample as a :class:`MailMessage`."""
        return MailMessage(
            message_id=f"<{self.id}@eval.snoozehire.local>",
            from_address=self.sender.lower(),
            from_name=self.sender_name,
            to=["asha.test@example.com"],
            subject=self.subject,
            received_at=_EVAL_TIME,
            text=self.text,
            html=self.html,
            headers=self.headers,
        )


class EvalReport(ContractModel):
    """Accuracy, per-class recall and the misses of one evaluation run."""

    total: int
    correct: int
    accuracy: float
    recall: dict[MessageClass, float]
    misses: list[str] = Field(default_factory=list[str], description="'id: expected -> got'.")


def load_samples(path: Path) -> list[EvalSample]:
    """Read a JSON-lines eval set."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [EvalSample.model_validate_json(line) for line in lines if line.strip()]


async def evaluate(
    classifier: MailClassifier, samples: Sequence[EvalSample], *, member_id: MemberId = "eval"
) -> EvalReport:
    """Classify every sample and report accuracy and recall per class."""
    run = await classifier.classify(member_id, [s.message() for s in samples])
    totals: Counter[MessageClass] = Counter(s.label for s in samples)
    hits: Counter[MessageClass] = Counter()
    misses: list[str] = []
    for sample, item in zip(samples, run.items, strict=True):
        if item.classification is sample.label:
            hits[sample.label] += 1
        else:
            misses.append(f"{sample.id}: {sample.label.value} -> {item.classification.value}")
    correct = sum(hits.values())
    return EvalReport(
        total=len(samples),
        correct=correct,
        accuracy=correct / len(samples) if samples else 0.0,
        recall={label: hits[label] / count for label, count in totals.items()},
        misses=misses,
    )


def passes_qa3(
    report: EvalReport, *, accuracy: float = QA3_ACCURACY, recall: float = QA3_RECALL
) -> bool:
    """True when the report meets QA3: overall accuracy and high-recall-class recall."""
    if report.accuracy < accuracy:
        return False
    return all(report.recall.get(cls, 1.0) >= recall for cls in HIGH_RECALL_CLASSES)
