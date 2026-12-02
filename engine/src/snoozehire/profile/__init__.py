"""Resume import, fact bank, versioned profile, standing answers, Q&A bank and country
packs (ON1-ON5, ON8, ON9, ON11, BF10, BF12, BF13).

Owned by the resume module (docs/build/BUILD_BRIEF.md section 4).

* :func:`import_resume` / :class:`ResumeImporter`: PDF, DOCX, LaTeX, Markdown or text
  -> fact bank with source references (ON2, ON9), for the member to confirm (ON1).
* :class:`FileFactBankProvider` / :class:`FileProfileStore`: versioned, member-scoped
  storage (ON11, C10); in-memory variants for tests.
* :class:`QaBank` / :class:`FileQaBankStore`: the Q&A bank with list, stats, export and
  import; overwriting needs a flag (BF10).
* :class:`ProfileAnswerProvider`: ``AnswerProvider`` from standing answers, work
  authorisation (BF13), country packs (ON4) with unit converters (BF12) and the Q&A
  bank; None means park, never guess (BF11).
* :func:`register_tools`: the ``lookup_answer`` tool handler for the spine's registry.
"""

from .ai_import import AiImportResult, LlmResumeExtractor, verify_fact
from .answers import ProfileAnswerProvider, fit_answer
from .converters import CurrencyConverter, Money, parse_money
from .country_packs import EEO_DEFAULT, PACKS, CountryPack, pack_for
from .importer import ImportResult, ResumeImporter, import_resume
from .qa_bank import FileQaBankStore, QaBank, QaConflict, question_key
from .store import (
    FileFactBankProvider,
    FileProfileStore,
    InMemoryFactBankProvider,
    InMemoryProfileStore,
    updated_fact,
    with_fact,
    without_fact,
)
from .tools import LookupAnswerHandler, register_tools
from .waiting import NotesWaiting, WaitingQuestion, WaitingQuestions
from .work_auth import AuthQuestion, answer_authorization, eligible

__all__ = [
    "EEO_DEFAULT",
    "PACKS",
    "AiImportResult",
    "AuthQuestion",
    "CountryPack",
    "CurrencyConverter",
    "FileFactBankProvider",
    "FileProfileStore",
    "FileQaBankStore",
    "ImportResult",
    "InMemoryFactBankProvider",
    "InMemoryProfileStore",
    "LlmResumeExtractor",
    "LookupAnswerHandler",
    "Money",
    "NotesWaiting",
    "ProfileAnswerProvider",
    "QaBank",
    "QaConflict",
    "ResumeImporter",
    "WaitingQuestion",
    "WaitingQuestions",
    "answer_authorization",
    "eligible",
    "fit_answer",
    "import_resume",
    "pack_for",
    "parse_money",
    "question_key",
    "register_tools",
    "updated_fact",
    "verify_fact",
    "with_fact",
    "without_fact",
]
