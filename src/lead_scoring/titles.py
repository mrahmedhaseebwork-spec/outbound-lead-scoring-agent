"""Job-title matching against the seniority ladder in ``scoring.yaml``.

Matching order:
1. Normalise the title (lower-case, rewrite synonyms such as "vice president" -> "vp").
2. If any exclusion pattern matches, the contact is not a decision maker.
3. Otherwise the first ladder rung whose pattern matches wins.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from lead_scoring.config import SeniorityConfig
from lead_scoring.models import Contact


@dataclass(frozen=True)
class TitleMatch:
    """A contact recognised as a decision maker."""

    contact: Contact
    level: str
    strength: float
    pattern: str


def normalise_title(title: str, replacements: dict[str, str]) -> str:
    text = title.lower()
    for source, target in replacements.items():
        text = text.replace(source.lower(), f" {target.lower()} ")
    text = re.sub(r"[,/|()\-–]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


@lru_cache(maxsize=256)
def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def match_title(contact: Contact, cfg: SeniorityConfig) -> TitleMatch | None:
    """Return the ladder match for one contact, or ``None`` if not a decision maker."""
    raw = contact.title.lower()
    normalised = normalise_title(contact.title, cfg.normalise)

    for pattern in cfg.exclude_patterns:
        if _compile(pattern).search(raw) or _compile(pattern).search(normalised):
            return None

    for rung in cfg.ladder:
        for pattern in rung.patterns:
            if _compile(pattern).search(normalised):
                return TitleMatch(contact, rung.level, rung.strength, pattern)
    return None


def best_decision_maker(contacts: tuple[Contact, ...], cfg: SeniorityConfig) -> TitleMatch | None:
    """Highest-ranked decision maker among ``contacts``. Ties keep input order."""
    best: TitleMatch | None = None
    for contact in contacts:
        found = match_title(contact, cfg)
        if found and (best is None or found.strength > best.strength):
            best = found
    return best
