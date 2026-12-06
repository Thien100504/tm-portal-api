"""
Time-based automation triggers and deadline reminders.

Nothing happens to a task when its deadline approaches or passes, so these
cannot run on an event: the automation worker calls scan_time_triggers every
few minutes. For each open task it fires

  task.due_soon   the deadline is within the next 24 hours
  task.overdue    the deadline has passed
  task.stale      nothing changed on the task for 5 days

once per "mark" (the deadline, or the last update for stale), recorded in
automation_time_triggers. A new deadline, or a task that was touched and then
left alone again, fires once more. Each firing runs the project's rules for
that trigger; due soon and overdue also remind the assignee (or the creator)
in the app and by email.
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.automation import AutomationTimeTrigger
from app.models.project import Project
from app.models.task import Task
from app.models.user import User
from app.modules.automation.manager import automation_manager
from app.modules.notifications import service as notif_svc
from app.modules.projects.membership import active_member_ids

logger = logging.getLogger(__name__)

DUE_SOON_WINDOW = timedelta(hours=24)
STALE_AFTER = timedelta(days=5)
# Only deadlines missed in the last week count as "overdue" here, so the first
# scan after a deploy does not fire rules and send emails for old tasks
OVERDUE_LOOKBACK = timedelta(days=7)
# Likewise "stale" only covers tasks that went quiet in the last month: older
# ones were already reported, or predate the deploy, and every scan would
# otherwise read them all again just for _claim to skip them
STALE_LOOKBACK = timedelta(days=30)

REMINDERS = {
    "task.due_soon": {
        "title_key": "notification.task.due_soon",
        "message_key": "notification.task.due_soon_message",
        "type": "warning",
        "title": "Due within 24 hours: {title}",
        "message": "The deadline is {deadline} (UTC).",
    },
    "task.overdue": {
        "title_key": "notification.task.overdue",
        "message_key": "notification.task.overdue_message",
        "type": "error",
        "title": "Overdue: {title}",
        "message": "The deadline was {deadline} (UTC).",
    },
}


def _open_tasks():
    """Tasks that can still be due: not done, not deleted, in a live project
    (an archived project is read-only: no reminders, no automation)."""
    return (
        select(Task)
        .join(Project, Project.id == Task.project_id)
        .where(
            Task.status != "done",
            Task.is_deleted.is_(False),
            Project.is_deleted.is_(False),
            Project.status != "archived",
        )
    )


def _candidates(now: datetime) -> dict[str, tuple]:
    """For each trigger: the query for its tasks, and how to read the mark."""
    return {
        "task.overdue": (
            _open_tasks().where(
                Task.deadline.isnot(None),
                Task.deadline <= now,
                Task.deadline > now - OVERDUE_LOOKBACK,
            ),
            lambda t: t.deadline.isoformat(),
        ),
        "task.due_soon": (
            _open_tasks().where(
                and_(
                    Task.deadline.isnot(None),
                    Task.deadline > now,
                    Task.deadline <= now + DUE_SOON_WINDOW,
                )
            ),
            lambda t: t.deadline.isoformat(),
        ),
        "task.stale": (
            _open_tasks().where(
                Task.updated_at <= now - STALE_AFTER,
                Task.updated_at > now - STALE_AFTER - STALE_LOOKBACK,
            ),
            lambda t: t.updated_at.isoformat(),
        ),
    }


async def _claim(db: AsyncSession, task: Task, trigger: str, mark: str) -> bool:
    """Record the firing; False when it already fired for this mark."""
    inserted = await db.execute(
        pg_insert(AutomationTimeTrigger)
        .values(task_id=task.id, trigger_event=trigger, mark=mark)
        .on_conflict_do_nothing(
            constraint="uq_automation_time_triggers_task_trigger_mark"
        )
        .returning(AutomationTimeTrigger.id)
    )
    return inserted.scalar() is not None


async def _remind(db: AsyncSession, task: Task, trigger: str) -> None:
    reminder = REMINDERS.get(trigger)
    if not reminder:
        return
    # the assignee, or the creator; only someone still in the project
    still_in = await active_member_ids(
        db, task.project_id, [task.assignee_id, task.created_by]
    )
    user_id = next(
        (u for u in (task.assignee_id, task.created_by) if u in still_in), None
    )
    if not user_id:
        return
    user = await db.get(User, user_id)
    deadline = task.deadline.strftime("%Y-%m-%d %H:%M") if task.deadline else ""
    params = {"title": task.title[:60], "deadline": deadline}
    await notif_svc.create_and_push(
        db,
        user_id=user_id,
        event_type=trigger,
        title_key=reminder["title_key"],
        title_params=params,
        message_key=reminder["message_key"],
        message_params=params,
        # plain text for the email
        title=reminder["title"].format(**params),
        message=reminder["message"].format(**params),
        type=reminder["type"],
        entity_type="task",
        entity_id=task.id,
        project_id=task.project_id,
        channels=["inapp", "email"] if user and user.email else ["inapp"],
        email=user.email if user else None,
    )


async def scan_time_triggers(
    db: AsyncSession, now: datetime | None = None
) -> dict[str, int]:
    """Fire every time-based trigger that is due. Returns how many fired, per trigger."""
    now = now or datetime.now(UTC)
    fired = {}
    for trigger, (query, mark_of) in _candidates(now).items():
        tasks = (await db.execute(query)).scalars().all()
        count = 0
        for task in tasks:
            try:
                # A SAVEPOINT, not db.rollback(): a failure undoes only this
                # task, and the other loaded tasks stay usable
                async with db.begin_nested():
                    if not await _claim(db, task, trigger, mark_of(task)):
                        continue
                    await automation_manager.execute_rules(
                        db, task.project_id, trigger, task
                    )
                    # the reminder event commits with the claim: sent once, never lost
                    await _remind(db, task, trigger)
                await db.commit()
            except Exception:
                logger.exception("Time trigger %s failed for task %s", trigger, task.id)
                continue
            count += 1
        fired[trigger] = count
    return fired
