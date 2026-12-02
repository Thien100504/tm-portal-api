"""
Phases of a Waterfall project. Everyone in the project can read them; creating,
changing, starting and completing them needs the project manager permission
(project.settings), like sprints.
"""

import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.modules.auth.dependencies import get_current_active_user
from app.modules.phases.manager import phase_manager, require_waterfall
from app.modules.phases.schemas import (
    PhaseCreate,
    PhaseResponse,
    PhaseTemplate,
    PhaseTransition,
    PhaseUpdate,
)
from app.modules.projects.dependencies import get_project_access, get_project_pm_access

router = APIRouter(tags=["phases"])


@router.get("/projects/{project_id}/phases", response_model=list[PhaseResponse])
async def list_phases(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """The project's phases in order, with how many of their tasks are done."""
    await get_project_access(project_id, db, current_user)
    return await phase_manager.list_phases(db, project_id)


@router.post(
    "/projects/{project_id}/phases",
    response_model=PhaseResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_phase(
    project_id: uuid.UUID,
    phase_in: PhaseCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    project = await get_project_pm_access(project_id, db, current_user)
    require_waterfall(project)
    phase = await phase_manager.create(db, project_id, phase_in)
    return await phase_manager.with_counts(db, phase)


@router.post(
    "/projects/{project_id}/phases/template",
    response_model=list[PhaseResponse],
    status_code=status.HTTP_201_CREATED,
)
async def create_phase_template(
    project_id: uuid.UUID,
    template: PhaseTemplate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """The standard phases at once, for a project that has none yet."""
    project = await get_project_pm_access(project_id, db, current_user)
    require_waterfall(project)
    await phase_manager.create_template(db, project_id, template)
    return await phase_manager.list_phases(db, project_id)


@router.put("/phases/{phase_id}", response_model=PhaseResponse)
async def update_phase(
    phase_id: uuid.UUID,
    phase_in: PhaseUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Name, description, planned dates, or its place in the order."""
    phase = await phase_manager.get(db, phase_id)
    await get_project_pm_access(phase.project_id, db, current_user)
    await phase_manager.update(db, phase, phase_in)
    return await phase_manager.with_counts(db, phase)


@router.post("/phases/{phase_id}/start", response_model=PhaseResponse)
async def start_phase(
    phase_id: uuid.UUID,
    body: PhaseTransition,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Refused while an earlier phase is not done, unless override is set."""
    phase = await phase_manager.get(db, phase_id)
    await get_project_pm_access(phase.project_id, db, current_user)
    await phase_manager.start(db, phase, body.override)
    return await phase_manager.with_counts(db, phase)


@router.post("/phases/{phase_id}/complete", response_model=PhaseResponse)
async def complete_phase(
    phase_id: uuid.UUID,
    body: PhaseTransition,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Refused while the phase has open tasks, unless override is set."""
    phase = await phase_manager.get(db, phase_id)
    await get_project_pm_access(phase.project_id, db, current_user)
    await phase_manager.complete(db, phase, body.override)
    return await phase_manager.with_counts(db, phase)


@router.post("/phases/{phase_id}/reopen", response_model=PhaseResponse)
async def reopen_phase(
    phase_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    phase = await phase_manager.get(db, phase_id)
    await get_project_pm_access(phase.project_id, db, current_user)
    await phase_manager.reopen(db, phase)
    return await phase_manager.with_counts(db, phase)


@router.delete("/phases/{phase_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_phase(
    phase_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_active_user),
):
    """Its tasks stay in the project, without a phase."""
    phase = await phase_manager.get(db, phase_id)
    await get_project_pm_access(phase.project_id, db, current_user)
    await phase_manager.delete(db, phase)
