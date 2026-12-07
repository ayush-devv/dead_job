"""Form parsing seen live to park jobs on the wrong question: a Greenhouse checkbox group
asked one box at a time ("0-4 years"), a Lever custom question asked by its field name
or placeholder, and a park that said "no saved answer" when the saved answer fit no
option. Made-up pages."""

from __future__ import annotations

from snoozehire.adapters.base import (
    QUESTION_SEPARATOR,
    ExplainsMisses,
    FillProgress,
    needs_answer_question,
    report_from,
)
from snoozehire.adapters.forms import FieldKind, parse_fields
from snoozehire.app.answers import StoredAnswerProvider
from snoozehire.contracts.jobs import ParkReason
from snoozehire.contracts.resume import FieldType, ScreeningQuestion

_GREENHOUSE = """
<form id="application-form"><div class="field">
 <label>How many years of experience you have in total?*</label>
 <div class="checkbox__wrapper"><input type="checkbox" id="q_1_a" name="question_1[]"
   value="a" required description="How many years of experience you have in total?">
   <label for="q_1_a">0-4 years</label></div>
 <div class="checkbox__wrapper"><input type="checkbox" id="q_1_b" name="question_1[]"
   value="b" required description="How many years of experience you have in total?">
   <label for="q_1_b">5-8 years</label></div>
 <div><input type="checkbox" id="consent" name="consent"><label for="consent">I agree</label></div>
</div></form>
"""

_LEVER = """
<form id="application-form"><ul>
 <li class="application-question custom-question"><div>
  <div class="application-label full-width text"><div class="text">What are your total
   compensation expectations?<span class="required">*</span></div></div>
  <div class="application-field full-width required-field">
   <input required class="card-field-input" type="text" placeholder="Type your response"
     name="cards[0000-aaaa][field0]"></div></div></li>
 <li class="application-question"><div class="application-label full-width multiple-choice">
  <div class="text">Which shift do you prefer?</div></div>
  <div class="application-field full-width"><ul data-qa="multiple-choice">
   <li><label><input type="radio" name="surveys[1][field0]" value="Day">Day</label></li>
   <li><label><input type="radio" name="surveys[1][field0]" value="Night">Night</label></li>
  </ul></div></li>
 <li class="application-question custom-question"><div>
  <div class="application-label full-width textarea"><div class="text">Why do you want this
   role?✱</div></div>
  <div class="application-field full-width"><textarea class="card-field-input"
   name="cards[0000-bbbb][field0]"></textarea></div></div></li>
</ul></form>
"""


def test_a_checkbox_group_is_one_select_all_question() -> None:
    fields = parse_fields(_GREENHOUSE, scope="#application-form")
    group = next(f for f in fields if f.kind is FieldKind.CHECKBOXES)
    assert group.label == "How many years of experience you have in total?"
    assert [c.label for c in group.options] == ["0-4 years", "5-8 years"]
    assert group.required
    question = group.question()
    assert question.field_type is FieldType.MULTISELECT
    # A lone checkbox stays a checkbox.
    single = next(f for f in fields if f.name == "consent")
    assert single.kind is FieldKind.CHECKBOX
    assert single.label == "I agree"


def test_a_lever_custom_question_is_asked_by_its_own_text() -> None:
    fields = parse_fields(_LEVER, scope="#application-form")
    labels = [f.label for f in fields]
    assert labels[0].startswith("What are your total compensation expectations?")
    assert labels[1] == "Which shift do you prefer?"
    assert [c.label for c in fields[1].options] == ["Day", "Night"]
    assert labels[2] == "Why do you want this role?"  # Lever's heavy asterisk dropped
    assert fields[0].required
    assert not any("cards[" in label or label == "Type your response" for label in labels)


_EMPTY_LABELS = """
<form id="f">
 <label>Preferred name <input type="text" id="pref" name="pref"></label>
 <label for="pref"></label>
 <input type="text" id="city" name="city" placeholder="Current city">
 <label for="city">  </label>
 <p><span>Are you willing to relocate to the office's city?</span><span>*</span></p>
 <input type="radio" name="rg-1" id="r1" value="1" aria-label="Are you willing to relocate
   to the office's city?"><label for="r1"></label>
 <input type="radio" name="rg-1" id="r2" value="2" aria-label="Are you willing to relocate
   to the office's city?"><label for="r2"></label>
</form>
"""


def test_an_empty_label_for_is_no_label_and_a_two_line_starred_question_is_required() -> None:
    """An empty ``<label for>`` hid the field's wrapping label and placeholder, and a
    question written over two lines never matched its starred text on the page, so a
    required question read as optional (seen live on LinkedIn; worked around there)."""
    fields = {f.name: f for f in parse_fields(_EMPTY_LABELS, scope="#f")}
    assert fields["pref"].label == "Preferred name"
    assert fields["city"].label == "Current city"
    relocate = fields["rg-1"]
    assert relocate.label == "Are you willing to relocate to the office's city?"
    assert relocate.required


def test_a_park_says_when_the_saved_answer_fits_no_option() -> None:
    question = ScreeningQuestion(
        text="What other areas have you previous employment experience in?",
        field_type=FieldType.RADIO,
        options=["AI/ML Architect", "Database"],
    )
    progress = FillProgress(unanswered=[question], unfit={question.text: "Telecom, Fintech"})
    park = report_from(progress, ready=False).park
    assert park is not None
    assert park.reason is ParkReason.NEEDS_ANSWER
    assert "saved answer 'Telecom, Fintech' matches none of the options" in park.detail
    assert "AI/ML Architect, Database" in park.detail
    assert QUESTION_SEPARATOR in park.detail
    # The console and revive still read the question itself back.
    assert needs_answer_question(park.detail) == question.text
    # Without a saved answer: as before.
    plain = report_from(FillProgress(unanswered=[question]), ready=False).park
    assert plain is not None
    assert plain.detail == f"no saved answer for: {question.text}"


def test_the_apply_provider_explains_its_misses() -> None:
    assert issubclass(StoredAnswerProvider, ExplainsMisses)
