"""Resume import: source lines -> fact bank with source references (ON1, ON2, ON9).

The parser is deterministic and conservative: every fact's text is copied from the
member's own document, with the file name, a locator and the original excerpt. Roles,
education and certifications are ``locked`` (titles and dates must be reproduced
verbatim, BF8). Lines it cannot place are returned as ``unplaced`` for the member to
confirm (ON1), never guessed into facts.

Contact details (email, phone) go to the profile, not into the fact bank, so they are
never sent to a model run that does not need them. Links (GitHub, portfolio, LeetCode)
become ``link`` facts (ON9). Years per skill are only recorded when the resume states
them ("Python (4 yrs)"); estimates from role dates are returned as suggestions for the
member to confirm.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from pydantic import ValidationError

from snoozehire.contracts.resume import (
    ContactInfo,
    FactBank,
    FactBankItem,
    FactKind,
    FactSource,
    ImportFormat,
)
from snoozehire.scoring.ats import DateRange, find_date_ranges
from snoozehire.scoring.terms import (
    Vocabulary,
    canonical_skill,
    display_name,
    find_terms,
    fold,
)

from .readers import SourceLine, read_lines

__all__ = ["ImportResult", "ResumeImporter", "import_resume"]

_ENTRY_KINDS: dict[str, FactKind] = {
    "experience": FactKind.ROLE,
    "education": FactKind.EDUCATION,
    "projects": FactKind.PROJECT,
    "open_source": FactKind.OPEN_SOURCE,
}

_SECTIONS: dict[str, tuple[str, ...]] = {
    "summary": ("summary", "profile", "professional summary", "about me", "about", "objective"),
    "experience": (
        "experience",
        "work experience",
        "professional experience",
        "employment",
        "employment history",
        "work history",
        "internships",
    ),
    "education": ("education", "academic background", "education and training"),
    "skills": (
        "skills",
        "technical skills",
        "core skills",
        "skills and tools",
        "technologies",
        "tech stack",
    ),
    "projects": ("projects", "personal projects", "selected projects", "side projects"),
    "open_source": ("open source", "open source contributions", "open-source contributions"),
    "certifications": ("certifications", "certificates", "licenses and certifications"),
    "awards": ("awards", "achievements", "honors", "honours", "awards and achievements"),
    "links": ("links", "profiles", "online presence"),
}
_HEADING_INDEX = {fold(alias): name for name, aliases in _SECTIONS.items() for alias in aliases}

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<![\w/])\+?\d[\d ()-]{7,}\d(?![\w/])")
_URL = re.compile(
    r"(?:https?://)?(?:www\.)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/[\w./%#?=&-]*)?", re.IGNORECASE
)
_LINK_HOSTS = {
    "github.com": "github",
    "gitlab.com": "gitlab",
    "linkedin.com": "linkedin",
    "leetcode.com": "leetcode",
    "codeforces.com": "codeforces",
    "kaggle.com": "kaggle",
}
_YEARS_IN_SKILL = re.compile(
    r"^(?P<name>.+?)\s*[(\[]\s*(?P<years>\d+(?:\.\d+)?)\+?\s*(?:years?|yrs?)\s*[)\]]$", re.I
)
_SKILL_SPLIT = re.compile(r"\s*(?:,|;|\||\u2022|\u00b7)\s*")
_SEPARATORS = " |,-\u2013\u2014\u00b7\t"
_YEAR = re.compile(r"(?:19|20)\d{2}")


@dataclass(slots=True)
class ImportResult:
    """What the importer found, for the member to confirm (ON1)."""

    fact_bank: FactBank
    contact: ContactInfo | None
    links: dict[str, str] = field(default_factory=dict[str, str])
    suggested_years: dict[str, float] = field(default_factory=dict[str, float])
    unplaced: list[SourceLine] = field(default_factory=list[SourceLine])
    warnings: list[str] = field(default_factory=list[str])


def _section_of(line: SourceLine) -> str | None:
    text = fold(line.text.strip().rstrip(":"))
    if len(text.split()) > 5:
        return None
    return _HEADING_INDEX.get(text)


def _point(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}" if month else f"{year:04d}"


def _period(rng: DateRange) -> tuple[str, str]:
    start = _point(*rng.start)
    end = "present" if rng.end is None else _point(*rng.end)
    return start, end


_DATE_SPAN = re.compile(
    r"(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+)?\d{4}"
    r"(?:\s*(?:-|to|\u2013|\u2014)\s*(?:(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+)?\d{4}|present|current|now|today))?",
    re.IGNORECASE,
)


def _strip_dates(text: str) -> str:
    """The entry text without its date range and trailing separators."""
    cleaned = _DATE_SPAN.sub("", text)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\s*\|\s*(\|\s*)+", " | ", cleaned)
    return cleaned.strip(_SEPARATORS).strip()


def _slug(value: str) -> str:
    value = fold(value).replace("++", "pp").replace("#", "sharp")
    return re.sub(r"[^a-z0-9.]+", "-", value).strip("-.") or "x"


class _Builder:
    """Accumulates facts with unique IDs and source references."""

    def __init__(self, file_name: str, fmt: ImportFormat) -> None:
        self.file_name = file_name
        self.fmt = fmt
        self.items: list[FactBankItem] = []
        self._ids: set[str] = set()
        self._counters: dict[str, int] = {}

    def new_id(self, prefix: str, hint: str | None = None) -> str:
        if hint is not None:
            base = f"{prefix}-{_slug(hint)}"[:100]
            candidate, n = base, 1
            while candidate in self._ids:
                n += 1
                candidate = f"{base}-{n}"
        else:
            n = self._counters.get(prefix, 0) + 1
            candidate = f"{prefix}-{n}"
            while candidate in self._ids:
                n += 1
                candidate = f"{prefix}-{n}"
            self._counters[prefix] = n
        self._ids.add(candidate)
        return candidate

    def add(
        self,
        kind: FactKind,
        text: str,
        lines: Sequence[SourceLine],
        *,
        fid: str | None = None,
        extra: Mapping[str, object] | None = None,
        **fields: object,
    ) -> FactBankItem:
        source = FactSource(
            file_name=self.file_name,
            format=self.fmt,
            locator=lines[0].locator
            if len(lines) == 1
            else f"{lines[0].locator}-{lines[-1].locator}",
            excerpt=" ".join(ln.text for ln in lines)[:500],
        )
        item = FactBankItem.model_validate(
            {
                "id": fid or self.new_id(kind.value.replace("_", "-")),
                "kind": kind,
                "text": text,
                "source": source,
                **(extra or {}),
                **fields,
            }
        )
        self.items.append(item)
        return item

    def extend(
        self, item: FactBankItem, lines: Sequence[SourceLine], vocabulary: Vocabulary
    ) -> FactBankItem:
        """Join a wrapped continuation line onto ``item``."""
        text = " ".join(ln.text for ln in lines)
        source = item.source.model_copy(
            update={
                "excerpt": text[:500],
                "locator": f"{lines[0].locator}-{lines[-1].locator}",
            }
        )
        new = item.model_copy(
            update={"text": text, "skills": _skills_in(text, vocabulary), "source": source}
        )
        self.items[self.items.index(item)] = new
        return new


def _header_contact(
    lines: Sequence[SourceLine],
) -> tuple[str | None, str | None, str | None, list[tuple[str, SourceLine]]]:
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    urls: list[tuple[str, SourceLine]] = []
    for line in lines:
        text = line.text
        email = email or next(iter(_EMAIL.findall(text)), None)
        without_email = _EMAIL.sub(" ", text)
        phone = phone or next(iter(_PHONE.findall(without_email)), None)
        urls.extend(
            (u, line) for u in _URL.findall(without_email) if "." in u and not u[0].isdigit()
        )
        bare = _URL.sub(" ", _PHONE.sub(" ", without_email)).strip(_SEPARATORS + " ")
        if (
            name is None
            and bare
            and len(bare.split()) <= 5
            and not any(ch.isdigit() for ch in bare)
        ) and _section_of(line) is None:
            name = bare
    return name, email, phone.strip() if phone else None, urls


def _url_key(url: str) -> str:
    return re.sub(r"^(?:https?://)?(?:www\.)?", "", url.lower()).rstrip("/")


def _unique_urls(urls: Iterable[tuple[str, SourceLine]]) -> list[tuple[str, SourceLine]]:
    """One URL per address, preferring the spelling with a scheme."""
    best: dict[str, tuple[str, SourceLine]] = {}
    for raw, line in urls:
        url = raw.rstrip(".,;)")
        key = _url_key(url)
        if key not in best or (url.startswith("http") and not best[key][0].startswith("http")):
            best[key] = (url, line)
    return list(best.values())


def _link_label(url: str) -> str:
    host = re.sub(r"^(?:https?://)?(?:www\.)?", "", url.lower()).split("/", 1)[0]
    return _LINK_HOSTS.get(host, "portfolio")


class ResumeImporter:
    """Deterministic importer: source lines -> :class:`ImportResult` (ON2).

    ``extra_skills`` extends the vocabulary used to tag bullets with skills.
    ``reference_date`` is "today" for skill-year suggestions on current roles.
    """

    def __init__(
        self, *, extra_skills: Iterable[str] = (), reference_date: datetime | None = None
    ) -> None:
        self._extra = list(extra_skills)
        self._today = (reference_date or datetime.now(UTC)).date()

    # ------------------------------------------------------------------ public

    def import_file(self, path: Path, *, member_id: str, version: int = 1) -> ImportResult:
        """Read and parse ``path``. Only the file *name* is kept as the source."""
        fmt, lines = read_lines(path)
        return self.parse(lines, member_id=member_id, file_name=path.name, fmt=fmt, version=version)

    def parse(
        self,
        lines: Sequence[SourceLine],
        *,
        member_id: str,
        file_name: str,
        fmt: ImportFormat,
        version: int = 1,
    ) -> ImportResult:
        """Parse already-read source lines into a fact bank."""
        builder = _Builder(file_name, fmt)
        sections: list[tuple[str, list[SourceLine]]] = [("header", [])]
        for line in lines:
            section = _section_of(line)
            if section is not None:
                sections.append((section, []))
            else:
                sections[-1][1].append(line)
        result_unplaced: list[SourceLine] = []
        warnings: list[str] = []
        header_lines = sections[0][1]
        name, email, phone, urls = _header_contact(header_lines)
        links: dict[str, str] = {}
        skill_names: list[str] = []
        for section, body in sections[1:]:
            if section == "skills":
                skill_names.extend(self._skills(builder, body))
        vocabulary = Vocabulary.builtin().merged(
            Vocabulary.from_names([*skill_names, *self._extra])
        )
        for section, body in sections[1:]:
            if section == "skills":
                continue
            if section == "links":
                urls.extend((u, ln) for ln in body for u in _URL.findall(_EMAIL.sub(" ", ln.text)))
                continue
            handler = {
                "summary": self._summary,
                "experience": self._entries,
                "education": self._entries,
                "projects": self._entries,
                "open_source": self._entries,
                "certifications": self._list,
                "awards": self._list,
            }[section]
            result_unplaced.extend(handler(builder, section, body, vocabulary))
        for url, url_line in _unique_urls(urls):
            label = _link_label(url)
            key = label if label not in links else f"{label}-{len(links) + 1}"
            links[key] = url
            builder.add(
                FactKind.LINK,
                url,
                [SourceLine(url, url_line.locator)],
                fid=builder.new_id("link", key),
            )
        if not builder.items:
            warnings.append("no facts found: is the file a scanned image or an unusual layout?")
        contact: ContactInfo | None = None
        if name and email:
            try:
                contact = ContactInfo(full_name=name, email=email, phone=phone, links=links)
            except ValidationError:
                warnings.append(
                    "the contact details could not be read cleanly; please confirm them"
                )
        else:
            warnings.append("name or email not found in the header; please enter them")
        bank = FactBank(member_id=member_id, version=version, items=builder.items)
        return ImportResult(
            fact_bank=bank,
            contact=contact,
            links=links,
            suggested_years=self._suggest_years(bank),
            unplaced=result_unplaced,
            warnings=warnings,
        )

    # ------------------------------------------------------------------ sections

    @staticmethod
    def _skills(builder: _Builder, body: Sequence[SourceLine]) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        for line in body:
            text = line.text
            head, sep, tail = text.partition(":")
            if sep and len(head.split()) <= 4:
                text = tail
            for raw in _SKILL_SPLIT.split(text):
                raw = raw.strip(" .")
                if not raw or len(raw) > 60:
                    continue
                years: float | None = None
                match = _YEARS_IN_SKILL.match(raw)
                if match:
                    raw, years = match.group("name").strip(), float(match.group("years"))
                key = canonical_skill(raw)
                if key in seen:
                    continue
                seen.add(key)
                names.append(raw)
                builder.add(
                    FactKind.SKILL,
                    raw,
                    [line],
                    fid=builder.new_id("skill", key),
                    years=years,
                )
        return names

    @staticmethod
    def _summary(
        builder: _Builder, section: str, body: Sequence[SourceLine], vocabulary: Vocabulary
    ) -> list[SourceLine]:
        del section
        if body:
            text = " ".join(ln.text for ln in body)
            builder.add(FactKind.SUMMARY, text, body, skills=_skills_in(text, vocabulary))
        return []

    @staticmethod
    def _list(
        builder: _Builder, section: str, body: Sequence[SourceLine], vocabulary: Vocabulary
    ) -> list[SourceLine]:
        kind = FactKind.CERTIFICATION if section == "certifications" else FactKind.AWARD
        for line in body:
            extra: dict[str, object] = {"skills": _skills_in(line.text, vocabulary)}
            ranges = find_date_ranges(line.text)
            years = re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", line.text)
            if ranges:
                extra["start"], extra["end"] = _period(ranges[0])
            elif years:
                extra["start"] = extra["end"] = years[-1]
            extra["locked"] = kind is FactKind.CERTIFICATION
            builder.add(kind, line.text, [line], extra=extra)
        return []

    def _entries(
        self, builder: _Builder, section: str, body: Sequence[SourceLine], vocabulary: Vocabulary
    ) -> list[SourceLine]:
        kind = _ENTRY_KINDS[section]
        titled = kind in {FactKind.PROJECT, FactKind.OPEN_SOURCE}
        unplaced: list[SourceLine] = []
        parent: FactBankItem | None = None
        last: FactBankItem | None = None
        last_lines: list[SourceLine] = []
        lines = list(body)
        i = 0
        while i < len(lines):
            line = lines[i]
            nxt = lines[i + 1] if i + 1 < len(lines) else None
            dated = bool(find_date_ranges(line.text)) and len(line.text) <= 160
            next_dated = nxt is not None and not nxt.bullet and bool(find_date_ranges(nxt.text))
            used = [line]
            header_text: str | None = None
            if line.bullet:
                pass
            elif dated:
                header_text = _strip_dates(line.text) or line.text
            elif next_dated and nxt is not None and len(line.text.split()) <= 8:
                # Two-line header: "Example Corp" then "Software Engineer | 2022 - Present".
                rest = _strip_dates(nxt.text)
                header_text = f"{rest}, {line.text}" if rest else line.text
                used.append(nxt)
                i += 1
            elif titled and (parent is None or _looks_like_header(line)):
                header_text = line.text
            if header_text is not None:
                source_text = " ".join(u.text for u in used)
                ranges = find_date_ranges(source_text)
                tech: list[str] = []
                if titled and "|" in header_text:
                    header_text, _, stack = header_text.partition("|")
                    header_text = header_text.strip()
                    for token in (t.strip() for t in _SKILL_SPLIT.split(stack)):
                        if _YEAR.fullmatch(token):
                            ranges = ranges or [DateRange((int(token), 0), (int(token), 0), "year")]
                        elif token:
                            tech.append(token)
                extra: dict[str, object] = {
                    "skills": list(dict.fromkeys([*tech, *_skills_in(header_text, vocabulary)]))
                }
                if ranges:
                    extra["start"], extra["end"] = _period(ranges[0])
                extra["locked"] = kind in {FactKind.ROLE, FactKind.EDUCATION}
                parent = builder.add(kind, header_text, used, extra=extra)
                last, last_lines = parent, used
            elif parent is None:
                unplaced.append(line)
            elif last is parent and not line.bullet and _is_detail(line):
                unplaced.append(line)  # a location or team line under the header
            elif (
                last is not None
                and last.kind is FactKind.BULLET
                and not line.bullet
                and not _looks_like_header(line)
                and _continues(line, last_lines)
            ):
                last_lines = [*last_lines, line]
                last = builder.extend(last, last_lines, vocabulary)
            else:
                last = builder.add(
                    FactKind.BULLET,
                    line.text,
                    [line],
                    parent_id=parent.id,
                    skills=_skills_in(line.text, vocabulary),
                )
                last_lines = [line]
            i += 1
        return unplaced

    # ------------------------------------------------------------------ years

    def _suggest_years(self, bank: FactBank) -> dict[str, float]:
        """Years per skill estimated from the roles whose bullets use it (to confirm)."""
        months: dict[str, int] = {}
        roles = {i.id: i for i in bank.items if i.kind is FactKind.ROLE and i.start}
        for role in roles.values():
            used: set[str] = set(map(canonical_skill, role.skills))
            for item in bank.items:
                if item.parent_id == role.id:
                    used.update(canonical_skill(s) for s in item.skills)
            span = _months(role.start or "", role.end, self._today)
            for skill in used:
                months[skill] = months.get(skill, 0) + span
        return {display_name(k): round(v / 12 * 2) / 2 for k, v in sorted(months.items()) if v > 0}


def _months(start: str, end: str | None, today: date) -> int:
    sy, sm = int(start[:4]), int(start[5:7]) if len(start) == 7 else 1
    if end is None or end == "present":
        ey, em = today.year, today.month
    else:
        ey, em = int(end[:4]), int(end[5:7]) if len(end) == 7 else 12
    return max((ey - sy) * 12 + (em - sm) + 1, 0)


def _looks_like_header(line: SourceLine) -> bool:
    """Dated, separated with ``|``, or a short line in Title Case."""
    text = line.text
    if find_date_ranges(text) or " | " in text:
        return True
    words = text.split()
    return 0 < len(words) <= 6 and all(w[:1].isupper() or not w[:1].isalpha() for w in words)


def _is_detail(line: SourceLine) -> bool:
    """A short line right under an entry header, such as "Pune, India"."""
    text = line.text.strip()
    return len(text.split()) <= 4 and not text.endswith((".", "!", "?"))


def _continues(line: SourceLine, previous: Sequence[SourceLine]) -> bool:
    """A wrapped line of the previous bullet (PDF text often breaks lines)."""
    if not previous:
        return False
    first = line.text[:1]
    return first.islower() or not previous[-1].text.rstrip().endswith((".", "!", "?"))


def _skills_in(text: str, vocabulary: Vocabulary) -> list[str]:
    return [display_name(t) for t in sorted(find_terms(text, vocabulary))]


def import_resume(path: Path, *, member_id: str, version: int = 1) -> ImportResult:
    """Import ``path`` with the default importer (ON2)."""
    return ResumeImporter().import_file(path, member_id=member_id, version=version)
