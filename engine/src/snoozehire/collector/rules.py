"""Deterministic post signals: hiring cues, calls to action and scam flags (D2, D3, D5, QA2).

These rules run on every post before and alongside the tool-less model classifier:

* the **scam flags** (D5) are computed only here, in code, and the model can add to
  them but never clear them: a flagged post is never acted on;
* the **call-to-action evidence** gates the "email me" route, so a cold email needs
  both the model *and* deterministic evidence (an address or an explicit "send your
  resume" cue) - this is what keeps non-hiring posts out of outreach (QA2).
"""

from __future__ import annotations

import re
from enum import StrEnum
from urllib.parse import urlsplit

from pydantic import Field

from snoozehire.contracts._base import ContractModel
from snoozehire.outreach.addresses import is_free_mail

from .posts import LinkedInPost

__all__ = [
    "JOB_LINK_HOSTS",
    "CallToAction",
    "RuleSignals",
    "ScamFlag",
    "analyze_post",
    "detect_scam_flags",
    "is_job_link",
    "is_sde_text",
]


class CallToAction(StrEnum):
    """How a hiring post asks candidates to respond (D2, D3)."""

    JOB_LINK = "job_link"
    EMAIL_ME = "email_me"
    DM_ME = "dm_me"
    COMMENT = "comment"
    NONE = "none"


class ScamFlag(StrEnum):
    """Scam signals that stop any action on a post (D5, S4)."""

    PAY_TO_APPLY = "pay_to_apply"
    ID_DOCUMENTS = "id_documents"
    PERSONAL_DOMAIN_HR = "personal_domain_hr"
    MESSENGER_ONLY = "messenger_only"
    MODEL_SUSPECTED = "model_suspected"


JOB_LINK_HOSTS: tuple[str, ...] = (
    "greenhouse.io",
    "lever.co",
    "myworkdayjobs.com",
    "workday.com",
    "ashbyhq.com",
    "smartrecruiters.com",
    "icims.com",
    "taleo.net",
    "workable.com",
    "naukri.com",
    "bamboohr.com",
    "recruitee.com",
    "breezy.hr",
    "jobvite.com",
    "wellfound.com",
)
"""Application-portal hosts whose links count as a job link."""

_JOB_PATH = re.compile(r"/(?:careers?|jobs?|join(?:-us)?|openings|positions|apply|vacanc)", re.I)
_SHORTENERS = ("lnkd.in", "bit.ly", "t.co", "forms.gle", "tinyurl.com")

_HIRING = re.compile(
    r"#hiring\b|#nowhiring|#wearehiring|\bwe(?:'re| are) hiring\b|\bis hiring\b|\bnow hiring\b|"
    r"\bhiring (?:for|a|an|now|!)|\bwe(?:'re| are) looking for\b|\blooking for (?:a |an )?"
    r"(?:senior |sr\.? |junior |jr\.? |lead |staff )?(?:software|backend|back-end|frontend|"
    r"front-end|full[- ]?stack|sde|engineer|developer|ml|data)|\bopen (?:roles?|positions?)\b|"
    r"\bjob opening|\bvacanc(?:y|ies)\b|\bjoin (?:our|my) team\b|\bopenings? (?:for|in)\b|"
    r"\bwe have (?:an? )?(?:opening|role|position)|(?:^|[.!\n]\s*)hiring\s*[:!-]",
    re.IGNORECASE,
)
_NOT_HIRING = re.compile(
    r"#opentowork|\bopen to work\b|\bi(?:'m| am) (?:actively |currently |now )?(?:looking|searching) "
    r"for (?:a |an |my )?(?:new )?(?:[\w-]+ ){0,3}(?:job|role|position|opportunit)|\bseeking (?:new )?(?:job|role|"
    r"opportunit)|\bi got (?:hired|placed|an offer)|\bexcited to (?:announce|share) (?:that )?"
    r"i(?:'ve| have)? (?:joined|started|accepted)|\bhappy to share that i\b|\bi was laid off\b|"
    r"\bmy last day\b|\bhelp me find\b|\breferral (?:request|needed)\b|\bcan anyone refer me\b",
    re.IGNORECASE,
)
_PROMO = re.compile(
    r"\bwebinar\b|\bbootcamp\b|\bcourse fee\b|\benrol(?:l|ment)\b|\bmentorship program\b|"
    r"\bresume review service\b|\blist of (?:companies|openings|jobs)\b|"
    r"\bcompanies (?:that are |who are )?(?:actively )?hiring\b|\bfull article\b",
    re.IGNORECASE,
)
_SDE = re.compile(
    r"\b(?:software|backend|back-end|frontend|front-end|full[- ]?stack|mobile|android|ios|"
    r"platform|infrastructure|devops|site reliability|sre|ml|machine learning|data|security|"
    r"embedded|cloud|qa|test)\s*(?:engineer|developer|dev|engineering)s?\b|\bsdes?\b|\bswes?\b|"
    r"\bsres?\b|\bdevops\b|"
    r"\b(?:python|java|golang|go|node(?:\.js)?|react|ruby|rust|c\+\+|\.net|scala|kotlin) "
    r"(?:engineer|developer|dev)s?\b|\bdevelopers?\b|\bprogrammers?\b",
    re.IGNORECASE,
)
_EMAIL_CUE = re.compile(
    r"\b(?:send|share|email|e-mail|mail|drop|forward|dm)\s+(?:me\s+|us\s+)?(?:your\s+)?(?:updated\s+)?"
    r"(?:resume|cv|profile|portfolio)s?\b|\b(?:email|e-mail|mail|write to|reach (?:out to )?me at|"
    r"contact me at|reach me at)\s*(?:me\s*)?(?:at|on|:|-)\s*[\w.+-]+@|"
    r"\bemail me\b|\bmail me\b|\bdrop (?:a |an )?(?:mail|email)\b|\binbox me your (?:resume|cv)\b",
    re.IGNORECASE,
)
_DM_CUE = re.compile(
    r"\bdm me\b|\bdm (?:for|if|to)\b|\bsend (?:me )?a dm\b|\bdirect message\b|\bmessage me\b|"
    r"\binbox me\b|\bping me\b|\bsend me a message\b|\bslide into my dms?\b|\bdms? (?:are )?open\b",
    re.IGNORECASE,
)
_COMMENT_CUE = re.compile(
    r"\bcomment (?:below|\"?interested\"?|'?interested'?|yes|with)\b|\bdrop a comment\b|"
    r"\bcomment (?:and|&) (?:i|we)(?:'ll| will)\b|\bcomment your\b",
    re.IGNORECASE,
)
_APPLY_CUE = re.compile(
    r"\bapply (?:here|now|at|via|through|using|on)\b|\bapplication link\b", re.I
)
_YEARS = re.compile(
    r"(\d{1,2}(?:\.\d)?)\s*(?:\+|plus)?\s*(?:(?:-|to|\u2013)\s*(\d{1,2}(?:\.\d)?)\s*)?(?:years?|yrs?)\b",
    re.IGNORECASE,
)

_PAY_TO_APPLY = re.compile(
    r"\b(?:registration|processing|training|application|security|onboarding|joining|"
    r"verification|refundable)\s+(?:fees?|charges?|deposits?|amount)\b|\bpay (?:a |the )?"
    r"(?:small )?(?:fee|deposit|amount)\b|\bpay\s*(?:rs\.?|inr|₹|\$|usd)\s*\d|\bfee of\s*"
    r"(?:rs\.?|inr|₹|\$|usd)?\s*\d|\b(?:₹|rs\.?|inr)\s*\d[\d,]*\s*(?:only\s*)?(?:to (?:apply|register)|"
    r"registration)",
    re.IGNORECASE,
)
_ID_DOCUMENTS = re.compile(
    r"\baadh?aar\b|\bpan card\b|\bpassport (?:copy|scan|number|details)\b|\bssn\b|"
    r"\bsocial security number\b|\bbank (?:account )?details\b|\bdriver'?s licen[cs]e (?:copy|scan)\b|"
    r"\b(?:send|share|upload|submit)\b.{0,40}\b(?:id proof|identity proof|photo id|"
    r"government id|national id)\b",
    re.IGNORECASE,
)
_HR_CLAIM = re.compile(
    r"\b(?:hr|human resources|recruiter|recruiting|talent acquisition|hiring manager|"
    r"hr manager|hr executive|placement officer)\b",
    re.IGNORECASE,
)
_MESSENGER = re.compile(r"\bwhats\s?app\b|\btelegram\b|\bt\.me/|\bwa\.me/|\bsignal app\b", re.I)
_PHONE = re.compile(r"(?:\+\d{1,3}[\s-]?)?(?:\d[\s-]?){9,12}\d")


class RuleSignals(ContractModel):
    """What the deterministic rules found in one post."""

    hiring: bool = False
    not_hiring: bool = False
    sde_role: bool = False
    ctas: list[CallToAction] = Field(default_factory=list[CallToAction])
    email_evidence: bool = Field(
        default=False, description="An address or an explicit 'send your resume' cue."
    )
    job_links: list[str] = Field(default_factory=list[str])
    years_min: float | None = None
    years_max: float | None = None
    scam_flags: list[ScamFlag] = Field(default_factory=list[ScamFlag])
    reasons: list[str] = Field(default_factory=list[str])


def is_sde_text(text: str | None) -> bool:
    """True when ``text`` names a software-engineering role (Q1 scope)."""
    return bool(text) and bool(_SDE.search(text or ""))


def _host(url: str) -> str:
    return (urlsplit(url if "//" in url else f"https://{url}").hostname or "").lower()


def is_job_link(url: str) -> bool:
    """True for links to an application portal, a careers page or a LinkedIn job."""
    host = _host(url)
    path = urlsplit(url if "//" in url else f"https://{url}").path
    if host.endswith("linkedin.com"):
        return path.startswith("/jobs/view")
    if any(host == h or host.endswith(f".{h}") for h in JOB_LINK_HOSTS):
        return True
    if host.startswith(("careers.", "jobs.", "apply.")):
        return True
    return bool(_JOB_PATH.search(path))


def detect_scam_flags(post: LinkedInPost) -> list[ScamFlag]:
    """Flag pay-to-apply, ID-document requests, personal-domain "HR" claims and
    messenger-only contact (D5). Flags are never cleared by the model."""
    text = f"{post.text}\n{post.author_headline}"
    flags: list[ScamFlag] = []
    if _PAY_TO_APPLY.search(text):
        flags.append(ScamFlag.PAY_TO_APPLY)
    if _ID_DOCUMENTS.search(text):
        flags.append(ScamFlag.ID_DOCUMENTS)
    personal = [e for e in post.emails if is_free_mail(e)]
    if personal and _HR_CLAIM.search(text) and not any(not is_free_mail(e) for e in post.emails):
        flags.append(ScamFlag.PERSONAL_DOMAIN_HR)
    has_messenger = bool(_MESSENGER.search(text))
    has_other_route = bool(post.emails) or any(is_job_link(link) for link in post.links)
    if (
        has_messenger
        and not has_other_route
        and (_PHONE.search(text) or "t.me/" in text.lower() or "wa.me/" in text.lower())
    ):
        flags.append(ScamFlag.MESSENGER_ONLY)
    return flags


def analyze_post(post: LinkedInPost) -> RuleSignals:
    """Run every rule on one post."""
    text = post.text
    reasons: list[str] = []
    hiring = bool(_HIRING.search(text)) or "hiring" in post.hashtags
    seeker = bool(_NOT_HIRING.search(text)) or "opentowork" in post.hashtags
    promo = bool(_PROMO.search(text))
    not_hiring = seeker or promo
    if hiring:
        reasons.append("hiring cue")
    if seeker:
        reasons.append("job-seeker or announcement cue")
    if promo:
        reasons.append("promotion or list, not a job")
    job_links = [link for link in post.links if is_job_link(link)]
    shortlinks = [link for link in post.links if _host(link) in _SHORTENERS]
    ctas: list[CallToAction] = []
    email_cue = bool(_EMAIL_CUE.search(text))
    company_emails = [e for e in post.emails if not is_free_mail(e)]
    if email_cue or company_emails or (post.emails and hiring):
        ctas.append(CallToAction.EMAIL_ME)
    if job_links or (shortlinks and _APPLY_CUE.search(text)):
        ctas.append(CallToAction.JOB_LINK)
        if not job_links:
            job_links = shortlinks
    if _DM_CUE.search(text):
        ctas.append(CallToAction.DM_ME)
    if _COMMENT_CUE.search(text):
        ctas.append(CallToAction.COMMENT)
    years_min: float | None = None
    years_max: float | None = None
    years = _YEARS.search(text)
    if years is not None:
        years_min = float(years.group(1))
        years_max = float(years.group(2)) if years.group(2) else None
        if years_max is not None and years_max < years_min:
            years_min, years_max = years_max, years_min
    flags = detect_scam_flags(post)
    if flags:
        reasons.append("scam flags: " + ", ".join(f.value for f in flags))
    return RuleSignals(
        hiring=hiring,
        not_hiring=not_hiring,
        sde_role=bool(_SDE.search(text)),
        ctas=ctas,
        email_evidence=email_cue or bool(post.emails),
        job_links=job_links,
        years_min=years_min,
        years_max=years_max,
        scam_flags=flags,
        reasons=reasons,
    )
