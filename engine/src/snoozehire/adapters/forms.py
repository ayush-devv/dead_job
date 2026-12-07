"""Deterministic HTML form parsing for tier-1 adapters (A5, X4).

Adapters read the page HTML through the gated session, parse the visible form fields
here (labels, kinds, options, required flags, honeypots) and then act on them with
``css=`` selectors, so every action still passes the submit gate and domain pinning.
The page HTML is untrusted (S3): it only ever becomes field labels and option texts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from bs4 import BeautifulSoup, Tag

from snoozehire.contracts.resume import FieldType, ScreeningQuestion

from .fields import clean_label, question_key

__all__ = [
    "Choice",
    "FieldKind",
    "FormField",
    "attr",
    "css_for",
    "find_button",
    "is_hidden",
    "parse_fields",
    "soup_of",
    "text_of",
]

_SIMPLE_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_HONEYPOT = re.compile(
    r"beecatcher|honeypot|hp[_-]?field|bot[_-]?(trap|field)|leave (this )?(blank|empty)", re.I
)
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)
_SKIP_TYPES = frozenset({"hidden", "submit", "button", "image", "reset"})
_SPACE = re.compile(r"\s+")


class FieldKind(StrEnum):
    """What kind of control a parsed field is."""

    TEXT = "text"
    TEXTAREA = "textarea"
    NUMBER = "number"
    DATE = "date"
    SELECT = "select"
    RADIO = "radio"
    CHECKBOX = "checkbox"
    CHECKBOXES = "checkboxes"
    """A group of checkboxes sharing one name: a "select all that apply" question."""
    FILE = "file"
    PASSWORD = "password"  # noqa: S105 - a field kind, not a secret


_FIELD_TYPES: dict[FieldKind, FieldType] = {
    FieldKind.TEXT: FieldType.TEXT,
    FieldKind.TEXTAREA: FieldType.TEXTAREA,
    FieldKind.NUMBER: FieldType.NUMBER,
    FieldKind.DATE: FieldType.DATE,
    FieldKind.SELECT: FieldType.SELECT,
    FieldKind.RADIO: FieldType.RADIO,
    FieldKind.CHECKBOX: FieldType.CHECKBOX,
    FieldKind.CHECKBOXES: FieldType.MULTISELECT,
    FieldKind.FILE: FieldType.FILE,
    FieldKind.PASSWORD: FieldType.TEXT,
}


@dataclass(frozen=True, slots=True)
class Choice:
    """One option of a select or radio group."""

    label: str
    value: str
    selector: str = ""


_MAX_CHOICES = 500
"""Options a question keeps: a whole country list (about 250), so the member's country
is never cut off (seen live: "India (+91)" is option 100 or so on LinkedIn)."""


@dataclass(frozen=True, slots=True)
class FormField:
    """One visible form field."""

    kind: FieldKind
    label: str
    selector: str
    name: str = ""
    required: bool = False
    options: tuple[Choice, ...] = field(default_factory=tuple[Choice, ...])
    max_length: int | None = None
    value: str = ""
    checked: bool = False
    suggestions: str = ""
    """For a type-ahead field (its value counts only when picked from its list): the id
    of the list it owns, or :data:`TYPEAHEAD` when the list gets its id only once open;
    '' for a plain field."""

    @property
    def key(self) -> str:
        """The canonical Q&A key (BF10)."""
        return question_key(self.label)

    def question(self) -> ScreeningQuestion:
        """This field as a :class:`ScreeningQuestion` for the answer provider."""
        return ScreeningQuestion(
            text=(self.label or self.name or "unlabelled field")[:2000],
            key=self.key,
            field_type=_FIELD_TYPES[self.kind],
            options=[c.label for c in self.options if c.value != "" or c.label][:_MAX_CHOICES],
            required=self.required,
            max_length=self.max_length,
            target=self.selector,
        )


def soup_of(html: str) -> BeautifulSoup:
    """Parse ``html`` (untrusted)."""
    return BeautifulSoup(html, "html.parser")


def attr(tag: Tag, name: str) -> str:
    """A tag attribute as a plain string ('' when missing)."""
    value = tag.get(name)
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return " ".join(value)


def text_of(tag: Tag | None) -> str:
    """Visible-ish text of ``tag`` with whitespace collapsed."""
    if tag is None:
        return ""
    return _SPACE.sub(" ", tag.get_text(" ")).strip()


def css_for(tag: Tag) -> str:
    """A ``css=`` selector that finds ``tag`` again on the live page."""
    tag_id = attr(tag, "id")
    if tag_id:
        return f"css=#{tag_id}" if _SIMPLE_ID.fullmatch(tag_id) else f'css=[id="{tag_id}"]'
    name = attr(tag, "name")
    kind = attr(tag, "type").lower()
    if name:
        selector = f'{tag.name}[name="{name}"]'
        if kind in {"radio", "checkbox"} and attr(tag, "value"):
            selector += f'[value="{attr(tag, "value")}"]'
        return f"css={selector}"
    automation = attr(tag, "data-automation-id")
    if automation:
        return f'css={tag.name}[data-automation-id="{automation}"]'
    return ""


def is_hidden(tag: Tag) -> bool:
    """True for honeypots and controls inside hidden containers."""
    if _HONEYPOT.search(
        " ".join((attr(tag, "name"), attr(tag, "id"), attr(tag, "class"), attr(tag, "aria-label")))
    ):
        return True
    node: Tag | None = tag
    while node is not None and node.name not in {"body", "[document]"}:
        if node.has_attr("hidden") or attr(node, "aria-hidden") == "true":
            return True
        if _HIDDEN_STYLE.search(attr(node, "style")):
            return True
        node = node.parent if isinstance(node.parent, Tag) else None
    return False


def _label_by_ids(soup: BeautifulSoup, ids: str) -> str:
    parts: list[str] = []
    for ref in ids.split():
        target = soup.find(id=ref)
        if isinstance(target, Tag):
            parts.append(text_of(target))
    return " ".join(p for p in parts if p)


def _own_label(soup: BeautifulSoup, tag: Tag, *, hints: bool = True) -> str:
    """A field's own label; with ``hints``, its placeholder or title when it has none.
    An empty ``<label for>`` (LinkedIn's late-2026 boxes, seen live) is no label: the
    wrapping label or the hints are read instead."""
    labelled = attr(tag, "aria-labelledby")
    if labelled:
        text = _label_by_ids(soup, labelled)
        if text:
            return text
    if attr(tag, "aria-label"):
        return attr(tag, "aria-label")
    tag_id = attr(tag, "id")
    if tag_id:
        label = soup.find("label", attrs={"for": tag_id})
        if isinstance(label, Tag) and text_of(label):
            return text_of(label)
    wrapper = tag.find_parent("label")
    if isinstance(wrapper, Tag):
        return text_of(wrapper)
    return attr(tag, "placeholder") or attr(tag, "title") if hints else ""


_LABEL_CLASS = re.compile(r"(?:^|[-_ ])label(?:$|[-_ ])", re.I)
_QUESTION_CLASS = re.compile(r"question", re.I)


def _question_text(tag: Tag) -> str:
    """The question a field sits under when it has no label of its own: the label-classed
    element of its question container that holds no field. Seen live (Lever custom
    questions): the question is ``div.application-label`` beside ``div.application-field``,
    so the input's placeholder ("Type your response") or its name ("cards[...][field0]")
    was asked instead and parked the job."""
    container = tag.find_parent(class_=_QUESTION_CLASS)
    if not isinstance(container, Tag):
        return ""
    for node in container.find_all(class_=_LABEL_CLASS):
        if node.find(["input", "select", "textarea"]) is None:
            text = text_of(node)
            if text:
                return text
    return ""


def _group_label(soup: BeautifulSoup, tag: Tag) -> str:
    group = tag.find_parent(attrs={"role": "radiogroup"}) or tag.find_parent("fieldset")
    if isinstance(group, Tag):
        labelled = attr(group, "aria-labelledby")
        if labelled:
            text = _label_by_ids(soup, labelled)
            if text:
                return text
        if attr(group, "aria-label"):
            return attr(group, "aria-label")
        legend = group.find("legend")
        if isinstance(legend, Tag):
            return text_of(legend)
    container = tag.find_parent(class_=re.compile(r"question|field|form-group|application", re.I))
    if isinstance(container, Tag):
        first = container.find(["label", "legend", "p", "span", "div"])
        if isinstance(first, Tag) and first.find("input") is None:
            return text_of(first)
    return _question_text(tag) or attr(tag, "name")


def _required(tag: Tag, label: str) -> bool:
    if tag.has_attr("required") or attr(tag, "aria-required") == "true":
        return True
    return label.strip().endswith("*")


def _kind(tag: Tag) -> FieldKind | None:
    if tag.name == "textarea":
        return FieldKind.TEXTAREA
    if tag.name == "select":
        return FieldKind.SELECT
    kind = attr(tag, "type").lower() or "text"
    if kind in _SKIP_TYPES:
        return None
    return {
        "radio": FieldKind.RADIO,
        "checkbox": FieldKind.CHECKBOX,
        "file": FieldKind.FILE,
        "password": FieldKind.PASSWORD,
        "number": FieldKind.NUMBER,
        "date": FieldKind.DATE,
    }.get(kind, FieldKind.TEXT)


def parse_fields(html: str, *, scope: str | None = None) -> list[FormField]:
    """Return the visible fields of the page (or of the first ``scope`` match), in order."""
    soup = soup_of(html)
    root: Tag | BeautifulSoup = soup
    if scope:
        found = soup.select_one(scope)
        if found is None:
            return []
        root = found
    fields: list[FormField] = []
    groups: dict[str, list[Tag]] = {}
    boxes: dict[str, list[Tag]] = {}
    order: list[tuple[str, Tag]] = []
    for tag in root.select("input, select, textarea"):
        kind = _kind(tag)
        if kind is None or tag.has_attr("disabled") or is_hidden(tag):
            continue
        if kind is FieldKind.RADIO:
            name = attr(tag, "name") or attr(tag, "id")
            if name not in groups:
                groups[name] = []
                order.append(("radio", tag))
            groups[name].append(tag)
            continue
        if kind is FieldKind.CHECKBOX and attr(tag, "name"):
            name = attr(tag, "name")
            if name not in boxes:
                boxes[name] = []
                order.append(("boxes", tag))
            boxes[name].append(tag)
            continue
        order.append(("field", tag))
    for marker, tag in order:
        if marker == "radio":
            fields.append(_radio_field(soup, groups[attr(tag, "name") or attr(tag, "id")]))
        elif marker == "boxes" and len(boxes[attr(tag, "name")]) > 1:
            fields.append(_checkbox_group(soup, boxes[attr(tag, "name")]))
        else:
            fields.append(_plain_field(soup, tag))
    return [f for f in fields if f.selector]


def _checkbox_group(soup: BeautifulSoup, boxes: list[Tag]) -> FormField:
    """Checkboxes sharing one name ("question_123[]") as one "select all that apply"
    question. Seen live (Greenhouse): each box was asked on its own with its option as
    the question ("0-4 years"), so the job parked; the question is the group's label, or
    the ``description`` every box carries."""
    first = boxes[0]
    descriptions = {attr(b, "description").strip() for b in boxes}
    described = next(iter(descriptions)) if len(descriptions) == 1 else ""
    label = described or _group_label(soup, first)
    choices = tuple(
        Choice(
            label=clean_label(_option_label(soup, b, label)),
            value=attr(b, "value"),
            selector=css_for(b),
        )
        for b in boxes
    )
    return FormField(
        kind=FieldKind.CHECKBOXES,
        label=clean_label(label),
        selector=choices[0].selector,
        name=attr(first, "name"),
        required=any(_required(b, label) for b in boxes) or _starred(soup, label),
        options=choices,
        checked=any(b.has_attr("checked") for b in boxes),
    )


def _plain_field(soup: BeautifulSoup, tag: Tag) -> FormField:
    kind = _kind(tag) or FieldKind.TEXT
    label = (
        _own_label(soup, tag, hints=False)
        or _question_text(tag)
        or _own_label(soup, tag)
        or attr(tag, "name")
    )
    options: tuple[Choice, ...] = ()
    value = attr(tag, "value")
    if kind is FieldKind.SELECT:
        options = tuple(
            Choice(label=text_of(o), value=attr(o, "value") if o.has_attr("value") else text_of(o))
            for o in tag.find_all("option")
        )
        selected = tag.find("option", selected=True)
        value = text_of(selected) if isinstance(selected, Tag) else ""
    elif kind is FieldKind.TEXTAREA:
        value = text_of(tag)
    max_length = attr(tag, "maxlength")
    typeahead = attr(tag, "aria-autocomplete").lower() in {"list", "both"}
    return FormField(
        kind=kind,
        label=clean_label(label),
        selector=css_for(tag),
        name=attr(tag, "name"),
        required=_required(tag, label),
        options=options,
        max_length=int(max_length) if max_length.isdigit() and int(max_length) > 0 else None,
        value=value,
        checked=tag.has_attr("checked"),
        suggestions=(
            (attr(tag, "aria-owns") or attr(tag, "aria-controls") or TYPEAHEAD) if typeahead else ""
        ),
    )


TYPEAHEAD = "typeahead"
"""``FormField.suggestions`` of a type-ahead whose list is not open yet (seen live on
LinkedIn: ``aria-owns`` appears only once the list opens)."""


def owned_list(soup: BeautifulSoup, selector: str, hint: str) -> Tag | None:
    """The suggestion list of the type-ahead at ``selector`` as the page shows it now:
    by the input's current ``aria-owns``/``aria-controls``, else by ``hint``."""
    css = selector.removeprefix("css=")
    field_tag = soup.select_one(css) if css else None
    owns = ""
    if isinstance(field_tag, Tag):
        owns = attr(field_tag, "aria-owns") or attr(field_tag, "aria-controls")
    target = owns or (hint if hint != TYPEAHEAD else "")
    box = soup.find(id=target) if target else None
    return box if isinstance(box, Tag) else None


def _shared_aria_label(radios: list[Tag]) -> str:
    """The one aria-label every radio of the group carries, or ''."""
    labels = {attr(r, "aria-label").strip() for r in radios}
    return next(iter(labels)) if len(labels) == 1 else ""


def _row_text(radio: Tag, question: str) -> str:
    """The visible text next to one radio (its option), from the smallest container that
    holds this radio and no other; '' when there is none."""
    node = radio.parent
    for _ in range(4):
        if not isinstance(node, Tag) or len(node.select("input[type=radio]")) > 1:
            break
        text = text_of(node).strip()
        if text and text != question:
            return text
        node = node.parent
    return ""


def _option_label(soup: BeautifulSoup, radio: Tag, question: str) -> str:
    """A radio's option text: its own label, else the text in its row when its own label
    is empty or only repeats the question."""
    own = _own_label(soup, radio)
    if own and own != question:
        return own
    return _row_text(radio, question) or attr(radio, "value") or own


def _starred(soup: BeautifulSoup, label: str) -> bool:
    """True when the page shows ``label`` followed by an asterisk (a required question).
    Spacing is compared collapsed: a question written over two lines (an aria-label with
    a line break) still matches the page text."""
    label = _SPACE.sub(" ", label).strip()
    if not label:
        return False
    page = text_of(soup.body) if isinstance(soup.body, Tag) else _SPACE.sub(" ", soup.get_text(" "))
    return re.search(re.escape(label) + r"\s*\*", page) is not None


def _radio_field(soup: BeautifulSoup, radios: list[Tag]) -> FormField:
    first = radios[0]
    label = _group_label(soup, first)
    shared = _shared_aria_label(radios)
    if shared and label == attr(first, "name"):
        # Seen live (LinkedIn, 2026): no group label; every radio's aria-label is the
        # question, its <label> is empty, and "Yes" / "No" sit next to it. The group's
        # name ("radio-group-_r_9u_") was taken as the question and the question as each
        # option, so the question could never be answered.
        label = shared
    choices = tuple(
        Choice(
            label=clean_label(_option_label(soup, r, shared)),
            value=attr(r, "value"),
            selector=css_for(r),
        )
        for r in radios
    )
    required = any(_required(r, label) for r in radios) or (bool(shared) and _starred(soup, label))
    return FormField(
        kind=FieldKind.RADIO,
        label=clean_label(label),
        selector=choices[0].selector,
        name=attr(first, "name"),
        required=required,
        options=choices,
        checked=any(r.has_attr("checked") for r in radios),
    )


def find_button(html: str, pattern: re.Pattern[str], *, scope: str | None = None) -> str | None:
    """A ``css=``/``role=`` selector for the first visible button whose text matches."""
    soup = soup_of(html)
    root: Tag | BeautifulSoup = soup
    if scope:
        found = soup.select_one(scope)
        if found is None:
            return None
        root = found
    for tag in root.select(
        "button, input[type=submit], input[type=button], a[role=button], [role=button]"
    ):
        if is_hidden(tag) or tag.has_attr("disabled"):
            continue
        name = attr(tag, "aria-label") or text_of(tag) or attr(tag, "value")
        if pattern.search(_SPACE.sub(" ", name).strip()):
            selector = css_for(tag)
            if selector:
                return selector
            return f'role=button[name="{name.strip()}"]'
    return None
