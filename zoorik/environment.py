"""What says whether a thing is production: the words of its tags and names, the nearest first.

What isn't production may be off at nights and weekends, wherever it runs: that is one row.
"""

import re
from dataclasses import dataclass, replace
from typing import Mapping, Set, Tuple

NON_PRODUCTION = frozenset({"dev", "test", "qa", "uat", "stage", "staging", "sandbox", "demo", "nonprod", "preprod"})
PRODUCTION = frozenset({"prod", "production", "prd", "live"})
ENVIRONMENT_KEYS = frozenset({"env", "environment", "stage", "lifecycle", "landscape", "sdlc"})
# What a tag that only marks a thing is set to, such as production: yes.
YES = ("true", "yes", "1")
# Where a capital starts a word, such as apiDev.
CAPITAL = re.compile(r"(?<=[a-z])(?=[A-Z])")
NOT_A_LETTER = re.compile(r"[^a-z]+")
# Two words that say one thing, such as non-prod and pre production.
JOINED = re.compile(r"\b(non|pre) ?(?:prod|production|prd)\b")
# The domain that a Kubernetes label's key may start with says whose it is, such as policy.example.dev/include.
DOMAIN = re.compile(r"^[^/]*\.[^/]*/")
# The row of what isn't production and is turned off, what it rests on, and what the customer does for it.
OFF_ROW = "Non-production off at nights and weekends"
OFF_ASSUMPTION = "nobody uses them outside 12 hours on weekdays"
OFF_TODO = "Set a start and stop schedule: 12 hours, Monday to Friday."
# The hours of the week that the schedule leaves a thing on.
ON_HOURS = 12 * 5


@dataclass(frozen=True)
class Labels:
    """What says whether a thing is production: its texts level by level, the nearest first, and its Dev/Test offer."""

    levels: Tuple[Tuple[str, ...], ...]
    test_offer: bool


def words(text: str) -> Set[str]:
    """Give a text's words: runs of letters, which a capital or anything else ends."""
    spaced = NOT_A_LETTER.sub(" ", CAPITAL.sub(" ", text).lower())
    return set(JOINED.sub(r"\1prod", spaced).split())


def tag_texts(tags: Mapping[str, str]) -> Tuple[str, ...]:
    """Give what tags or labels say about the environment: an environment key's value, and a key that is set to yes."""
    named = [(DOMAIN.sub("", key), value) for key, value in tags.items()]
    values = [value for key, value in named if words(key) & ENVIRONMENT_KEYS]
    marks = [key for key, value in named if value.strip().lower() in YES]
    return (*values, *marks)


def non_production(labels: Labels) -> bool:
    """Tell whether a thing isn't production: the first level that says something decides, and production wins in it."""
    for texts in labels.levels:
        said = {word for text in texts for word in words(text)}
        if said & PRODUCTION:
            return False
        if said & NON_PRODUCTION:
            return True
    return labels.test_offer


def may_not_be_production(labels: Labels) -> bool:
    """Tell whether a thing isn't production or nothing says whether it is."""
    return non_production(replace(labels, test_offer=True))
