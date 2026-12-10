"""A category's two spellings: the name people type and see, and its id.

The **label** is what a person types and reads: one or more words, such as
``Business Administration``, shown in upper case (``BUSINESS ADMINISTRATION``).
The **id** is the same words in upper case joined by ``_``
(``BUSINESS_ADMINISTRATION``). Everything stored or sent uses the id: file
names (``business_administration_gpa.csv``), CSV columns
(``BUSINESS_ADMINISTRATION_GPA``), the definitions folder, the score cache,
URLs and the cloud server's keys. Single-word names (STEM, MEDICAL) are the
same in both spellings, so nothing older changes.

The two convert into each other with no stored mapping: a typed ``_`` counts as
a space, so a label never holds one, and ``category_label(category_id(x))`` is
``x`` upper-cased with its spacing tidied.
"""

from __future__ import annotations

import re

MAX_ID = 40
ID = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*$")
RULE = (f"use letters, digits and spaces, starting with a letter "
        f"(at most {MAX_ID} characters)")


def category_id(text: str | None) -> str:
    """The id of a typed name: upper case, words joined by ``_``.

    ``" business  administration "`` and ``"Business_Administration"`` both give
    ``BUSINESS_ADMINISTRATION``. Raises ValueError (with ``RULE``) for anything
    else, e.g. an empty name, a symbol, or more than MAX_ID characters.
    """
    words = (text or "").replace("_", " ").upper().split()
    cat = "_".join(words)
    if not cat or len(cat) > MAX_ID or not ID.match(cat):
        raise ValueError(RULE)
    return cat


def category_arg(text: str) -> str:
    """argparse ``type=`` for a category: its id, or a usage error with the rule.
    ``--category "Business Administration"`` gives BUSINESS_ADMINISTRATION."""
    import argparse
    try:
        return category_id(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r}: {RULE}") from None


def category_label(cat: str | None) -> str:
    """What a page shows for a category id: its words, separated by spaces."""
    return (cat or "").replace("_", " ")
