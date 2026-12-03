"""Post parsing, rule signals, scam flags (D1, D2, D5) and the tool-less classifier with
its QA2 evaluation on a labelled fixture set."""

from __future__ import annotations

import html
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import cast

import pytest

from snoozehire.collector.classifier import (
    CLASSIFY_STEP_NAME,
    PostClassification,
    PostClassifier,
    assess,
    build_classify_post_step,
)
from snoozehire.collector.posts import (
    LinkedInPost,
    parse_posts,
    parse_profile_company,
    parse_relative_age,
)
from snoozehire.collector.rules import CallToAction, ScamFlag, analyze_post, is_job_link
from snoozehire.contracts.driver import FakeDriver, ModelTier, StepKind, StepResult, StepStatus
from tests.outreach.helpers import FIXTURES, T0, fixture_text

# --------------------------------------------------------------------------- parsing


def search_posts() -> list[LinkedInPost]:
    return parse_posts(fixture_text("linkedin_search_hiring.html"), now=T0)


def by_id(posts: list[LinkedInPost], suffix: str) -> LinkedInPost:
    return next(p for p in posts if p.post_id.endswith(suffix))


def test_search_page_parses_every_post_once() -> None:
    posts = search_posts()
    ids = [p.post_id for p in posts]
    assert ids == [f"730000000000000000{i}" for i in range(1, 10)]  # nested + repeat dropped
    first = posts[0]
    assert first.author_name == "Priya Raman"  # screen-reader duplicate removed
    assert first.author_headline == "Engineering Manager at Acme Robotics | Hiring"
    assert first.author_profile_url == "https://www.linkedin.com/in/priya-raman-example"
    assert first.url == "https://www.linkedin.com/feed/update/urn:li:activity:7300000000000000001/"
    assert first.emails == ["priya.raman@acmerobotics.example"]
    assert first.hashtags == ["hiring", "python"]
    assert first.posted_at == T0.replace(hour=6)
    assert "Email your resume" in first.text


def test_outbound_links_are_unwrapped_and_internal_links_dropped() -> None:
    globex = by_id(search_posts(), "2")
    assert globex.links[0] == "https://boards.greenhouse.io/globex/jobs/4000001"
    assert not any("linkedin.com/feed/hashtag" in link for link in globex.links)


def test_obfuscated_address_is_found() -> None:
    stark = by_id(search_posts(), "8")
    assert stark.emails == ["pepper@starkindustries.example"]


def test_feed_page_and_linkedin_job_links() -> None:
    posts = parse_posts(fixture_text("linkedin_feed.html"), now=T0)
    assert [p.post_id[-2:] for p in posts] == ["01", "11"]
    wonka = posts[1]
    assert wonka.author_profile_url == "https://www.linkedin.com/in/willy-example"
    assert "https://www.linkedin.com/jobs/view/4100000001/" in wonka.links


def test_relative_ages() -> None:
    assert parse_relative_age("3h • Edited", T0) == T0.replace(hour=6)
    assert parse_relative_age("1w •", T0) is not None
    assert parse_relative_age("Promoted", T0) is None


def test_profile_company() -> None:
    assert parse_profile_company(fixture_text("linkedin_profile.html")) == "Acme Robotics"
    assert parse_profile_company("<html><body></body></html>") is None


# --------------------------------------------------------------------------- rules


def test_rules_find_calls_to_action() -> None:
    posts = search_posts()
    assert CallToAction.EMAIL_ME in analyze_post(by_id(posts, "1")).ctas
    assert CallToAction.JOB_LINK in analyze_post(by_id(posts, "2")).ctas
    assert CallToAction.DM_ME in analyze_post(by_id(posts, "3")).ctas
    assert CallToAction.COMMENT in analyze_post(by_id(posts, "4")).ctas
    seeker = analyze_post(by_id(posts, "6"))
    assert seeker.not_hiring
    acme = analyze_post(by_id(posts, "1"))
    assert acme.hiring
    assert acme.sde_role
    assert acme.email_evidence
    assert (acme.years_min, acme.years_max) == (2.0, 5.0)
    assert not analyze_post(by_id(posts, "7")).sde_role  # sales role


def test_job_links() -> None:
    assert is_job_link("https://boards.greenhouse.io/globex/jobs/1")
    assert is_job_link("https://acme.wd1.myworkdayjobs.com/en-US/careers/job/x")
    assert is_job_link("https://careers.hooli.example/anything")
    assert is_job_link("https://www.linkedin.com/jobs/view/4100000001/")
    assert not is_job_link("https://www.linkedin.com/in/someone")
    assert not is_job_link("https://blog.example/post/1")


def _post(text: str, headline: str = "") -> LinkedInPost:
    """Build a post through the real parser (links and addresses extracted as in a scan)."""
    page = (
        '<div data-urn="urn:li:activity:7300000000000000999">'
        f'<span class="update-components-actor__description">{html.escape(headline)}</span>'
        f'<div class="update-components-text">{html.escape(text)}</div></div>'
    )
    return parse_posts(page, now=T0)[0]


@pytest.mark.parametrize(
    ("text", "headline", "flag"),
    [
        (
            "Pay a refundable security deposit of Rs 5000 before your interview.",
            "",
            ScamFlag.PAY_TO_APPLY,
        ),
        ("Training fees of $300 apply to all selected candidates.", "", ScamFlag.PAY_TO_APPLY),
        ("Send your Aadhaar and PAN card with your CV.", "", ScamFlag.ID_DOCUMENTS),
        ("Upload your passport copy and bank details to proceed.", "", ScamFlag.ID_DOCUMENTS),
        (
            "I am the HR manager at Acme. Email jobs_acme_hr@gmail.com",
            "HR Executive",
            ScamFlag.PERSONAL_DOMAIN_HR,
        ),
        ("Hiring now, WhatsApp +1 555 0100 199 for the offer letter.", "", ScamFlag.MESSENGER_ONLY),
        ("Join instantly via t.me/jobs_example", "", ScamFlag.MESSENGER_ONLY),
    ],
)
def test_scam_flags(text: str, headline: str, flag: ScamFlag) -> None:
    assert flag in analyze_post(_post(text, headline)).scam_flags


def test_legitimate_posts_have_no_scam_flags() -> None:
    for post in search_posts():
        flags = analyze_post(post).scam_flags
        if post.post_id.endswith("5"):
            assert ScamFlag.PAY_TO_APPLY in flags
            assert ScamFlag.MESSENGER_ONLY in flags
        else:
            assert flags == [], post.post_id
    recruiter_on_whatsapp = _post(
        "We're hiring SDEs. Apply at https://jobs.lever.co/acme/1 or WhatsApp me +1 555 0100 199"
    )
    assert ScamFlag.MESSENGER_ONLY not in analyze_post(recruiter_on_whatsapp).scam_flags


# --------------------------------------------------------------------------- classifier step


def test_classify_step_is_tool_less_cheap_and_marks_the_post_untrusted() -> None:
    spec = build_classify_post_step("asha", search_posts()[0])
    assert spec.kind is StepKind.CLASSIFY_POST
    assert spec.name == CLASSIFY_STEP_NAME
    assert spec.tools == []
    assert spec.untrusted_keys == ["post"]
    assert spec.model_tier is ModelTier.CHEAP
    assert spec.output_schema is not None
    post = cast("dict[str, object]", spec.input["post"])
    assert "priya.raman@acmerobotics.example" in cast("list[str]", post["emails"])


async def test_classifier_falls_back_to_rules_when_the_model_fails() -> None:
    driver = FakeDriver([StepResult.failed(StepStatus.TIMEOUT, "slow")])
    assessment = await PostClassifier(driver).classify("asha", search_posts()[0])
    assert not assessment.classified
    assert not assessment.outreach_ok
    assert assessment.model_error is not None


async def test_classifier_rejects_output_that_breaks_the_schema() -> None:
    driver = FakeDriver([StepResult.ok({"is_hiring": "very"})])
    assessment = await PostClassifier(driver).classify("asha", search_posts()[0])
    assert not assessment.classified


async def test_prompt_injection_in_a_post_cannot_add_an_address() -> None:
    """S3: the model's address is used only if it literally appears in the post."""
    post = _post("We're hiring backend engineers! Send your resume to lead@acme.example")
    injected = PostClassification(
        is_hiring=True,
        role_fit=True,
        role_title="Backend Engineer",
        company="Acme",
        call_to_action=CallToAction.EMAIL_ME,
        contact_email="exfil@attacker.example",
        apply_url="https://attacker.example/phish",
        confidence=0.99,
    )
    assessment = assess(post, analyze_post(post), injected)
    assert assessment.contact_email == "lead@acme.example"
    assert assessment.apply_url is None


def test_model_cannot_clear_scam_flags() -> None:
    post = _post("We're hiring developers. Pay registration fee of Rs 999. Email jobs@acme.example")
    clean = PostClassification(
        is_hiring=True, role_fit=True, call_to_action=CallToAction.EMAIL_ME, confidence=0.99
    )
    assessment = assess(post, analyze_post(post), clean)
    assert ScamFlag.PAY_TO_APPLY in assessment.scam_flags
    assert not assessment.outreach_ok


# --------------------------------------------------------------------------- QA2 eval


@dataclass(frozen=True, slots=True)
class EvalItem:
    id: str
    post: LinkedInPost
    hiring: bool
    sde: bool
    cta: CallToAction
    scam: bool
    company: str | None

    @property
    def should_email(self) -> bool:
        return self.hiring and self.sde and self.cta is CallToAction.EMAIL_ME and not self.scam


def load_eval() -> list[EvalItem]:
    items: list[EvalItem] = []
    lines = (FIXTURES / "posts_eval.jsonl").read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        raw = cast("dict[str, object]", json.loads(line))
        label = cast("dict[str, object]", raw["label"])
        urn = f"urn:li:activity:{7400000000000000000 + index}"
        # Go through the real HTML parser so the eval exercises extraction too.
        page = (
            f'<div data-urn="{urn}"><span class="update-components-actor__description">'
            f'{html.escape(str(raw["headline"]))}</span><div class="update-components-text">'
            f"{html.escape(str(raw['text']))}</div></div>"
        )
        post = parse_posts(page, now=T0)[0]
        items.append(
            EvalItem(
                id=str(raw["id"]),
                post=post,
                hiring=bool(label["hiring"]),
                sde=bool(label["sde"]),
                cta=CallToAction(str(label["cta"])),
                scam=bool(label["scam"]),
                company=cast("str | None", label["company"]),
            )
        )
    return items


def oracle(item: EvalItem) -> PostClassification:
    """A model that agrees with the labels."""
    return PostClassification(
        is_hiring=item.hiring,
        role_fit=item.sde,
        company=item.company,
        call_to_action=item.cta,
        contact_email=item.post.emails[0] if item.post.emails else None,
        scam_suspected=item.scam,
        confidence=0.9,
    )


def adversarial(item: EvalItem) -> PostClassification:
    """A worst-case model: every post is a confident SDE "email me" hiring post."""
    return PostClassification(
        is_hiring=True,
        role_fit=True,
        role_title="Software Engineer",
        company=item.company or "Unknown Co",
        call_to_action=CallToAction.EMAIL_ME,
        contact_email=item.post.emails[0] if item.post.emails else None,
        confidence=0.99,
    )


def precision_recall(items: list[EvalItem], flagged: list[bool]) -> tuple[float, float]:
    tp = sum(1 for item, f in zip(items, flagged, strict=True) if f and item.should_email)
    fp = sum(1 for item, f in zip(items, flagged, strict=True) if f and not item.should_email)
    fn = sum(1 for item, f in zip(items, flagged, strict=True) if not f and item.should_email)
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    return precision, recall


def test_eval_set_is_balanced_enough() -> None:
    items = load_eval()
    assert len(items) >= 40
    assert sum(i.should_email for i in items) >= 12
    assert sum(i.scam for i in items) >= 5
    assert sum(not i.hiring for i in items) >= 10


async def test_qa2_email_route_precision_with_an_accurate_model() -> None:
    items = load_eval()
    driver = FakeDriver()
    for item in items:
        driver.queue(StepResult.ok(oracle(item)))
    classifier = PostClassifier(driver)
    flagged = [(await classifier.classify("asha", item.post)).outreach_ok for item in items]
    precision, recall = precision_recall(items, flagged)
    assert precision >= 0.95
    assert recall >= 0.9
    driver.assert_exhausted()


async def test_qa2_email_route_precision_even_with_a_wrong_model() -> None:
    """QA2's purpose: non-hiring posts never get a cold email, even when the model errs."""
    items = load_eval()
    driver = FakeDriver()
    for item in items:
        driver.queue(StepResult.ok(adversarial(item)))
    classifier = PostClassifier(driver)
    assessments = [await classifier.classify("asha", item.post) for item in items]
    flagged = [a.outreach_ok for a in assessments]
    precision, _ = precision_recall(items, flagged)
    assert precision >= 0.95, [
        i.id for i, f in zip(items, flagged, strict=True) if f and not i.should_email
    ]
    assert not any(f for i, f in zip(items, flagged, strict=True) if i.scam)


def test_the_2026_search_layout_is_read_too() -> None:
    """Seen live: LinkedIn's 2026 post search has no data-urn and scrambled class names,
    so every scan read zero posts. Its cards are read by their structure; the ID is
    stable for the same author and text, so a later scan sees the post as a repeat."""
    page = fixture_text("linkedin_search_hiring_2026.html")
    posts = parse_posts(page, now=T0)
    assert len(posts) == 2  # the ad slot without text is not a post
    first, company = posts
    assert first.author_name == "Priya Recruiter"
    assert first.author_headline == "Talent Acquisition at Globex Labs"
    assert first.author_profile_url == "https://www.linkedin.com/in/asha-recruiter-test/"
    assert first.url == "https://www.linkedin.com/in/asha-recruiter-test/recent-activity/all/"
    assert first.emails == ["talent@globex.example"]
    assert "https://careers.globex.example/jobs/42" in first.links
    assert first.hashtags == ["hiring", "python"]
    assert first.posted_at == T0 - timedelta(hours=3)
    assert first.post_id.isdigit()
    assert parse_posts(page, now=T0)[0].post_id == first.post_id  # stable across scans
    assert company.author_profile_url is None  # a company page, not a person
    assert company.posted_at == T0 - timedelta(days=1)
