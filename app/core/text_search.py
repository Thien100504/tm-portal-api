"""Matching what a user types in a search box against names and titles."""

import unicodedata

from sqlalchemy import String, and_, func
from sqlalchemy.sql.elements import ColumnElement


def escape_like(value: str) -> str:
    """Escape LIKE/ILIKE wildcards so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def strip_accents(text: str) -> str:
    """'Nguyễn Đức' -> 'Nguyen Duc' (đ/Đ are letters of their own, not e+accent)."""
    decomposed = unicodedata.normalize("NFD", text)
    plain = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return plain.replace("đ", "d").replace("Đ", "D")


def normalize_query(text: str) -> str:
    """NFC, the form the database holds. Text pasted from macOS is often NFD
    ("e" + combining accent), which ILIKE does not match against NFC rows."""
    return unicodedata.normalize("NFC", text)


def contains_text(column, text: str) -> ColumnElement[bool]:
    """`column` contains `text`, ignoring case, and ignoring accents the user
    did not type.

    People often search Vietnamese without its accents: "nguyen" finds
    "Nguyễn" and "duc" finds "Đức". Accents that were typed are meant, though:
    "thánh" does not find "Thanh". Typing both kinds in one query is common
    ("nguyễn van"), so the whole query is matched without accents, and each
    word typed with accents must also be there with those accents.
    Ignoring accents needs Postgres' unaccent extension (migration
    e2c6a9d4b7f1).
    """
    text = normalize_query(text)
    plain = strip_accents(text)
    match = func.unaccent(column, type_=String).ilike(
        f"%{escape_like(plain)}%", escape="\\"
    )
    accented = [w for w in text.split() if strip_accents(w) != w]
    if not accented:
        return match
    return and_(
        match, *(column.ilike(f"%{escape_like(w)}%", escape="\\") for w in accented)
    )
