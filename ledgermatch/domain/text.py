"""Reading invoice numbers and names out of the text a bank gives us."""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum
from functools import lru_cache

_NO_ACCENT_FORM = str.maketrans({"Ø": "O", "Ł": "L", "Đ": "D", "Æ": "AE", "Œ": "OE", "ẞ": "SS"})
_WORD = re.compile(r"[A-Z0-9]+")
_LOOK_ALIKES = (frozenset("0O"), frozenset("1I"), frozenset("1L"), frozenset("5S"), frozenset("8B"))
# Different ways to write one legal form. The form itself is kept: Norvane Ltd is not Norvane GmbH.
_LEGAL_FORMS = {
    "LTD": "LTD", "LIMITED": "LTD", "GMBH": "GMBH", "SRL": "SRL", "SA": "SA", "AG": "AG",
    "LLC": "LLC", "INC": "INC", "INCORPORATED": "INC", "PLC": "PLC", "BV": "BV", "SPA": "SPA",
    "SAS": "SAS", "SARL": "SARL", "LLP": "LLP", "OY": "OY", "AB": "AB", "AS": "AS",
}  # fmt: skip


LONGEST_NAME = 255
LONGEST_TEXT = 1_000
_CUT = " [...]"


def clean_text(text: str, longest: int) -> str:
    """One line of printable text. What is too long is cut, and the end says so.

    Example: "till\\x07 5 Nov" becomes "till 5 Nov". A text without any limit would let one
    bank line slow down every matching run.
    """
    printable = "".join(c if c.isprintable() else " " for c in text[: longest * 4])
    single = " ".join(printable.split())
    is_cut = len(single) > longest or len(text) > longest * 4
    return single[: longest - len(_CUT)] + _CUT if is_cut else single


def plain(text: str) -> str:
    """Upper case without accents. Example: "Café Zürich" becomes "CAFE ZURICH"."""
    upper = text.upper().translate(_NO_ACCENT_FORM)
    decomposed = unicodedata.normalize("NFKD", upper)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def reference_key(number: str) -> str:
    """An invoice number without punctuation. Example: "INV-20 451" becomes "INV20451"."""
    return "".join(_WORD.findall(plain(number)))


def possible_references(text: str) -> list[str]:
    """Everything in a text that could be a number: up to three neighbouring words joined.

    Example: "paid INV 20451" gives "INV20451", "20451", "PAIDINV20451".
    """
    words = _WORD.findall(plain(text))
    found: dict[str, None] = {}  # keeps the order, and looks up fast
    for start in range(len(words)):
        for length in (1, 2, 3):
            joined = "".join(words[start : start + length])
            has_digit = any(c.isdigit() for c in joined)
            if start + length <= len(words) and has_digit:
                found[joined] = None
    return list(found)


class Typo(StrEnum):
    """How a written number differs from the real one."""

    SWAPPED = "two characters are swapped"
    MISSING = "one character is missing"
    EXTRA = "one character is too many"
    LOOK_ALIKE = "a letter was typed for a digit that looks like it"
    WRONG = "one character is different"


def find_typo(written: str, real: str) -> Typo | None:
    """Name the single slip that turns the real number into the written one, or None.

    Example: "INV20591" for "INV20519" is SWAPPED; "INV2519" for "INV20519" is MISSING.
    """
    if len(written) == len(real):
        wrong = [i for i in range(len(real)) if written[i] != real[i]]
        if len(wrong) == 1:
            pair = frozenset((written[wrong[0]], real[wrong[0]]))
            return Typo.LOOK_ALIKE if pair in _LOOK_ALIKES else Typo.WRONG
        if len(wrong) == 2 and wrong[1] == wrong[0] + 1:
            first, second = wrong
            if written[first] == real[second] and written[second] == real[first]:
                return Typo.SWAPPED
        return None
    if len(written) == len(real) - 1 and _is_without_one(written, real):
        return Typo.MISSING
    if len(written) == len(real) + 1 and _is_without_one(real, written):
        return Typo.EXTRA
    return None


def _is_without_one(shorter: str, longer: str) -> bool:
    """True if removing one character from the longer text gives the shorter one."""
    return any(longer[:i] + longer[i + 1 :] == shorter for i in range(len(longer)))


class NameMatch(StrEnum):
    SAME = "same"
    SIMILAR = "similar"
    DIFFERENT = "different"


@lru_cache(maxsize=100_000)
def name_words(name: str) -> frozenset[str]:
    """The words of a name in no particular order. Example: "Varga, Tomas" is {TOMAS, VARGA}."""
    words = _WORD.findall(plain(name).replace(".", "").replace("&", " AND "))
    return frozenset(_LEGAL_FORMS.get(word, word) for word in words)


def compare_names(one: str, other: str) -> NameMatch:
    """Compare two names the way a careful person would.

    SAME: the same words in any order, legal form included ("VARGA TOMAS", "Tomas Varga").
    SIMILAR: only the legal form differs, or one name is a shortened form of the other
    ("SAINT ALDHELM ORCH", "Saint Aldhelm Community Orchestra").
    """
    first, second = name_words(one), name_words(other)
    if not first or not second:
        return NameMatch.DIFFERENT
    if first == second:
        return NameMatch.SAME
    forms = frozenset(_LEGAL_FORMS.values())
    shorter, longer = sorted((first - forms, second - forms), key=len)
    if shorter and shorter == longer:
        return NameMatch.SIMILAR
    is_shortened = all(any(word.startswith(w) for word in longer) for w in shorter)
    return NameMatch.SIMILAR if len(shorter) >= 2 and is_shortened else NameMatch.DIFFERENT
