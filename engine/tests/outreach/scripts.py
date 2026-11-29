"""Scripted model outputs for the fixture posts (FakeDriver responders, no real LLM)."""

from __future__ import annotations

from typing import cast

from snoozehire.collector.classifier import PostClassification
from snoozehire.collector.rules import CallToAction
from snoozehire.contracts.driver import StepResult, StepSpec
from snoozehire.contracts.jobs import WorkMode

FIXTURE_CLASSIFICATIONS: dict[str, PostClassification] = {
    "Acme Robotics is looking for a Backend Engineer": PostClassification(
        is_hiring=True,
        role_fit=True,
        role_title="Backend Engineer",
        company="Acme Robotics",
        company_domain="acmerobotics.example",
        locations=["Pune"],
        work_mode=WorkMode.HYBRID,
        years_min=2,
        years_max=5,
        call_to_action=CallToAction.EMAIL_ME,
        contact_email="priya.raman@acmerobotics.example",
        confidence=0.95,
        reason="hiring post asking for resumes by email",
    ),
    "Globex Systems is hiring Senior Frontend": PostClassification(
        is_hiring=True,
        role_fit=True,
        role_title="Senior Frontend Engineer",
        company="Globex Systems",
        locations=["Remote, India"],
        work_mode=WorkMode.REMOTE,
        call_to_action=CallToAction.JOB_LINK,
        apply_url="https://boards.greenhouse.io/globex/jobs/4000001",
        confidence=0.93,
    ),
    "Initech Labs is hiring full stack": PostClassification(
        is_hiring=True,
        role_fit=True,
        role_title="Full Stack Developer",
        company="Initech Labs",
        locations=["Hyderabad"],
        call_to_action=CallToAction.DM_ME,
        confidence=0.9,
    ),
    "SDE 2 engineers at Umbrella Data": PostClassification(
        is_hiring=True,
        role_fit=True,
        role_title="SDE 2",
        company="Umbrella Data",
        locations=["Bengaluru"],
        call_to_action=CallToAction.COMMENT,
        confidence=0.9,
    ),
    "Pay registration fee": PostClassification(
        is_hiring=True,
        role_fit=True,
        role_title="Software Developer",
        company="Placements",
        call_to_action=CallToAction.NONE,
        confidence=0.6,
    ),
    "I'm looking for a new backend engineer role": PostClassification(
        # A wrong model: it calls a job seeker's post a hiring post. The rules catch it.
        is_hiring=True,
        role_fit=True,
        role_title="Backend Engineer",
        company="Example Corp",
        call_to_action=CallToAction.EMAIL_ME,
        contact_email="sam.seeker.example@gmail.com",
        confidence=0.8,
    ),
    "Account Executives": PostClassification(
        is_hiring=True,
        role_fit=False,
        role_title="Account Executive",
        company="Hooli",
        call_to_action=CallToAction.EMAIL_ME,
        contact_email="sales.hiring@hooli.example",
        confidence=0.9,
    ),
    "Platform Engineer (Kubernetes, Terraform) at Stark": PostClassification(
        is_hiring=True,
        role_fit=True,
        role_title="Platform Engineer",
        company="Stark Industries",
        locations=["Pune"],
        call_to_action=CallToAction.EMAIL_ME,
        contact_email="pepper@starkindustries.example",
        confidence=0.9,
    ),
    "Great opportunity, sharing": PostClassification(
        is_hiring=False,
        role_fit=False,
        call_to_action=CallToAction.NONE,
        confidence=0.8,
    ),
    "Wonka Tech is hiring a Machine Learning": PostClassification(
        is_hiring=True,
        role_fit=True,
        role_title="Machine Learning Engineer",
        company="Wonka Tech",
        locations=["Pune"],
        call_to_action=CallToAction.JOB_LINK,
        apply_url="https://www.linkedin.com/jobs/view/4100000001/",
        confidence=0.9,
    ),
}


def classify_fixture_post(spec: StepSpec) -> StepResult:
    """Return the scripted classification for the fixture post in ``spec``."""
    post = cast("dict[str, object]", spec.input["post"])
    text = str(post["text"])
    for snippet, classification in FIXTURE_CLASSIFICATIONS.items():
        if snippet in text:
            return StepResult.ok(classification)
    return StepResult.ok(
        PostClassification(is_hiring=False, role_fit=False, confidence=0.5, reason="unscripted")
    )
