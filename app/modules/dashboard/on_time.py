"""
On-time report: how each member finishes tasks against their deadlines.

A done task counts as on time when it was finished on or before the deadline's
day, both read in Vietnam time (a 23:59 deadline met at 08:00 the next morning
is one day late, one met at 22:00 the same evening is on time). Tasks without a
deadline count as done but not in the on-time rate.

Who sees what (like the dashboard's team workload): a Project Manager sees every
member of the projects they manage; anyone else sees their own row, over all
their projects. A project filter narrows either to that one project.
"""

import uuid
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project import Project, ProjectMember
from app.models.rbac import Role
from app.models.task import Task
from app.models.user import User
from app.modules.dashboard.schemas import OnTimeMember, OnTimeReport

REPORT_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_DAYS = 30
MAX_DAYS = 366


def local_day(value: datetime) -> date:
    """The calendar day of a timestamp in the report's time zone."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(REPORT_TZ).date()


def summarize(
    done_rows: list[tuple[uuid.UUID, datetime | None, datetime]],
    overdue_now: dict[uuid.UUID, int],
    user_ids: list[uuid.UUID],
) -> dict[uuid.UUID, dict]:
    """
    The numbers of each user from their done tasks (assignee, deadline,
    completed_at) and how many unfinished tasks are past their deadline now.
    """
    days_late: dict[uuid.UUID, list[int]] = defaultdict(list)
    stats = {
        uid: {"done": 0, "on_time": 0, "late": 0, "no_deadline": 0} for uid in user_ids
    }
    for assignee_id, deadline, completed_at in done_rows:
        row = stats.get(assignee_id)
        if row is None:
            continue
        row["done"] += 1
        if deadline is None:
            row["no_deadline"] += 1
            continue
        late_by = (local_day(completed_at) - local_day(deadline)).days
        if late_by > 0:
            row["late"] += 1
            days_late[assignee_id].append(late_by)
        else:
            row["on_time"] += 1

    for uid, row in stats.items():
        judged = row["on_time"] + row["late"]
        lates = days_late[uid]
        row["on_time_rate"] = (
            round(row["on_time"] * 100 / judged, 1) if judged else None
        )
        row["avg_days_late"] = round(sum(lates) / len(lates), 1) if lates else None
        row["overdue_now"] = overdue_now.get(uid, 0)
    return stats


def report_window(
    date_from: date | None, date_to: date | None, today: date
) -> tuple[date, date]:
    """The days the report covers: the last 30 days by default, at most a year."""
    date_to = date_to or today
    date_from = date_from or date_to - timedelta(days=DEFAULT_DAYS - 1)
    if date_from > date_to or (date_to - date_from).days >= MAX_DAYS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="dashboard.invalid_range"
        )
    return date_from, date_to


def _day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=REPORT_TZ)


async def _projects_in_scope(
    db: AsyncSession,
    user: User,
    workspace_id: uuid.UUID | None,
    project_id: uuid.UUID | None,
) -> tuple[list[uuid.UUID], bool]:
    """
    The projects the report covers and whether it shows the whole team: the
    ones the user manages if any, else all the user's projects.
    """
    live = and_(Project.is_deleted.is_(False), Project.status != "archived")
    mine = (
        select(Project.id)
        .outerjoin(
            ProjectMember,
            and_(
                ProjectMember.project_id == Project.id,
                ProjectMember.user_id == user.id,
                ProjectMember.is_deleted.is_(False),
            ),
        )
        .where(live, (Project.owner_id == user.id) | (ProjectMember.user_id == user.id))
        .distinct()
    )
    managed = (
        select(ProjectMember.project_id)
        .join(Role, ProjectMember.role_id == Role.id)
        .join(Project, ProjectMember.project_id == Project.id)
        .where(
            live,
            ProjectMember.user_id == user.id,
            ProjectMember.is_deleted.is_(False),
            Role.name == "Project Manager",
        )
    )
    if workspace_id:
        mine = mine.where(Project.workspace_id == workspace_id)
        managed = managed.where(Project.workspace_id == workspace_id)
    if project_id:
        mine = mine.where(Project.id == project_id)
        managed = managed.where(Project.id == project_id)

    managed_ids = list((await db.execute(managed)).scalars().all())
    if managed_ids:
        return managed_ids, True
    mine_ids = list((await db.execute(mine)).scalars().all())
    if project_id and not mine_ids:
        # not one of the user's projects: same answer as a missing one
        raise HTTPException(status_code=404, detail="project.not_found")
    return mine_ids, False


async def get_on_time_report(
    db: AsyncSession,
    user: User,
    workspace_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> OnTimeReport:
    now = datetime.now(UTC)
    date_from, date_to = report_window(date_from, date_to, local_day(now))
    project_ids, is_team = await _projects_in_scope(db, user, workspace_id, project_id)

    if is_team:
        user_ids = list(
            (
                await db.execute(
                    select(ProjectMember.user_id)
                    .where(
                        ProjectMember.project_id.in_(project_ids),
                        ProjectMember.is_deleted.is_(False),
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
    else:
        user_ids = [user.id]

    if not project_ids or not user_ids:
        return OnTimeReport(
            date_from=date_from, date_to=date_to, scope="team" if is_team else "me"
        )

    in_scope = and_(
        Task.project_id.in_(project_ids),
        Task.assignee_id.in_(user_ids),
        Task.is_deleted.is_(False),
    )
    done_rows = (
        await db.execute(
            select(Task.assignee_id, Task.deadline, Task.completed_at).where(
                in_scope,
                Task.status == "done",
                Task.completed_at >= _day_start(date_from),
                Task.completed_at < _day_start(date_to + timedelta(days=1)),
            )
        )
    ).all()
    overdue_rows = (
        await db.execute(
            select(Task.assignee_id, func.count(Task.id))
            .where(
                in_scope,
                Task.status != "done",
                Task.deadline.isnot(None),
                Task.deadline < now,
            )
            .group_by(Task.assignee_id)
        )
    ).all()
    users = (
        (await db.execute(select(User).where(User.id.in_(user_ids)))).scalars().all()
    )

    stats = summarize(
        [tuple(r) for r in done_rows], {uid: n for uid, n in overdue_rows}, user_ids
    )
    members = [
        OnTimeMember(
            user_id=u.id, full_name=u.full_name or u.email, email=u.email, **stats[u.id]
        )
        for u in users
    ]
    members.sort(key=lambda m: m.full_name.lower())
    return OnTimeReport(
        date_from=date_from,
        date_to=date_to,
        scope="team" if is_team else "me",
        members=members,
    )
