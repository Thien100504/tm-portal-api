"""
AI metrics of a project, user feedback on them, and the default assignee of
AI-generated subtasks.
"""

import logging
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.log_safe import one_line
from app.models.ai import AIMetric
from app.models.project import Project, ProjectMember
from app.models.task import Task
from app.models.workspace import Workspace
from app.modules.ai.schemas import (
    AIMetricFeedback,
    AIMetricsResponse,
    FeatureStats,
    RecentMetric,
)

logger = logging.getLogger(__name__)


async def get_ai_metrics(db: AsyncSession, project_id: UUID) -> AIMetricsResponse:
    base = AIMetric.project_id == project_id

    total = await db.scalar(select(func.count(AIMetric.id)).where(base)) or 0

    avg_ms = (
        await db.scalar(select(func.avg(AIMetric.response_time_ms)).where(base)) or 0.0
    )

    applied = (
        await db.scalar(
            select(func.count(AIMetric.id)).where(base, AIMetric.status == "applied")
        )
        or 0
    )
    with_feedback = (
        await db.scalar(
            select(func.count(AIMetric.id)).where(
                base, AIMetric.status.in_(["applied", "rejected"])
            )
        )
        or 0
    )

    overall_rate = round(applied / with_feedback * 100, 1) if with_feedback else 0.0

    total_input = (
        await db.scalar(
            select(func.coalesce(func.sum(AIMetric.input_tokens), 0)).where(base)
        )
        or 0
    )
    total_output = (
        await db.scalar(
            select(func.coalesce(func.sum(AIMetric.output_tokens), 0)).where(base)
        )
        or 0
    )

    features_rows = (
        await db.execute(
            select(
                AIMetric.feature,
                func.count(AIMetric.id).label("total"),
                func.avg(AIMetric.response_time_ms).label("avg_ms"),
                func.sum(case((AIMetric.status == "applied", 1), else_=0)).label(
                    "applied"
                ),
                func.sum(case((AIMetric.status == "rejected", 1), else_=0)).label(
                    "rejected"
                ),
                func.coalesce(func.sum(AIMetric.input_tokens), 0).label("inp"),
                func.coalesce(func.sum(AIMetric.output_tokens), 0).label("out"),
            )
            .where(base)
            .group_by(AIMetric.feature)
        )
    ).all()

    by_feature = []
    for row in features_rows:
        fb = (row.applied or 0) + (row.rejected or 0)
        by_feature.append(
            FeatureStats(
                feature=row.feature,
                total_calls=row.total,
                avg_response_ms=round(float(row.avg_ms or 0), 1),
                applied_count=row.applied or 0,
                rejected_count=row.rejected or 0,
                acceptance_rate=round((row.applied or 0) / fb * 100, 1) if fb else 0.0,
                total_input_tokens=row.inp,
                total_output_tokens=row.out,
            )
        )

    recent_rows = (
        (
            await db.execute(
                select(AIMetric)
                .where(base)
                .order_by(AIMetric.created_at.desc())
                .limit(20)
            )
        )
        .scalars()
        .all()
    )

    recent = [
        RecentMetric(
            id=m.id,
            feature=m.feature,
            task_id=m.task_id,
            model_used=m.model_used,
            response_time_ms=m.response_time_ms,
            status=m.status,
            output_data=m.output_data,
            created_at=m.created_at,
        )
        for m in recent_rows
    ]

    return AIMetricsResponse(
        project_id=project_id,
        total_ai_calls=total,
        overall_acceptance_rate=overall_rate,
        avg_response_ms=round(float(avg_ms), 1),
        total_tokens_used=total_input + total_output,
        by_feature=by_feature,
        recent=recent,
    )


async def breakdown_assignee(
    db: AsyncSession, parent_task: Task, actor_id: UUID | None
) -> UUID | None:
    """
    Who AI-created subtasks are assigned to: the parent task's assignee, else
    the person who asked for the breakdown (both only while they are live
    project members), else the owner of a personal workspace, else nobody.
    """
    for user_id in (parent_task.assignee_id, actor_id):
        if user_id and await db.scalar(
            select(ProjectMember.user_id).where(
                ProjectMember.project_id == parent_task.project_id,
                ProjectMember.user_id == user_id,
                ProjectMember.is_deleted.is_(False),
            )
        ):
            return user_id

    project = await db.get(Project, parent_task.project_id)
    if project and project.workspace_id:
        workspace = await db.get(Workspace, project.workspace_id)
        if workspace and workspace.type == "personal":
            return workspace.owner_id
    return None


async def update_metric_feedback(
    db: AsyncSession,
    project_id: UUID,
    metric_id: UUID,
    body: AIMetricFeedback,
    user_id: UUID | None = None,
) -> dict:
    metric = await db.get(AIMetric, metric_id)
    if not metric or metric.project_id != project_id:
        raise HTTPException(status_code=404, detail="metric.not_found")

    metric.status = body.status
    metric.feedback_note = body.feedback_note
    metric.feedback_at = datetime.now(UTC)

    # If user rejects a breakdown, soft-delete the AI-generated subtasks
    if body.status == "rejected" and metric.feature == "breakdown" and metric.task_id:
        from sqlalchemy import update as sa_update

        from app.models.task import Task

        # Only the subtasks this breakdown created (not those written by people)
        created_ids = [
            UUID(i) for i in ((metric.output_data or {}).get("created_ids") or [])
        ]
        result = await db.execute(
            sa_update(Task)
            .where(
                Task.id.in_(created_ids),
                Task.parent_task_id == metric.task_id,
                Task.project_id == project_id,
                Task.is_deleted.is_(False),
            )
            .values(
                is_deleted=True,
                deleted_at=datetime.now(UTC),
                deleted_by=user_id,
            )
            .returning(Task.id)
        )
        deleted_ids = [row[0] for row in result.fetchall()]
        logger.info(
            "Rejected breakdown metric=%s task=%s → soft-deleted %d subtasks: %s",
            one_line(metric_id),
            metric.task_id,
            len(deleted_ids),
            deleted_ids,
        )

    await db.commit()

    return {"id": str(metric.id), "status": metric.status}
