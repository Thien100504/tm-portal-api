"""Rules from the code review: project dates, the password an admin sets."""

from datetime import date

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.modules.admin.schemas import AdminPasswordReset
from app.modules.projects.router import _check_dates


def test_a_project_cannot_end_before_it_starts():
    with pytest.raises(HTTPException) as e:
        _check_dates(date(2026, 12, 10), date(2026, 12, 1))
    assert e.value.status_code == 422
    assert e.value.detail == "project.error_end_before_start"
    _check_dates(date(2026, 12, 1), date(2026, 12, 1))  # one day is fine
    _check_dates(None, date(2026, 12, 1))
    _check_dates(date(2026, 12, 1), None)


@pytest.mark.parametrize("weak", ["Abc12", "abcdefg1", "ABCDEFGH", "Abcdefgh"])
def test_an_admin_set_password_follows_the_sign_up_rules(weak):
    with pytest.raises(ValidationError):
        AdminPasswordReset(new_password=weak)
    assert AdminPasswordReset(new_password="Abcdefg1").new_password == "Abcdefg1"
