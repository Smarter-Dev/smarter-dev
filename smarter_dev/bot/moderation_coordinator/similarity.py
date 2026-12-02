"""Whether two posts by one author are the same post (#561).

Copy matching used to be exact: the spam engine's digest is the text with its
ends trimmed and its case folded, so ``you!`` and ``you!+`` were two posts and
a pitch cross-posted with one stray character was never seen as a cross-post.

One test, used by the coordinator where it looks for copies (the promotional
gate) and where it groups a rule's copies into one incident (the DM-request
and ``@everyone`` rules): both texts are reduced to :func:`comparable` form
and then compared by :func:`similar`.

The measure is the Sørensen-Dice coefficient over each text's set of
character trigrams. It is linear in the text, deterministic, needs nothing
beyond the standard library, and a changed name, an emoji, a swapped word or a
trailing symbol moves it by a few hundredths. It is not asked to catch a
rewrite: a post reworded to say the same thing differently is another post
(and is judged as one).
"""

from __future__ import annotations

import re
import unicodedata

#: Two texts at or above this Dice score are the same post. 0.8 keeps a pitch
#: with its name, greeting, emoji, link or a short sentence changed (0.82 to
#: 1.0), and leaves two different posts that merely share a template (about
#: 0.7) and a reworded repost (about 0.3).
SIMILARITY_THRESHOLD = 0.8
#: A text shorter than this (after reduction) is never matched here at all,
#: not even to an identical one: a handful of trigrams swings the score by
#: tens of points, and "yes" in two channels is two answers. Short texts keep
#: whatever exact matching each caller already had.
SIMILAR_MIN_CHARS = 20
#: How much of a text is compared. A post is a copy by how it opens; the cap
#: also bounds what the tracker holds per post and what a comparison costs.
COMPARED_CHARS = 400

#: Fenced and inline code. A help answer is mostly code, and the same snippet
#: given to two people is not a cross-post: only the prose around it counts.
_CODE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
_SPACES = re.compile(r"\s+")


def comparable(content: str) -> str:
    """The text a comparison sees: code removed, case folded, and nothing but
    letters and digits (punctuation, symbols and emoji dropped), single
    spaced, cut at :data:`COMPARED_CHARS`."""
    text = unicodedata.normalize("NFKC", _CODE.sub(" ", content)).casefold()
    text = "".join(char if char.isalnum() else " " for char in text)
    return _SPACES.sub(" ", text).strip()[:COMPARED_CHARS]


def _trigrams(text: str) -> set[str]:
    return {text[i : i + 3] for i in range(len(text) - 2)}


def dice(a: str, b: str) -> float:
    """The trigram Dice score of two :func:`comparable` texts, 0 to 1."""
    first, second = _trigrams(a), _trigrams(b)
    if not first or not second:
        return 0.0
    return 2 * len(first & second) / (len(first) + len(second))


def similar(a: str, b: str, *, threshold: float = SIMILARITY_THRESHOLD) -> bool:
    """Whether two :func:`comparable` texts are the same post: both at least
    :data:`SIMILAR_MIN_CHARS` long and scoring at least ``threshold``. A text
    with little left in it (only code, emoji or symbols) matches nothing."""
    if min(len(a), len(b)) < SIMILAR_MIN_CHARS:
        return False
    return dice(a, b) >= threshold
