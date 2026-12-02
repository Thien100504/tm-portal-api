"""Matching what a user types in a search box against names and titles."""

import unicodedata

from sqlalchemy import String, func
from sqlalchemy.sql.elements import ColumnElement


def escape_like(value: str) -> str:
    """Escape LIKE/ILIKE wildcards so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def strip_accents(text: str) -> str:
    """'Nguyễn Đức' -> 'Nguyen Duc' (đ/Đ are letters of their own, not e+accent)."""
    decomposed = unicodedata.normalize("NFD", text)
    plain = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return plain.replace("đ", "d").replace("Đ", "D")


def contains_text(column, text: str) -> ColumnElement[bool]:
    """`column` contains `text`, ignoring case, and ignoring accents when the
    user typed none.

    People often search Vietnamese without its accents: "nguyen" finds
    "Nguyễn" and "duc" finds "Đức". Accents that were typed are meant, though:
    "thánh" does not find "Thanh". Ignoring them needs Postgres' unaccent
    extension (migration e2c6a9d4b7f1).
    """
    pattern = f"%{escape_like(text)}%"
    if strip_accents(text) != text:
        return column.ilike(pattern, escape="\\")
    return func.unaccent(column, type_=String).ilike(pattern, escape="\\")
