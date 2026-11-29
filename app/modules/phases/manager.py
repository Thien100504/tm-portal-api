import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.phase import ProjectPhase
from app.models.project import Project
from app.models.task import Task
from app.modules.phases.schemas import (
    MAX_PHASES,
    PhaseCreate,
    PhaseTemplate,
    PhaseUpdate,
    check_phase_dates,
)


def require_waterfall(project: Project) -> None:
    """Phases only exist in Waterfall projects."""
    if project.methodology != "waterfall":
        raise HTTPException(status_code=400, detail="phase.error_not_waterfall")


def _fields(phase: ProjectPhase) -> dict:
    return {
        "id": phase.id,
        "project_id": phase.project_id,
        "name": phase.name,
        "description": phase.description,
        "position": phase.position,
        "start_date": phase.start_date,
        "end_date": phase.end_date,
        "status": phase.status,
        "started_at": phase.started_at,
        "completed_at": phase.completed_at,
    }


_DONE = func.sum(case((Task.status == "done", 1), else_=0))


class PhaseManager:
    async def list_phases(self, db: AsyncSession, project_id: uuid.UUID) -> list[dict]:
        """The project's phases in order, with their task counts."""
        counts = (
            select(
                Task.phase_id,
                func.count(Task.id).label("total"),
                _DONE.label("done"),
            )
            .where(Task.project_id == project_id, Task.is_deleted.is_(False))
            .group_by(Task.phase_id)
            .subquery()
        )
        rows = await db.execute(
            select(ProjectPhase, counts.c.total, counts.c.done)
            .outerjoin(counts, counts.c.phase_id == ProjectPhase.id)
            .where(ProjectPhase.project_id == project_id)
            .order_by(ProjectPhase.position, ProjectPhase.created_at)
        )
        return [
            {**_fields(phase), "task_count": total or 0, "done_count": int(done or 0)}
            for phase, total, done in rows.all()
        ]

    async def with_counts(self, db: AsyncSession, phase: ProjectPhase) -> dict:
        total, done = (
            await db.execute(
                select(func.count(Task.id), _DONE).where(
                    Task.phase_id == phase.id, Task.is_deleted.is_(False)
                )
            )
        ).one()
        return {
            **_fields(phase),
            "task_count": total or 0,
            "done_count": int(done or 0),
        }

    async def get(self, db: AsyncSession, phase_id: uuid.UUID) -> ProjectPhase:
        phase = await db.get(ProjectPhase, phase_id)
        if phase is None:
            raise HTTPException(status_code=404, detail="phase.not_found")
        return phase

    async def _ordered(
        self, db: AsyncSession, project_id: uuid.UUID
    ) -> list[ProjectPhase]:
        result = await db.execute(
            select(ProjectPhase)
            .where(ProjectPhase.project_id == project_id)
            .order_by(ProjectPhase.position, ProjectPhase.created_at)
        )
        return list(result.scalars())

    async def create(
        self, db: AsyncSession, project_id: uuid.UUID, phase_in: PhaseCreate
    ) -> ProjectPhase:
        """A new phase goes after the existing ones."""
        count = len(await self._ordered(db, project_id))
        if count >= MAX_PHASES:
            raise HTTPException(status_code=400, detail="phase.error_too_many")
        phase = ProjectPhase(
            project_id=project_id,
            position=count,
            status="planned",
            **phase_in.model_dump(),
        )
        db.add(phase)
        await db.flush()
        return phase

    async def create_template(
        self, db: AsyncSession, project_id: uuid.UUID, template: PhaseTemplate
    ) -> list[ProjectPhase]:
        """The standard phases, back to back from start_date. Only for a project
        that has no phases yet."""
        if await self._ordered(db, project_id):
            raise HTTPException(status_code=400, detail="phase.error_already_planned")
        phases = []
        start = template.start_date
        for position, name in enumerate(template.names):
            end = start + timedelta(days=template.days_per_phase - 1) if start else None
            phase = ProjectPhase(
                project_id=project_id,
                name=name.strip()[:100] or f"Phase {position + 1}",
                position=position,
                status="planned",
                start_date=start,
                end_date=end,
            )
            db.add(phase)
            phases.append(phase)
            start = end + timedelta(days=1) if end else None
        await db.flush()
        return phases

    async def update(
        self, db: AsyncSession, phase: ProjectPhase, phase_in: PhaseUpdate
    ) -> ProjectPhase:
        changes = phase_in.model_dump(exclude_unset=True)
        if "name" in changes and not changes["name"]:
            raise HTTPException(status_code=422, detail="phase.error_name_required")
        error = check_phase_dates(
            changes.get("start_date", phase.start_date),
            changes.get("end_date", phase.end_date),
        )
        if error:
            raise HTTPException(status_code=400, detail=error)
        position = changes.pop("position", None)
        for key, value in changes.items():
            setattr(phase, key, value)
        if position is not None and position != phase.position:
            # put it at `position` and renumber the others 0..n-1
            phases = await self._ordered(db, phase.project_id)
            phases.remove(phase)
            phases.insert(min(position, len(phases)), phase)
            for index, item in enumerate(phases):
                item.position = index
        await db.flush()
        return phase

    async def start(
        self, db: AsyncSession, phase: ProjectPhase, override: bool
    ) -> ProjectPhase:
        if phase.status != "planned":
            raise HTTPException(status_code=400, detail="phase.error_not_planned")
        if not override:
            # the Waterfall gate: the phases before it must be done
            earlier_open = await db.scalar(
                select(func.count(ProjectPhase.id)).where(
                    ProjectPhase.project_id == phase.project_id,
                    ProjectPhase.position < phase.position,
                    ProjectPhase.status != "done",
                )
            )
            if earlier_open:
                raise HTTPException(
                    status_code=400, detail="phase.error_previous_not_done"
                )
        phase.status = "in_progress"
        phase.started_at = datetime.now(UTC)
        await db.flush()
        return phase

    async def complete(
        self, db: AsyncSession, phase: ProjectPhase, override: bool
    ) -> ProjectPhase:
        if phase.status != "in_progress":
            raise HTTPException(status_code=400, detail="phase.error_not_in_progress")
        if not override:
            open_tasks = await db.scalar(
                select(func.count(Task.id)).where(
                    Task.phase_id == phase.id,
                    Task.is_deleted.is_(False),
                    Task.status != "done",
                )
            )
            if open_tasks:
                raise HTTPException(
                    status_code=400, detail="phase.error_tasks_not_done"
                )
        phase.status = "done"
        phase.completed_at = datetime.now(UTC)
        await db.flush()
        return phase

    async def reopen(self, db: AsyncSession, phase: ProjectPhase) -> ProjectPhase:
        if phase.status != "done":
            raise HTTPException(status_code=400, detail="phase.error_not_done")
        phase.status = "in_progress"
        phase.completed_at = None
        await db.flush()
        return phase

    async def delete(self, db: AsyncSession, phase: ProjectPhase) -> None:
        """Its tasks stay in the project, without a phase."""
        await db.execute(
            update(Task).where(Task.phase_id == phase.id).values(phase_id=None)
        )
        project_id = phase.project_id
        await db.delete(phase)
        await db.flush()
        for index, item in enumerate(await self._ordered(db, project_id)):
            item.position = index
        await db.flush()


phase_manager = PhaseManager()
