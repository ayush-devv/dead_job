"""``snoozehire mail ...``: offline tools for the mail rules (E3, E5, QA3).

* ``snoozehire mail classify FILE.eml``: rule verdict and action items for one saved
  email (no model, no network). OTP mail is reported without its content (SEC1).
* ``snoozehire mail eval FILE.jsonl``: rule-classifier accuracy on a labelled set; exits
  1 when the QA3 gate fails.

Connecting a real mailbox (``doctor``-style health checks) needs the member's config
and vault, and is wired by the integration (see the module result's todos).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Annotated

import typer

from snoozehire.contracts.connectors import MessageClass

from .actions import extract_action_items
from .classifier import MailClassifier
from .eval import QA3_ACCURACY, evaluate, load_samples, passes_qa3
from .matching import extract_company
from .otp import redact_codes
from .parse import parse_raw
from .rules import classify_by_rules

__all__ = ["COMMAND_NAME", "app"]

COMMAND_NAME = "mail"

app = typer.Typer(
    help="Mail tools: classify a saved email, evaluate the rules.", no_args_is_help=True
)


@app.command("classify")
def classify_command(
    path: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="A saved .eml file.")],
) -> None:
    """Classify one saved email with the rules and list its action items."""
    message = parse_raw(path.read_bytes())
    verdict = classify_by_rules(message)
    report: dict[str, object] = {
        "classification": verdict.classification.value,
        "confidence": verdict.confidence,
        "decisive": verdict.decisive,
        "rule": verdict.rule,
    }
    if verdict.classification is MessageClass.OTP:
        report["detail"] = "verification mail: content withheld"
    else:
        report["company"] = extract_company(message)
        report["subject"] = redact_codes(message.subject)
        report["action_items"] = [
            item.model_dump(mode="json")
            for item in extract_action_items(message, verdict.classification)
        ]
    typer.echo(json.dumps(report, indent=2))


@app.command("eval")
def eval_command(
    path: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="A .jsonl eval set.")],
    min_accuracy: Annotated[float, typer.Option(help="Accuracy gate.")] = QA3_ACCURACY,
) -> None:
    """Evaluate the rule classifier (no model) against a labelled set (QA3)."""
    report = asyncio.run(evaluate(MailClassifier(), load_samples(path)))
    typer.echo(report.model_dump_json(indent=2))
    if not passes_qa3(report, accuracy=min_accuracy):
        raise typer.Exit(code=1)
