"""contains_text: the SQL behind accent-insensitive search."""

import unicodedata

from sqlalchemy import column
from sqlalchemy.dialects import postgresql

from app.core.text_search import contains_text, escape_like, strip_accents


def _compiled(expr):
    compiled = expr.compile(dialect=postgresql.dialect())
    return str(compiled), list(compiled.params.values())


def test_no_accents_typed_ignores_accents():
    sql, params = _compiled(contains_text(column("full_name"), "nguyen"))
    assert sql.startswith("unaccent(full_name) ILIKE ")
    assert "ESCAPE" in sql
    assert params[0] == "%nguyen%"


def test_accents_typed_are_matched():
    sql, params = _compiled(contains_text(column("title"), "thánh"))
    assert sql.startswith("unaccent(title) ILIKE ")
    assert " AND title ILIKE " in sql
    assert params == ["%thanh%", "%thánh%"]


def test_mixed_query_keeps_only_the_typed_accents():
    # "nguyễn van" finds "Nguyễn Văn": "van" is free, "nguyễn" is not
    sql, params = _compiled(contains_text(column("full_name"), "nguyễn van"))
    assert params == ["%nguyen van%", "%nguyễn%"]
    assert sql.count("ILIKE") == 2


def test_decomposed_input_is_normalized():
    nfd = unicodedata.normalize("NFD", "Nguyễn")
    assert nfd != "Nguyễn"
    _, params = _compiled(contains_text(column("full_name"), nfd))
    assert params == ["%Nguyen%", "%Nguyễn%"]


def test_wildcards_in_the_query_are_literal():
    _, params = _compiled(contains_text(column("title"), "50%_off"))
    assert params[0] == "%50\%\_off%"


def test_strip_accents():
    assert strip_accents("Nguyễn Văn Đức") == "Nguyen Van Duc"
    assert strip_accents("đơn hàng") == "don hang"
    assert strip_accents("plain") == "plain"


def test_escape_like_escapes_wildcards():
    assert escape_like("50%_off\\") == "50\%\_off\\\\"
    assert escape_like("plain") == "plain"
