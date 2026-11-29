import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_PHASES = 20


def check_phase_dates(start: date | None, end: date | None) -> str | None:
    """Error code when the planned dates are inconsistent, else None."""
    if start and end and end < start:
        return "phase.error_end_before_start"
    return None


class PhaseCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = None
    start_date: date | None = None
    end_date: date | None = None

    @model_validator(mode="after")
    def _dates(self):
        error = check_phase_dates(self.start_date, self.end_date)
        if error:
            raise ValueError(error)
        return self


class PhaseUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    description: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    # 0-based place among the project's phases; the others shift to make room
    position: int | None = Field(None, ge=0)


class PhaseTemplate(BaseModel):
    """Create the standard phases at once (the UI sends their names in the user's language)."""

    names: list[str] = Field(..., min_length=1, max_length=MAX_PHASES)
    start_date: date | None = None
    # each phase gets this many days, one after another from start_date
    days_per_phase: int = Field(14, ge=1, le=365)


class PhaseTransition(BaseModel):
    # a project manager may start a phase before the earlier ones are done,
    # or complete one that still has open tasks
    override: bool = False


class PhaseResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    description: str | None = None
    position: int
    start_date: date | None = None
    end_date: date | None = None
    status: str
    started_at: datetime | None = None
    completed_at: datetime | None = None
    # tasks of the phase (subtasks included), and how many are done
    task_count: int = 0
    done_count: int = 0

    model_config = ConfigDict(from_attributes=True)
