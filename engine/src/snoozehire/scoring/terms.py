"""Text normalisation and skill-term matching shared by the scorer, the fabrication check,
the JD heuristics and the resume importer (C1, C3, C4, BF8, BF18).

Everything here is pure code: no model and no network, so the same input always gives
the same output (C4: the deterministic part of the "AI scan").

Matching rules:

* Text and terms are folded the same way (Unicode NFKC, accents stripped, case folded,
  dashes and underscores turned into spaces, whitespace collapsed). The symbols ``+ # .
  /`` are kept so ``C++``, ``C#``, ``Node.js`` and ``CI/CD`` stay distinct terms.
* A term matches only on token boundaries, so ``C`` never matches inside ``C++`` and
  ``Java`` never matches inside ``JavaScript``. Alphabetic terms of three or more
  letters also match a plural ``s`` (``API`` matches ``APIs``).
* Synonyms come from :data:`SKILL_SYNONYMS` plus any the JD declares, and are grouped
  under one canonical name.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from functools import lru_cache

__all__ = [
    "AMBIGUOUS_TERMS",
    "SKILL_SYNONYMS",
    "STOPWORDS",
    "Vocabulary",
    "canonical_skill",
    "contains_any",
    "contains_term",
    "content_tokens",
    "display_name",
    "find_terms",
    "fold",
    "is_ambiguous",
    "skill_alternatives",
    "stem",
]

_DASHES = re.compile(r"[\u2010-\u2015\u2212_-]+")
_SPACES = re.compile(r"\s+")
_KEEP = re.compile(r"[^0-9a-z+#./%$&@\s]")

SKILL_SYNONYMS: dict[str, tuple[str, ...]] = {
    # languages
    "python": ("python3", "py"),
    "java": (),
    "javascript": ("js", "ecmascript", "es6"),
    "typescript": ("ts",),
    "go": ("golang",),
    "rust": (),
    "c++": ("cpp",),
    "c#": ("csharp", "c sharp"),
    "c": (),
    "kotlin": (),
    "swift": (),
    "objective-c": ("objective c", "objc"),
    "scala": (),
    "ruby": (),
    "php": (),
    "r": (),
    "perl": (),
    "bash": ("shell scripting", "shell script"),
    "sql": (),
    "html": ("html5",),
    "css": ("css3",),
    # frameworks and libraries
    "node.js": ("nodejs", "node"),
    "react": ("react.js", "reactjs"),
    "react native": (),
    "angular": ("angularjs",),
    "vue": ("vue.js", "vuejs"),
    "next.js": ("nextjs",),
    "express": ("express.js", "expressjs"),
    "django": (),
    "flask": (),
    "fastapi": ("fast api",),
    "spring boot": ("springboot",),
    "spring": (),
    "ruby on rails": ("rails",),
    ".net": ("dotnet", "asp.net"),
    "flutter": (),
    "sqlalchemy": (),
    "celery": (),
    "pandas": (),
    "numpy": (),
    "scikit-learn": ("sklearn", "scikit learn"),
    "tensorflow": (),
    "pytorch": ("torch",),
    "langchain": (),
    "llamaindex": ("llama index",),
    "pytest": (),
    "junit": (),
    "selenium": (),
    "playwright": (),
    "cypress": (),
    # data stores and messaging
    "postgresql": ("postgres", "psql"),
    "mysql": (),
    "sqlite": (),
    "mongodb": ("mongo",),
    "redis": (),
    "cassandra": ("apache cassandra",),
    "dynamodb": ("dynamo db",),
    "elasticsearch": ("elastic search",),
    "snowflake": (),
    "bigquery": ("big query",),
    "kafka": ("apache kafka",),
    "rabbitmq": ("rabbit mq",),
    "spark": ("apache spark", "pyspark"),
    "hadoop": (),
    "hive": (),
    "airflow": ("apache airflow",),
    "nosql": ("no sql",),
    # cloud and infra
    "aws": ("amazon web services",),
    "gcp": ("google cloud", "google cloud platform"),
    "azure": ("microsoft azure",),
    "docker": (),
    "kubernetes": ("k8s",),
    "helm": (),
    "terraform": (),
    "ansible": (),
    "linux": (),
    "nginx": (),
    "jenkins": (),
    "github actions": (),
    "gitlab ci": (),
    "ci/cd": ("cicd", "ci cd", "continuous integration", "continuous delivery"),
    "git": (),
    "prometheus": (),
    "grafana": (),
    "datadog": (),
    "opentelemetry": ("open telemetry",),
    "lambda": ("aws lambda",),
    "s3": ("amazon s3",),
    "ec2": ("amazon ec2",),
    # concepts
    "rest": ("restful", "rest api", "rest apis"),
    "graphql": ("graph ql",),
    "grpc": (),
    "protobuf": ("protocol buffers",),
    "websockets": ("websocket", "web sockets"),
    "microservices": ("microservice", "micro services"),
    "distributed systems": ("distributed system",),
    "system design": (),
    "data structures": (),
    "algorithms": (),
    "machine learning": ("ml",),
    "deep learning": (),
    "artificial intelligence": ("ai",),
    "natural language processing": ("nlp",),
    "computer vision": (),
    "large language models": ("llm", "llms", "large language model"),
    "oauth": ("oauth2", "oauth 2.0"),
    "jwt": ("json web tokens", "json web token"),
    "unit testing": ("unit tests",),
    "agile": (),
    "scrum": (),
    "jira": (),
    "android": (),
    "ios": (),
    "tableau": (),
    "power bi": ("powerbi",),
    "figma": (),
}
"""Built-in skill vocabulary: canonical name -> synonyms (C1). Extend through PRs."""

AMBIGUOUS_TERMS: frozenset[str] = frozenset(
    {"go", "r", "c", "rest", "spring", "node.js", "react", "swift", "hive", "spark", "lambda"}
)
"""Canonical skills that are also common English words; free-text detection only counts
them when the member's fact bank or the JD names them explicitly."""

STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "about",
        "across",
        "after",
        "also",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "before",
        "both",
        "by",
        "down",
        "each",
        "for",
        "from",
        "has",
        "have",
        "he",
        "her",
        "his",
        "i",
        "in",
        "into",
        "is",
        "it",
        "its",
        "me",
        "more",
        "most",
        "my",
        "of",
        "on",
        "or",
        "our",
        "out",
        "over",
        "per",
        "she",
        "so",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "they",
        "this",
        "to",
        "up",
        "us",
        "using",
        "very",
        "via",
        "was",
        "we",
        "were",
        "while",
        "with",
        "within",
        "without",
        "you",
    }
)
"""Words ignored when comparing a tailored line with its facts (C3)."""


def fold(text: str) -> str:
    """Normalise ``text`` for matching: NFKC, no accents, case folded, dashes to spaces."""
    value = unicodedata.normalize("NFKD", text)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = unicodedata.normalize("NFKC", value).casefold()
    value = _DASHES.sub(" ", value)
    value = _KEEP.sub(" ", value)
    return _SPACES.sub(" ", value).strip()


@lru_cache(maxsize=4096)
def _term_pattern(folded_term: str) -> re.Pattern[str]:
    plural = "s?" if len(folded_term) >= 3 and folded_term[-1].isalpha() else ""
    body = re.escape(folded_term).replace(r"\ ", r"\s+")
    return re.compile(rf"(?<![a-z0-9+#.]){body}{plural}(?![a-z0-9+#])")


def contains_term(folded_text: str, term: str) -> bool:
    """True when ``term`` occurs in ``folded_text`` (already passed through :func:`fold`)."""
    folded = fold(term)
    if not folded:
        return False
    return _term_pattern(folded).search(folded_text) is not None


def contains_any(folded_text: str, terms: Iterable[str]) -> str | None:
    """Return the first of ``terms`` found in ``folded_text``, or None."""
    return next((t for t in terms if contains_term(folded_text, t)), None)


@lru_cache(maxsize=1)
def _synonym_index() -> dict[str, str]:
    index: dict[str, str] = {}
    for canonical, alternatives in SKILL_SYNONYMS.items():
        index[fold(canonical)] = canonical
        for alt in alternatives:
            index.setdefault(fold(alt), canonical)
    return index


def canonical_skill(term: str) -> str:
    """Return the canonical name of ``term`` (``"K8s"`` -> ``"kubernetes"``), else its fold."""
    folded = fold(term)
    return _synonym_index().get(folded, folded)


def skill_alternatives(
    term: str, extra: Mapping[str, Iterable[str]] | None = None
) -> tuple[str, ...]:
    """Every spelling that counts as ``term``: itself, built-in and JD-declared synonyms."""
    canonical = canonical_skill(term)
    names: list[str] = [term, canonical, *SKILL_SYNONYMS.get(canonical, ())]
    if extra:
        for key, values in extra.items():
            if canonical_skill(key) == canonical:
                names.extend(values)
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        folded = fold(name)
        if folded and folded not in seen:
            seen.add(folded)
            out.append(name)
    return tuple(out)


class Vocabulary:
    """A set of skills to look for in text, each with its alternative spellings."""

    def __init__(self, terms: Mapping[str, Iterable[str]]) -> None:
        self._terms: dict[str, tuple[str, ...]] = {
            canonical: tuple(alts) for canonical, alts in terms.items()
        }

    @classmethod
    def builtin(cls, *, include_ambiguous: bool = False) -> Vocabulary:
        """The shipped vocabulary; ambiguous English words are left out by default."""
        return cls(
            {
                c: (c, *alts)
                for c, alts in SKILL_SYNONYMS.items()
                if include_ambiguous or c not in AMBIGUOUS_TERMS
            }
        )

    @classmethod
    def from_names(
        cls, names: Iterable[str], extra: Mapping[str, Iterable[str]] | None = None
    ) -> Vocabulary:
        """A vocabulary of explicitly named skills (fact bank, JD keywords)."""
        return cls({canonical_skill(n): skill_alternatives(n, extra) for n in names if fold(n)})

    def merged(self, other: Vocabulary) -> Vocabulary:
        """Union of both vocabularies (alternatives are merged per canonical name)."""
        terms: dict[str, list[str]] = {c: list(a) for c, a in self._terms.items()}
        for canonical, alts in other.items():
            terms.setdefault(canonical, []).extend(alts)
        return Vocabulary(terms)

    def items(self) -> Iterable[tuple[str, tuple[str, ...]]]:
        """``(canonical, alternatives)`` pairs."""
        return self._terms.items()

    def __len__(self) -> int:
        return len(self._terms)

    def __contains__(self, canonical: object) -> bool:
        return canonical in self._terms


def is_ambiguous(term: str) -> bool:
    """True when ``term`` is a skill that is also a common English word (``Go``, ``R``)."""
    return canonical_skill(term) in AMBIGUOUS_TERMS


_PLAIN_WORDS: frozenset[str] = frozenset({t for t in AMBIGUOUS_TERMS if t.isalpha()} | {"node"})


@lru_cache(maxsize=1024)
def _cased_pattern(word: str) -> re.Pattern[str]:
    """``Go`` or ``GO`` as a whole word (not ``go``, not inside ``R&D``)."""
    title = re.escape(word[:1].upper() + word[1:])
    upper = re.escape(word.upper())
    return re.compile(rf"(?<![A-Za-z0-9+#&])(?:{title}|{upper})(?![A-Za-z0-9+#&])")


def _ambiguous_hit(text: str, alternatives: Iterable[str]) -> bool:
    """An ambiguous skill counts only when written as a name: a spelling that is not a
    plain English word (``golang``, ``Node.js``), or the word capitalised (``Go``, ``REST``)."""
    folded = fold(text)
    for alt in alternatives:
        word = fold(alt)
        if word in _PLAIN_WORDS:
            if _cased_pattern(word).search(text):
                return True
        elif contains_term(folded, alt):
            return True
    return False


def find_terms(text: str, vocabulary: Vocabulary) -> set[str]:
    """Canonical names of every vocabulary term that occurs in ``text``.

    Ambiguous skills (see :data:`AMBIGUOUS_TERMS`) need a capitalised or unambiguous
    spelling, so "go to market" does not count as the Go language.
    """
    folded = fold(text)
    found: set[str] = set()
    for canonical, alts in vocabulary.items():
        if canonical in AMBIGUOUS_TERMS:
            if _ambiguous_hit(text, alts):
                found.add(canonical)
        elif contains_any(folded, alts) is not None:
            found.add(canonical)
    return found


_SUFFIXES = ("ations", "ation", "ingly", "ings", "ing", "edly", "ed", "ies", "es", "s", "ly")


def stem(word: str) -> str:
    """A tiny suffix stripper, good enough to match "indexes" with "index" (C3)."""
    for suffix in _SUFFIXES:
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            base = word[: -len(suffix)]
            return base + "y" if suffix == "ies" else base
    return word


_TOKEN = re.compile(r"[a-z0-9+#.%$]+")


def content_tokens(text: str) -> list[str]:
    """Folded, stemmed tokens of ``text`` without stopwords or bare punctuation."""
    out: list[str] = []
    for raw in _TOKEN.findall(fold(text)):
        token = raw.strip(".")
        if not token or token in STOPWORDS:
            continue
        out.append(stem(token.replace(",", "")))
    return out


def display_name(term: str) -> str:
    """How to print a canonical skill name (``"postgresql"`` -> ``"PostgreSQL"``)."""
    special: dict[str, str] = {
        "pytest": "pytest",
        "numpy": "NumPy",
        "pandas": "pandas",
        "scikit-learn": "scikit-learn",
        "kubernetes": "Kubernetes",
        "llamaindex": "LlamaIndex",
        "langchain": "LangChain",
        "aws": "AWS",
        "gcp": "GCP",
        "sql": "SQL",
        "nosql": "NoSQL",
        "ci/cd": "CI/CD",
        "rest": "REST",
        "grpc": "gRPC",
        "graphql": "GraphQL",
        "html": "HTML",
        "css": "CSS",
        "php": "PHP",
        "ios": "iOS",
        "jwt": "JWT",
        "oauth": "OAuth",
        "c++": "C++",
        "c#": "C#",
        ".net": ".NET",
        "s3": "S3",
        "ec2": "EC2",
        "postgresql": "PostgreSQL",
        "mysql": "MySQL",
        "mongodb": "MongoDB",
        "dynamodb": "DynamoDB",
        "fastapi": "FastAPI",
        "javascript": "JavaScript",
        "typescript": "TypeScript",
        "node.js": "Node.js",
        "next.js": "Next.js",
        "rabbitmq": "RabbitMQ",
        "bigquery": "BigQuery",
        "pytorch": "PyTorch",
        "tensorflow": "TensorFlow",
        "github actions": "GitHub Actions",
        "gitlab ci": "GitLab CI",
        "opentelemetry": "OpenTelemetry",
        "sqlalchemy": "SQLAlchemy",
        "large language models": "LLMs",
    }
    if term in special:
        return special[term]
    return " ".join(w[:1].upper() + w[1:] for w in term.split())
