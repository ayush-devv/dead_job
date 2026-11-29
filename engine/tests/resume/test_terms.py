"""Term folding and skill matching (C1, C3, C4)."""

from __future__ import annotations

import pytest

from snoozehire.scoring.terms import (
    Vocabulary,
    canonical_skill,
    contains_term,
    content_tokens,
    find_terms,
    fold,
    is_ambiguous,
    skill_alternatives,
    stem,
)


def test_fold_normalises_case_accents_and_dashes() -> None:
    assert fold("  R\u00e9sum\u00e9 \u2014 Node.js_Dev  ") == "resume node.js dev"
    assert fold("C++ / C#") == "c++ / c#"


@pytest.mark.parametrize(
    ("text", "term", "expected"),
    [
        ("we use c++ daily", "C", False),
        ("we use c++ daily", "C++", True),
        ("javascript and typescript", "Java", False),
        ("rest apis", "API", True),
        ("built ci/cd pipelines", "CI/CD", True),
        ("node.js services", "Node.js", True),
        ("", "Python", False),
        ("python", "", False),
    ],
)
def test_contains_term_respects_token_boundaries(text: str, term: str, expected: bool) -> None:
    assert contains_term(fold(text), term) is expected


def test_canonical_skill_maps_synonyms() -> None:
    assert canonical_skill("K8s") == "kubernetes"
    assert canonical_skill("Postgres") == "postgresql"
    assert canonical_skill("Golang") == "go"
    assert canonical_skill("Some New Tool") == "some new tool"


def test_skill_alternatives_include_jd_synonyms() -> None:
    alts = skill_alternatives("Kubernetes", {"kubernetes": ["EKS"]})
    assert "k8s" in alts
    assert "EKS" in alts


def test_find_terms_ignores_ambiguous_lowercase_words() -> None:
    vocab = Vocabulary.from_names(["Go", "REST", "Python"])
    assert find_terms("Wrote a go to market plan in Python", vocab) == {"python"}
    assert find_terms("Built Go services behind REST endpoints", vocab) == {"go", "rest"}
    assert find_terms("Built services in golang", vocab) == {"go"}
    assert find_terms("Led R&D for the team", Vocabulary.from_names(["R"])) == set()


def test_builtin_vocabulary_leaves_out_ambiguous_words() -> None:
    vocab = Vocabulary.builtin()
    assert "go" not in vocab
    assert "kubernetes" in vocab
    assert is_ambiguous("Golang")
    assert not is_ambiguous("Kubernetes")


def test_vocabulary_merge_and_len() -> None:
    merged = Vocabulary.from_names(["Python"]).merged(Vocabulary.from_names(["Rust"]))
    assert len(merged) == 2
    assert {c for c, _ in merged.items()} == {"python", "rust"}


def test_stem_and_content_tokens() -> None:
    assert stem("indexes") == "index"
    assert stem("libraries") == "library"
    assert "the" not in content_tokens("The service and the indexes")
    assert "index" in content_tokens("The service and the indexes")
