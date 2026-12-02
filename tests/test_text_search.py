"""contains_text: the SQL behind accent-insensitive search."""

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
    assert "unaccent" not in sql
    assert sql.startswith("title ILIKE ")
    assert params[0] == "%thánh%"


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
