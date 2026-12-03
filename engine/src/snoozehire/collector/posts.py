"""Deterministic parsing of LinkedIn post search results and feed pages (D1, X4).

LinkedIn renders each post as an element carrying an activity URN
(``data-urn="urn:li:activity:<id>"``, sometimes ``share`` or ``ugcPost``) with an actor
block (name, headline, age) and a text block. The parser keeps several selector
fallbacks because LinkedIn renames classes often; screen-reader-only duplicates
(``.visually-hidden``) are dropped so text is not doubled.

All extracted text is untrusted (S3): it is only ever handed to tool-less model runs.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
from pydantic import AwareDatetime, Field

from snoozehire.contracts._base import ContractModel
from snoozehire.outreach.addresses import extract_emails

__all__ = [
    "LinkedInPost",
    "parse_posts",
    "parse_profile_company",
    "parse_relative_age",
]

_URN = re.compile(r"urn:li:(activity|share|ugcPost):(\d{6,25})")
_HASHTAG = re.compile(r"(?<![\w&])#(\w{2,60})")
_AGE = re.compile(r"\b(\d{1,3})\s*(s|m|min|h|hr|d|w|mo|y|yr)\b", re.IGNORECASE)
_URL_IN_TEXT = re.compile(r"(?:https?://|www\.|lnkd\.in/)[^\s<>()\"']+", re.IGNORECASE)

_CONTAINERS = (
    "[data-urn*='urn:li:activity:']",
    "[data-urn*='urn:li:share:']",
    "[data-urn*='urn:li:ugcPost:']",
    "[data-id*='urn:li:activity:']",
)
_ACTOR_NAME = (
    ".update-components-actor__title",
    ".update-components-actor__name",
    ".feed-shared-actor__name",
)
_ACTOR_HEADLINE = (
    ".update-components-actor__description",
    ".feed-shared-actor__description",
)
_ACTOR_AGE = (
    ".update-components-actor__sub-description",
    ".feed-shared-actor__sub-description",
)
_ACTOR_LINK = (
    "a.update-components-actor__meta-link",
    "a.update-components-actor__image",
    "a.feed-shared-actor__container-link",
)
_TEXT = (
    ".update-components-text",
    ".feed-shared-inline-show-more-text",
    ".feed-shared-update-v2__description",
    ".feed-shared-text",
)


class LinkedInPost(ContractModel):
    """One post as seen on a search or feed page (D1, D4). Text fields are untrusted."""

    post_id: str = Field(pattern=r"^\d{6,25}$", description="The numeric activity ID.")
    urn: str
    url: str
    author_name: str = ""
    author_headline: str = ""
    author_profile_url: str | None = None
    text: str = ""
    links: list[str] = Field(default_factory=list[str])
    emails: list[str] = Field(default_factory=list[str])
    hashtags: list[str] = Field(default_factory=list[str])
    age_text: str = ""
    posted_at: AwareDatetime | None = None


def _text(node: Tag | None) -> str:
    if node is None:
        return ""
    for hidden in node.select(".visually-hidden, .a11y-text"):
        hidden.decompose()
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()


def _first(scope: Tag, selectors: tuple[str, ...]) -> Tag | None:
    for selector in selectors:
        found = scope.select_one(selector)
        if found is not None:
            return found
    return None


def _href(tag: Tag) -> str | None:
    value = tag.get("href")
    return value if isinstance(value, str) else None


def _unwrap_redirect(url: str) -> str:
    """LinkedIn wraps outbound links as ``/redir/redirect?url=...``; unwrap them."""
    parts = urlsplit(url)
    if parts.path.startswith("/redir/redirect") or parts.path.startswith("/safety/go"):
        target = parse_qs(parts.query).get("url")
        if target:
            return unquote(target[0])
    return url


def _is_internal(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host.endswith("linkedin.com"):
        return False
    return not parts.path.startswith("/jobs/view")


def _links(text_node: Tag | None, text: str, base_url: str) -> list[str]:
    links: list[str] = []
    if text_node is not None:
        for anchor in text_node.select("a[href]"):
            href = _href(anchor)
            if not href or href.startswith(("#", "mailto:", "javascript:")):
                continue
            absolute = _unwrap_redirect(urljoin(base_url, href))
            if absolute.startswith("http") and not _is_internal(absolute):
                links.append(absolute)
    for match in _URL_IN_TEXT.finditer(text):
        raw = match.group(0).rstrip(".,;:!?)")
        links.append(raw if raw.startswith("http") else f"https://{raw}")
    return list(dict.fromkeys(links))


def parse_relative_age(age_text: str, now: datetime) -> datetime | None:
    """Turn LinkedIn's ``"3h • Edited"`` style age into an approximate timestamp."""
    match = _AGE.search(age_text)
    if match is None:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    delta = {
        "s": timedelta(seconds=amount),
        "m": timedelta(minutes=amount),
        "min": timedelta(minutes=amount),
        "h": timedelta(hours=amount),
        "hr": timedelta(hours=amount),
        "d": timedelta(days=amount),
        "w": timedelta(weeks=amount),
        "mo": timedelta(days=30 * amount),
        "y": timedelta(days=365 * amount),
        "yr": timedelta(days=365 * amount),
    }[unit]
    return now - delta


def _profile_url(container: Tag, base_url: str) -> str | None:
    anchor = _first(container, _ACTOR_LINK)
    candidates = [anchor] if anchor is not None else []
    candidates.extend(container.select("a[href*='/in/']"))
    for candidate in candidates:
        href = _href(candidate)
        if href and "/in/" in href:
            absolute = urljoin(base_url, href)
            parts = urlsplit(absolute)
            return f"{parts.scheme}://{parts.netloc}{parts.path}"
    return None


_CARDS = "[role=listitem][componentkey^='update-card']"
"""A post card of LinkedIn's 2026 search layout (class names are scrambled per build)."""
_CARD_TEXT = "[data-testid='expandable-text-box']"
_CARD_NOISE = frozenset({"Feed post", "Follow", "Following", "Promoted", "+ Follow"})
_DEGREE = re.compile(r"^•?\s*(1st|2nd|3rd\+?)$")
_AGE_ONLY = re.compile(r"^\d{1,3}\s*(s|m|min|h|hr|d|w|mo|y|yr)\b", re.IGNORECASE)


def _card_posts(
    soup: BeautifulSoup, *, now: datetime, base_url: str, seen: set[str]
) -> list[LinkedInPost]:
    """Posts of the 2026 search layout (seen live: no ``data-urn`` and no stable class
    names, so the old selectors found nothing and every scan read zero posts).

    The card does not carry the post's activity ID: a stable ID is made from the author
    and the text (the same post on a later scan gets the same ID), and the post's link
    is the author's recent activity. Before the text the card reads: author name, the
    connection degree, the headline, the age ("5m •"), "Follow"."""
    posts: list[LinkedInPost] = []
    for card in soup.select(_CARDS):
        box = card.select_one(_CARD_TEXT)
        if box is None:
            continue
        before: list[str] = []
        for piece in card.find_all(string=True):
            if piece.find_parent(attrs={"data-testid": "expandable-text-box"}) is not None:
                break
            words = " ".join(str(piece).split())
            if words and words not in _CARD_NOISE:
                before.append(words)
        text = _text(box)
        if not text:
            continue
        profile = _profile_url(card, base_url)
        age_text = next((t for t in before if _AGE_ONLY.match(t)), "")
        name = before[0] if before else ""
        headline = next(
            (t for t in before[1:] if t != age_text and not _DEGREE.match(t) and t != name), ""
        )
        digest = hashlib.sha256(f"{profile or name}|{text[:500]}".encode()).hexdigest()
        post_id = f"{int(digest[:15], 16):06d}"
        if post_id in seen:
            continue
        seen.add(post_id)
        mailtos = [
            (_href(a) or "").removeprefix("mailto:").split("?", 1)[0]
            for a in card.select("a[href^='mailto:']")
        ]
        url = f"{profile.rstrip('/')}/recent-activity/all/" if profile else base_url
        posts.append(
            LinkedInPost(
                post_id=post_id,
                urn=f"urn:snoozehire:post:{post_id}",
                url=url,
                author_name=name,
                author_headline=headline,
                author_profile_url=profile,
                text=text,
                links=_links(box, text, base_url),
                emails=list(dict.fromkeys(extract_emails(" ".join([text, *mailtos])))),
                hashtags=list(dict.fromkeys(h.lower() for h in _HASHTAG.findall(text))),
                age_text=age_text,
                posted_at=parse_relative_age(age_text, now),
            )
        )
    return posts


def parse_posts(
    html: str, *, now: datetime, base_url: str = "https://www.linkedin.com/"
) -> list[LinkedInPost]:
    """Parse every post on a search-results or feed page, in page order, de-duplicated."""
    soup = BeautifulSoup(html, "lxml")
    posts: list[LinkedInPost] = []
    seen: set[str] = set()
    containers: list[Tag] = []
    for selector in _CONTAINERS:
        containers.extend(soup.select(selector))
    posts.extend(_card_posts(soup, now=now, base_url=base_url, seen=seen))
    for container in containers:
        raw = container.get("data-urn") or container.get("data-id")
        match = _URN.search(raw if isinstance(raw, str) else "")
        if match is None or match.group(2) in seen:
            continue
        # Skip containers nested inside another post (reshares render the original inside).
        parent = container.find_parent(attrs={"data-urn": _URN})
        if parent is not None and parent is not container:
            continue
        post_id = match.group(2)
        seen.add(post_id)
        text_node = _first(container, _TEXT)
        text = _text(text_node)
        age_text = _text(_first(container, _ACTOR_AGE))
        urn = f"urn:li:activity:{post_id}"
        links = _links(text_node, text, base_url)
        mailtos = [
            (_href(a) or "").removeprefix("mailto:").split("?", 1)[0]
            for a in container.select("a[href^='mailto:']")
        ]
        posts.append(
            LinkedInPost(
                post_id=post_id,
                urn=urn,
                url=urljoin(base_url, f"/feed/update/{urn}/"),
                author_name=_text(_first(container, _ACTOR_NAME)),
                author_headline=_text(_first(container, _ACTOR_HEADLINE)),
                author_profile_url=_profile_url(container, base_url),
                text=text,
                links=links,
                emails=list(dict.fromkeys(extract_emails(" ".join([text, *mailtos])))),
                hashtags=list(dict.fromkeys(h.lower() for h in _HASHTAG.findall(text))),
                age_text=age_text,
                posted_at=parse_relative_age(age_text, now),
            )
        )
    return posts


_EXPERIENCE_COMPANY = (
    "#experience ~ div .pvs-entity__caption-wrapper",
    "[data-field='experience_company_logo'] span[aria-hidden='true']",
    ".pv-text-details__right-panel-item-text",
    ".top-card-layout__first-subline .top-card-link__description",
    "[data-test='current-company']",
)


def parse_profile_company(html: str) -> str | None:
    """Read the current company from a profile page's top card (O2), best effort."""
    soup = BeautifulSoup(html, "lxml")
    for selector in _EXPERIENCE_COMPANY:
        node = soup.select_one(selector)
        text = _text(node)
        if text:
            return text.split("·", 1)[0].strip() or None
    return None
