"""Deterministic ``extract`` (ADR-0005 tier 2): structured fields from the current page.

No model is involved. Values come, in order of trust, from schema.org ``JobPosting``
JSON-LD, Open Graph / meta tags, label-value pairs (``dt/dd``, ``th/td``, "Label:
value" lines) and the page heading. Every value is untrusted page text (S3) and is
truncated. Fields that cannot be found are listed in ``missing``.
"""

from __future__ import annotations

import json
import re
from typing import Any, cast

from bs4 import BeautifulSoup, Tag
from pydantic import JsonValue

from snoozehire.contracts.tools import ExtractOutput

__all__ = ["extract_fields", "job_posting_jsonld"]

_MAX_VALUE = 20_000
_SPACE = re.compile(r"\s+")
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "title": ("title", "job title", "position", "role", "job"),
    "company": ("company", "employer", "organization", "organisation", "hiring organization"),
    "location": ("location", "locations", "city", "office", "job location", "work location"),
    "description": ("description", "job description", "jd", "about the role", "summary"),
    "date_posted": ("date posted", "posted", "posted on", "date"),
    "employment_type": ("employment type", "job type", "type", "commitment"),
    "requisition_id": ("requisition id", "job id", "req id", "requisition", "job number"),
    "work_mode": ("workplace type", "work mode", "remote", "workplace"),
    "salary": ("salary", "compensation", "pay", "pay range", "base salary"),
}


def _clean(text: str) -> str:
    return _SPACE.sub(" ", text).strip()[:_MAX_VALUE]


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _as_dict(value: object) -> dict[str, Any] | None:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else None


def _jsonld_objects(soup: BeautifulSoup) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data: object = json.loads(script.get_text() or "null")
        except (json.JSONDecodeError, ValueError):
            continue
        stack: list[object] = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(cast("list[object]", item))
            elif (obj := _as_dict(item)) is not None:
                found.append(obj)
                graph = obj.get("@graph")
                if isinstance(graph, list):
                    stack.extend(cast("list[object]", graph))
    return found


def job_posting_jsonld(html: str) -> dict[str, str]:
    """Flatten the first schema.org ``JobPosting`` on the page into plain strings."""
    soup = BeautifulSoup(html, "html.parser")
    for obj in _jsonld_objects(soup):
        kind = obj.get("@type")
        kinds = cast("list[object]", kind) if isinstance(kind, list) else [kind]
        if "JobPosting" not in kinds:
            continue
        out: dict[str, str] = {}
        if isinstance(obj.get("title"), str):
            out["title"] = _clean(obj["title"])
        org = _as_dict(obj.get("hiringOrganization"))
        if org and isinstance(org.get("name"), str):
            out["company"] = _clean(org["name"])
        if isinstance(obj.get("description"), str):
            out["description"] = _clean(
                BeautifulSoup(obj["description"], "html.parser").get_text(" ")
            )
        for field, key in (("datePosted", "date_posted"), ("employmentType", "employment_type")):
            if isinstance(obj.get(field), str):
                out[key] = _clean(obj[field])
        ident = _as_dict(obj.get("identifier"))
        if ident and isinstance(ident.get("value"), str | int):
            out["requisition_id"] = str(ident["value"])
        locs_raw = obj.get("jobLocation")
        locs = cast("list[object]", locs_raw) if isinstance(locs_raw, list) else [locs_raw]
        places: list[str] = []
        for loc in locs:
            addr = _as_dict((_as_dict(loc) or {}).get("address"))
            if addr:
                parts = [
                    str(addr[k])
                    for k in ("addressLocality", "addressRegion", "addressCountry")
                    if isinstance(addr.get(k), str)
                ]
                if parts:
                    places.append(", ".join(parts))
        if places:
            out["location"] = "; ".join(places)
        if obj.get("jobLocationType") == "TELECOMMUTE":
            out["work_mode"] = "remote"
        return out
    return {}


def _label_pairs(soup: BeautifulSoup) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for dt in soup.find_all("dt"):
        dd = dt.find_next_sibling("dd")
        if isinstance(dd, Tag):
            pairs.setdefault(_key(dt.get_text(" ")), _clean(dd.get_text(" ")))
    for th in soup.find_all("th"):
        td = th.find_next_sibling("td")
        if isinstance(td, Tag):
            pairs.setdefault(_key(th.get_text(" ")), _clean(td.get_text(" ")))
    for line in soup.get_text("\n").splitlines():
        if ":" in line and len(line) < 300:
            label, _, value = line.partition(":")
            if 0 < len(label) <= 40 and value.strip():
                pairs.setdefault(_key(label), _clean(value))
    return pairs


def _meta(soup: BeautifulSoup) -> dict[str, str]:
    out: dict[str, str] = {}
    for meta in soup.find_all("meta"):
        name = meta.get("property") or meta.get("name")
        content = meta.get("content")
        if isinstance(name, str) and isinstance(content, str):
            out[name.lower()] = _clean(content)
    if "og:title" in out:
        out.setdefault("title", out["og:title"])
    if "og:site_name" in out:
        out.setdefault("company", out["og:site_name"])
    if "og:description" in out or "description" in out:
        out.setdefault("description", out.get("og:description") or out.get("description", ""))
    return out


def _coerce(value: str, schema: dict[str, Any]) -> JsonValue:
    kind = schema.get("type")
    if kind in {"number", "integer"}:
        match = re.search(r"-?\d[\d,]*(?:\.\d+)?", value)
        if match is None:
            return None
        number = float(match.group(0).replace(",", ""))
        return int(number) if kind == "integer" else number
    if kind == "boolean":
        lowered = value.strip().lower()
        if lowered in {"yes", "true", "y", "1", "remote"}:
            return True
        if lowered in {"no", "false", "n", "0"}:
            return False
        return None
    if kind == "array":
        return [p.strip() for p in re.split(r"[;,\n]", value) if p.strip()]
    return value


def extract_fields(html: str, json_schema: dict[str, JsonValue]) -> ExtractOutput:
    """Extract the fields described by ``json_schema['properties']`` from ``html``."""
    props_raw = json_schema.get("properties")
    props = cast("dict[str, Any]", props_raw) if isinstance(props_raw, dict) else {}
    soup = BeautifulSoup(html, "html.parser")
    jsonld = job_posting_jsonld(html)
    meta = _meta(soup)
    pairs = _label_pairs(soup)
    h1 = soup.find("h1")
    heading = _clean(h1.get_text(" ")) if isinstance(h1, Tag) else ""
    data: dict[str, JsonValue] = {}
    missing: list[str] = []
    for name, spec_raw in props.items():
        spec = cast("dict[str, Any]", spec_raw) if isinstance(spec_raw, dict) else {}
        canonical = _key(name).replace(" ", "_")
        aliases = {canonical, _key(name), *(_SYNONYMS.get(canonical, ()))}
        title = spec.get("title")
        if isinstance(title, str):
            aliases.add(_key(title))
        value: str | None = jsonld.get(canonical) or meta.get(canonical)
        if value is None:
            value = next((pairs[a] for a in aliases if a in pairs), None)
        if value is None and canonical == "title" and heading:
            value = heading
        coerced = _coerce(value, spec) if value else None
        if coerced is None or coerced == "":
            missing.append(name)
        else:
            data[name] = coerced
    return ExtractOutput(data=data, missing=missing)
