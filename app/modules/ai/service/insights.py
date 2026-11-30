"""
AI insights for a project: collects the project data and builds the response
(health score, team workload, active sprint, insight cards).
"""

import logging
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.ai import AIMetric
from app.models.project import Project, ProjectMember
from app.models.sprint import Sprint
from app.models.task import Task, TaskDependency
from app.models.user import User
from app.modules.ai.schemas import (
    ActiveSprintInsight,
    AIInsightsResponse,
    TeamMemberInsight,
)

from .insights_llm import _call_ai
from .scoring import (
    _build_insights,
    _compute_health_score,
    _health_label,
    _workload_level,
)

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
# Public entry point
# ──────────────────────────────────────────────────────────────────────────────


async def get_ai_insights(
    db: AsyncSession, project_id: UUID, lang: str = "vi"
) -> AIInsightsResponse:
    """Compute the AI insights of a project. lang: 'vi' | 'en'"""

    now = datetime.now(UTC)

    # ── 1. Project info & Workspace type ──────────────────────────────
    from app.models.workspace import Workspace

    project_workspace = (
        await db.execute(
            select(Project, Workspace)
            .outerjoin(Workspace, Project.workspace_id == Workspace.id)
            .where(Project.id == project_id, Project.is_deleted.is_(False))
        )
    ).one_or_none()

    if not project_workspace:
        raise HTTPException(status_code=404, detail="project.not_found")

    project, workspace = project_workspace
    is_personal = workspace is not None and workspace.type == "personal"

    # ── 2. Task metrics ──────────────────────────────────────────────
    base = and_(Task.project_id == project_id, Task.is_deleted.is_(False))

    total_tasks = await db.scalar(select(func.count(Task.id)).where(base)) or 0
    done_tasks = (
        await db.scalar(select(func.count(Task.id)).where(base, Task.status == "done"))
        or 0
    )
    in_progress_tasks = (
        await db.scalar(
            select(func.count(Task.id)).where(base, Task.status == "in_progress")
        )
        or 0
    )
    review_tasks = (
        await db.scalar(
            select(func.count(Task.id)).where(base, Task.status == "review")
        )
        or 0
    )
    todo_tasks = (
        await db.scalar(select(func.count(Task.id)).where(base, Task.status == "todo"))
        or 0
    )

    overdue_tasks = (
        await db.scalar(
            select(func.count(Task.id)).where(
                base,
                Task.deadline.isnot(None),
                Task.deadline < now,
                Task.status != "done",
            )
        )
        or 0
    )

    # Blocked: unfinished tasks with at least one unfinished dependency
    DepTask = aliased(Task, name="dep_task")
    blocked_tasks = (
        await db.scalar(
            select(func.count(Task.id.distinct()))
            .where(
                base,
                Task.status != "done",
            )
            .join(TaskDependency, Task.id == TaskDependency.task_id)
            .join(
                DepTask,
                and_(
                    TaskDependency.depends_on_id == DepTask.id,
                    DepTask.status != "done",
                    DepTask.is_deleted.is_(False),
                ),
            )
        )
        or 0
    )

    completion_rate = round(done_tasks / total_tasks * 100, 1) if total_tasks else 0.0

    # ── 3. Active sprint ─────────────────────────────────────────────
    active_sprint_row = (
        await db.execute(
            select(Sprint)
            .where(
                Sprint.project_id == project_id,
                Sprint.status == "active",
                Sprint.is_deleted.is_(False),
            )
            .limit(1)
        )
    ).scalar_one_or_none()

    active_sprint_insight: ActiveSprintInsight | None = None
    active_sprint_rate: float | None = None

    if active_sprint_row:
        sprint_total = (
            await db.scalar(
                select(func.count(Task.id)).where(
                    Task.sprint_id == active_sprint_row.id,
                    Task.is_deleted.is_(False),
                )
            )
            or 0
        )
        sprint_done = (
            await db.scalar(
                select(func.count(Task.id)).where(
                    Task.sprint_id == active_sprint_row.id,
                    Task.status == "done",
                    Task.is_deleted.is_(False),
                )
            )
            or 0
        )

        sprint_rate = (
            round(sprint_done / sprint_total * 100, 1) if sprint_total else 0.0
        )
        active_sprint_rate = sprint_rate

        # Days left
        days_remaining: int | None = None
        is_on_track = True
        if active_sprint_row.end_date:
            end = datetime.combine(
                active_sprint_row.end_date, datetime.min.time()
            ).replace(tzinfo=UTC)
            days_remaining = max(0, (end - now).days)

            # On track: once > 50% of the time has passed, > 50% of tasks must be done
            if active_sprint_row.start_date:
                start = datetime.combine(
                    active_sprint_row.start_date, datetime.min.time()
                ).replace(tzinfo=UTC)
                total_days = max(1, (end - start).days)
                elapsed_pct = min(100, (now - start).days / total_days * 100)
                if elapsed_pct > 50 and sprint_rate < elapsed_pct * 0.7:
                    is_on_track = False

        active_sprint_insight = ActiveSprintInsight(
            sprint_id=active_sprint_row.id,
            sprint_name=active_sprint_row.name,
            completion_rate=sprint_rate,
            velocity=sprint_done,
            days_remaining=days_remaining,
            is_on_track=is_on_track,
        )

    # ── 4. Team workload ─────────────────────────────────────────────
    member_rows = (
        await db.execute(
            select(ProjectMember, User)
            .join(User, ProjectMember.user_id == User.id)
            .where(
                ProjectMember.project_id == project_id,
                ProjectMember.is_deleted.is_(False),
            )
        )
    ).all()

    # The owner can also be a member
    owner_row = (
        await db.execute(select(User).where(User.id == project.owner_id))
    ).scalar_one_or_none()

    member_user_set = {row.User.id: row.User for row in member_rows}
    if owner_row:
        member_user_set.setdefault(owner_row.id, owner_row)

    team_insights: list[TeamMemberInsight] = []
    workload_counts: list[int] = []

    for uid, user_obj in member_user_set.items():
        m_total = (
            await db.scalar(
                select(func.count(Task.id)).where(
                    Task.project_id == project_id,
                    Task.assignee_id == uid,
                    Task.is_deleted.is_(False),
                    Task.status != "done",
                )
            )
            or 0
        )
        m_ip = (
            await db.scalar(
                select(func.count(Task.id)).where(
                    Task.project_id == project_id,
                    Task.assignee_id == uid,
                    Task.status == "in_progress",
                    Task.is_deleted.is_(False),
                )
            )
            or 0
        )
        m_ov = (
            await db.scalar(
                select(func.count(Task.id)).where(
                    Task.project_id == project_id,
                    Task.assignee_id == uid,
                    Task.deadline.isnot(None),
                    Task.deadline < now,
                    Task.status != "done",
                    Task.is_deleted.is_(False),
                )
            )
            or 0
        )

        level = _workload_level(m_total)
        workload_counts.append(m_total)

        team_insights.append(
            TeamMemberInsight(
                user_id=uid,
                full_name=user_obj.full_name,
                task_count=m_total,
                in_progress_count=m_ip,
                overdue_count=m_ov,
                workload_level=level,
            )
        )

    # ── 5. Health score ──────────────────────────────────────────────
    health_score = _compute_health_score(
        total_tasks=total_tasks,
        done_tasks=done_tasks,
        overdue_tasks=overdue_tasks,
        blocked_tasks=blocked_tasks,
        has_active_sprint=active_sprint_row is not None,
        sprint_rate=active_sprint_rate,
        sprint_on_track=active_sprint_insight.is_on_track
        if active_sprint_insight
        else True,
        workload_counts=workload_counts,
    )
    health_label, health_color = _health_label(health_score)

    # ── 6. Insight cards ─────────────────────────────────────────────
    insights = _build_insights(
        total_tasks=total_tasks,
        done_tasks=done_tasks,
        overdue_tasks=overdue_tasks,
        blocked_tasks=blocked_tasks,
        in_progress_tasks=in_progress_tasks,
        has_active_sprint=active_sprint_row is not None,
        active_sprint=active_sprint_insight,
        team_insights=team_insights,
        completion_rate=completion_rate,
    )

    # ── 7. AI summary (if API key configured) ────────────────────────
    ai_result = await _call_ai(
        project_name=project.name,
        health_score=health_score,
        total_tasks=total_tasks,
        done_tasks=done_tasks,
        overdue_tasks=overdue_tasks,
        blocked_tasks=blocked_tasks,
        active_sprint=active_sprint_insight,
        insights=insights,
        team_insights=team_insights,
        is_personal=is_personal,
        lang=lang,
    )
    ai_summary = ai_result["summary"]
    ai_recommendations = ai_result["recommendations"]
    ai_powered = ai_result["ai_powered"]

    # ── 8. Record AI metric for insights call ────────────────────────
    if ai_powered:
        try:
            metric = AIMetric(
                project_id=project_id,
                feature="insights",
                model_used=ai_result["model"],
                input_tokens=ai_result.get("input_tokens"),
                output_tokens=ai_result.get("output_tokens"),
                response_time_ms=ai_result.get("response_time_ms"),
                output_data={
                    "health_score": health_score,
                    "summary_length": len(ai_summary) if ai_summary else 0,
                    "recommendation_count": len(ai_recommendations),
                },
                status="applied",
            )
            db.add(metric)
            await db.flush()
        except Exception:
            logger.warning("Failed to record insights metric", exc_info=True)

    return AIInsightsResponse(
        project_id=project_id,
        project_name=project.name,
        health_score=health_score,
        health_label=health_label,
        health_color=health_color,
        generated_at=now,
        total_tasks=total_tasks,
        done_tasks=done_tasks,
        in_progress_tasks=in_progress_tasks,
        review_tasks=review_tasks,
        todo_tasks=todo_tasks,
        overdue_tasks=overdue_tasks,
        blocked_tasks=blocked_tasks,
        completion_rate=completion_rate,
        insights=insights,
        team_insights=team_insights,
        active_sprint=active_sprint_insight,
        ai_summary=ai_summary,
        ai_recommendations=ai_recommendations,
        ai_powered=ai_powered,
    )
