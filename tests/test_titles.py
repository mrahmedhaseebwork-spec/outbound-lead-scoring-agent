"""Title matching against the seniority ladder."""

from __future__ import annotations

import pytest

from lead_scoring.config import ScoringConfig
from lead_scoring.models import Contact
from lead_scoring.titles import best_decision_maker, match_title


def level(title: str, cfg: ScoringConfig) -> str | None:
    found = match_title(Contact(name="x", title=title), cfg.seniority)
    return found.level if found else None


@pytest.mark.parametrize(
    "title, expected",
    [
        ("CMO", "c_suite"),
        ("Chief Marketing Officer", "c_suite"),
        ("Chief Growth Officer", "c_suite"),
        ("VP Marketing", "vp"),
        ("VP of Marketing", "vp"),
        ("Vice President, Growth", "vp"),
        ("Vice President of Performance Marketing", "vp"),
        ("SVP Marketing & Communications", "vp"),
        ("Head of Growth", "head"),
        ("Head of Performance", "head"),
        ("Head of Performance Marketing", "head"),
        ("Global Head of Marketing", "head"),
    ],
)
def test_decision_makers_match(cfg: ScoringConfig, title: str, expected: str) -> None:
    assert level(title, cfg) == expected


@pytest.mark.parametrize(
    "title",
    [
        "Assistant to the CMO",
        "Executive Assistant to the VP Marketing",
        "Former CMO, Advisor",
        "ex-VP Marketing",
        "Marketing Coordinator",
        "Marketing Intern",
        "Associate VP Marketing",
        "Director of Marketing",
        "Product Marketing Manager",
        "VP Engineering",
        "Head of People",
        "Marketing Specialist",
    ],
)
def test_non_decision_makers_do_not_match(cfg: ScoringConfig, title: str) -> None:
    assert level(title, cfg) is None


def test_best_decision_maker_prefers_higher_rung(cfg: ScoringConfig) -> None:
    contacts = (
        Contact(name="A", title="Head of Growth"),
        Contact(name="B", title="CMO"),
        Contact(name="C", title="VP Marketing"),
    )
    best = best_decision_maker(contacts, cfg.seniority)
    assert best is not None and best.contact.name == "B" and best.strength == 1.0


def test_no_contacts(cfg: ScoringConfig) -> None:
    assert best_decision_maker((), cfg.seniority) is None
