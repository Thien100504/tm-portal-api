"""
Dashboard Schemas

Pydantic models of the dashboard API responses.
Three layers:
  - PersonalStats: personal data (everyone)
  - AdminStats: system numbers (admin only)
  - DashboardResponse: both combined; the frontend renders by role
"""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

# ── Shared building blocks ────────────────────────────────────────────


class UpcomingTask(BaseModel):
    id: UUID
    title: str
    deadline: datetime
    priority: str
    status: str
    project_id: UUID
    project_name: str

    model_config = ConfigDict(from_attributes=True)


class ProjectProgress(BaseModel):
    id: UUID
    name: str
    my_tasks_done: int  # task assigned to me, status = done
    my_tasks_total: int  # task assigned to me, total
    my_role: str  # viewer / project_manager

    model_config = ConfigDict(from_attributes=True)


class TeamMemberWorkload(BaseModel):
    user_id: UUID
    full_name: str
    email: str
    in_progress_count: int
    todo_count: int
    overdue_count: int


class BlockedTask(BaseModel):
    id: UUID
    title: str
    project_id: UUID
    project_name: str
    blocked_by_count: int  # number of unfinished dependencies


class OnTimeMember(BaseModel):
    user_id: UUID
    full_name: str
    email: str
    done: int  # tasks finished in the period
    on_time: int  # finished on or before the deadline's day
    late: int  # finished after it
    no_deadline: int  # finished, no deadline to judge
    avg_days_late: float | None  # over the late ones
    overdue_now: int  # unfinished and past the deadline today
    on_time_rate: float | None  # on_time / (on_time + late) in %, None if none


class OnTimeReport(BaseModel):
    date_from: date
    date_to: date
    scope: Literal["team", "me"]  # team: the projects the user manages
    members: list[OnTimeMember] = []


# ── Personal stats (every user) ──────────────────────────────────────


class MyTaskStats(BaseModel):
    todo: int = 0
    in_progress: int = 0
    review: int = 0
    done_this_week: int = 0


class PersonalStats(BaseModel):
    my_tasks: MyTaskStats
    overdue_count: int
    my_projects_count: int
    upcoming_tasks: list[UpcomingTask]
    my_projects: list[ProjectProgress]
    # PM extras (only filled when the user is a PM of at least one project)
    is_pm: bool = False
    team_workload: list[TeamMemberWorkload] = []
    blocked_tasks: list[BlockedTask] = []


# ── Admin stats (system_role = admin only) ───────────────────────────


class TasksByStatus(BaseModel):
    todo: int = 0
    in_progress: int = 0
    review: int = 0
    done: int = 0


class RecentUser(BaseModel):
    id: UUID
    full_name: str
    email: str
    system_role: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AdminStats(BaseModel):
    total_users: int
    active_users: int
    total_projects: int
    active_projects: int
    total_tasks: int
    tasks_by_status: TasksByStatus
    done_this_week: int
    recent_users: list[RecentUser]
